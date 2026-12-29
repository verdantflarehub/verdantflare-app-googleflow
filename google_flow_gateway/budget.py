"""Pure Flow model discovery and whole-order credit estimates."""
from .gflow_client import IMAGE_UPSCALES, VIDEO_MODEL_LIMITS, available_models

OPERATIONS = {"image.generate": "image", "image.edit": "image", "video.generate": "video"}
CONTROLS = ("budget_limit", "budget_unit", "price_ceiling", "max_credits", "points",
            "platform_points", "budget_per_call", "total_budget", "budget", "quote_id",
            "approval", "approved", "approval_id", "budget_approved")


def options(operation, model):
    row = dict(operation=operation, model_id=model, unit="credits",
               aspect_ratio=["16:9", "9:16"])
    if operation == "video.generate":
        limits = VIDEO_MODEL_LIMITS[model]
        row.update(duration_seconds=list(limits["durations"]),
                   reference_count=list(range(limits["max_refs"] + 1)),
                   video_count=list(range(limits["max_video_refs"] + 1)),
                   upscale=list(limits["upscales"]))
    else:
        row["aspect_ratio"].append("1:1")
        row.update(reference_count=[1, 2, 3] if operation == "image.edit" else [0],
                   upscale=list(IMAGE_UPSCALES))
    return row


def invalid(field, code="invalid_argument"):
    return {"error": {"code": code, "field": field}}, 422


def budget(data, prices, catalogs=()):
    operation, action = data.get("operation"), data.get("action")
    spec = data.get("spec")
    for prefix, fields in (("", data), ("spec.", spec)):
        if isinstance(fields, dict):
            for key in CONTROLS:
                if key in fields:
                    return invalid(prefix + key, "unsupported_parameter")
    if not isinstance(operation, str) or operation not in OPERATIONS:
        return invalid("operation")
    models = available_models(OPERATIONS[operation], catalogs)
    if action == "list":
        if set(data) != {"action", "operation"}:
            return invalid("request")
        return {"source": "google-flow", "models": [
            options(operation, name) for name in sorted(models)]}, 200
    if action != "quote":
        return invalid("action")
    if set(data) - {"action", "operation", "model_id", "count", "spec"}:
        return invalid("request")
    model, count = data.get("model_id"), data.get("count")
    if not isinstance(model, str) or model not in models:
        return {"error": {"code": "capability_not_supported"}}, 422
    if type(count) is not int or count < 1:
        return invalid("count")
    if not isinstance(spec, dict):
        return invalid("spec")
    row = options(operation, model)
    for key, value in spec.items():
        if key not in row or not isinstance(row[key], list):
            return invalid("spec")
        if not any(type(value) is type(item) and value == item for item in row[key]):
            return invalid("spec." + key)
    if operation == "video.generate" and "duration_seconds" not in spec:
        return invalid("spec.duration_seconds")
    if operation == "image.edit" and "reference_count" not in spec:
        return invalid("spec.reference_count")
    # The legacy price map covers base generation only. No aliases or inferred surcharges.
    rate = prices.get(model) if isinstance(prices, dict) else None
    result = dict(source="google-flow", operation=operation, model_id=model, count=count,
                  status="unknown", unit="credits", amount=None, reason="rate_unknown")
    if type(rate) is int and rate >= 0 and not spec.get("video_count"):
        subtotal = str(rate * count)
        if "upscale" in spec:
            # Upscaling runs after generation and has no entry in the model price map.
            result.update(status="partial", reason="upscale_rate_unknown",
                          items=[dict(unit="credits", amount=subtotal)])
        else:
            result.update(status="estimated", reason=None, amount=subtotal)
    return result, 200
