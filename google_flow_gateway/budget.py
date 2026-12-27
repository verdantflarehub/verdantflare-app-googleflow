"""Pure Flow model discovery and whole-order credit estimates."""
from datetime import UTC, date, datetime

from gflow_cli.api.model_catalog import retires_on
from gflow_cli.api.video import VideoModel

from .gflow_client import IMAGE_UPSCALES, MODELS, VIDEO_MODEL_LIMITS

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


def available_models(kind, catalogs):
    # No account refresh or upstream requests. Only narrow the configured set
    # with catalogs that were already read by normal gateway operations.
    today = datetime.now(UTC).date()
    models = set(MODELS[kind])
    for alias in tuple(models):
        end = retires_on(VideoModel.from_cli(alias)) if kind == "video" else None
        if end is not None and today >= end:
            models.discard(alias)
    for catalog in catalogs:
        models.intersection_update(catalog[kind])
        if kind == "video":
            for alias in tuple(models):
                end = catalog[kind][alias]
                if end is not None:
                    try:
                        if today < date.fromisoformat(end):
                            continue
                    except (TypeError, ValueError):
                        pass
                    models.discard(alias)
    return models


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
    known = type(rate) is int and rate >= 0 and "upscale" not in spec and not spec.get("video_count")
    return dict(source="google-flow", operation=operation, model_id=model, count=count,
                status="estimated" if known else "unknown", unit="credits",
                amount=str(rate * count) if known else None,
                reason=None if known else "rate_unknown"), 200
