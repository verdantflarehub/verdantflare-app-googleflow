"""A quote identity can reach only its own operations on the budget endpoint."""
import hmac
import logging


class QuoteAccess:
    def __init__(self, env, prefix, *reserved):
        self.channel = prefix
        keys = (prefix + "_IMAGE_BUDGET_TOKEN", prefix + "_VIDEO_BUDGET_TOKEN")
        unbound = all(k not in env for k in keys)
        self.shared = env.get(prefix + "_BUDGET_SHARED_ENABLED", "true" if unbound else "false")
        if self.shared not in ("true", "false"):
            raise ValueError("invalid_budget_compatibility")
        self.secrets = {}
        if self.shared == "true" and unbound:
            return
        used = set(reserved)
        used.update(value for key, value in env.items() if key.endswith("_TOKEN") and key not in keys)
        for key, domain in zip(keys, ("image-mcp", "video-mcp")):
            value = env.get(key, "")
            if (not value.isascii() or not value.isprintable() or len(value) < 32
                    or any(c.isspace() for c in value) or value in used):
                raise ValueError("independent_budget_tokens_required")
            used.add(value)
            self.secrets[domain] = ("Bearer " + value).encode()

    def identity(self, request):
        auth = request.headers.getlist("authorization")
        if request.method != "POST" or request.url.path != "/v1/budget" or len(auth) != 1:
            return None
        for domain, secret in self.secrets.items():
            if hmac.compare_digest(auth[0].encode(), secret):
                return domain
        return None

    def record(self, caller, dedicated, status):
        # Log only closed-set labels, never caller-supplied headers or bodies.
        if caller in ("image-mcp", "video-mcp"):
            logging.getLogger("uvicorn.budget").info(
                "budget channel=%s caller=%s identity=%s status=%d",
                self.channel, caller, "dedicated" if dedicated else "compatibility", status)
