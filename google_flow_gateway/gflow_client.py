"""Public tools on the loopback MCP service. Never expose raw upstream errors."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime

from gflow_cli.api.model_catalog import retires_on
from gflow_cli.api.video import VideoModel

import httpx2
from mcp.client.streamable_http import streamable_http_client
from .policy import Error

MODELS = {"image": {"nano3", "nano2", "nano21", "nano-pro"}, "video": {"veo-lite", "veo-fast", "veo-quality", "omni-1.2-flash"}}
IMAGE_UPSCALES = ("2k", "4k")
VIDEO_MODEL_LIMITS = {
    "veo-lite": {"max_refs": 3, "max_video_refs": 0, "durations": (4, 6, 8), "upscales": ()},
    "veo-fast": {"max_refs": 3, "max_video_refs": 0, "durations": (4, 6, 8), "upscales": ("1080p",)},
    "veo-quality": {"max_refs": 0, "max_video_refs": 0, "durations": (4, 6, 8), "upscales": ("1080p",)},
    "omni-1.2-flash": {"max_refs": 7, "max_video_refs": 1, "durations": (3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15), "upscales": ("1080p",)},
}
UNAUTHENTICATED_STATUSES = {"unauthenticated", "not_authenticated", "expired", "signed_out", "logged_out"}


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


class GFlow:
    def __init__(self, session, prices=None, initial_snapshot=None, on_snapshot=None):
        self.session = session
        self.prices = prices or {}
        self._account_lock = asyncio.Lock()
        self._on_snapshot = on_snapshot
        if isinstance(initial_snapshot, dict) and initial_snapshot.get("authorized") is not None:
            self._account_cache = dict(initial_snapshot)
        else:
            self._account_cache = None
        # Keep cached_at at 0.0 so a persisted snapshot renders immediately on restart
        # while triggering an asynchronous background refresh on first read.
        self._account_cached_at = 0.0
        self._account_refresh_task = None

    def _persist_snapshot(self, value):
        if self._on_snapshot is not None:
            try:
                self._on_snapshot(dict(value))
            except Exception:
                pass

    async def _call_tool(self, name, **arguments):
        try:
            async with self.session() as session:
                reply = await session.call_tool(name, arguments)
                value = reply.structured_content
                if value is None:
                    value = json.loads(reply.content[0].text)
                if not isinstance(value, dict):
                    raise ValueError()
                return value
        except Exception:
            raise Error("channel_unavailable", 503) from None

    async def tool(self, name, **arguments):
        # Serialize Chrome-profile-touching tools with account() on the same slot
        # to prevent concurrent profile_locked collisions with background refresh.
        if name in ("gflow_list_models", "gflow_list_tools"):
            return await self._call_tool(name, **arguments)
        async with self._account_lock:
            return await self._call_tool(name, **arguments)

    async def account(self):
        async with self._account_lock:
            auth = await self._call_tool("gflow_auth_status")
            status = auth.get("status")
            if status in ("throttled", "error", "unavailable", "profile_locked"):
                raise Error("channel_unavailable", 503)
            if status in UNAUTHENTICATED_STATUSES:
                value = {"authorized": False, "credits": None, "email": auth.get("user_email"), "tier": None, "updated_at": time.time()}
                self._account_cache = value
                self._account_cached_at = time.monotonic()
                self._persist_snapshot(value)
                return dict(value)
            if status != "authenticated":
                raise Error("channel_unavailable", 503)
            result = await self._call_tool("gflow_get_credits")
            balance = result.get("credits")
            if type(balance) is not int or balance < 0:
                raise Error("balance_unavailable", 503)
            value = {
                "authorized": True,
                "credits": balance,
                "email": result.get("email") or auth.get("user_email"),
                "tier": result.get("service_tier") or result.get("user_paygate_tier") or result.get("sku"),
                "updated_at": time.time(),
            }
            self._account_cache = value
            self._account_cached_at = time.monotonic()
            self._persist_snapshot(value)
            return dict(value)

    async def generate_video_edit(self, *, prompt, video_path, reference_images, aspect, duration, output_dir, on_started=None):
        from pathlib import Path
        from .video_edit import classify_video_edit_exception, generate_video_edit as _run_edit
        async with self._account_lock:
            try:
                return await _run_edit(
                    prompt=prompt,
                    video_path=Path(video_path),
                    reference_images=[Path(p) for p in reference_images],
                    aspect=aspect,
                    duration=duration,
                    on_started=on_started,
                    output_dir=Path(output_dir),
                )
            except Exception as exc:
                return classify_video_edit_exception(exc, entered_submit=False)

    def trigger_account_refresh(self):
        if self._account_refresh_task is None or self._account_refresh_task.done():
            async def _run():
                try:
                    await self.account()
                except Exception:
                    pass
            self._account_refresh_task = asyncio.create_task(_run())
        return self._account_refresh_task

    async def cached_account(self, ttl=60.0, max_wait=1.5):
        now = time.monotonic()
        if self._account_cache is not None:
            if now - self._account_cached_at >= ttl:
                self.trigger_account_refresh()
            return dict(self._account_cache)
        task = self.trigger_account_refresh()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=max_wait)
        except asyncio.TimeoutError:
            pass
        if self._account_cache is not None:
            return dict(self._account_cache)
        return {"authorized": None, "credits": None}

    async def catalog(self):
        raw = await self.tool("gflow_list_models")
        tools = await self.tool("gflow_list_tools")
        # Retain only public model metadata, never credentials or account details.
        # A tool can return an error object instead of a catalog. Keep the last
        # complete snapshot and let the scheduler try other eligible accounts.
        def rows(obj, field):
            value = obj.get(field) if isinstance(obj, dict) else None
            if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
                raise Error("channel_unavailable", 503)
            return value

        observed = {}
        for kind, allowed in MODELS.items():
            observed[kind] = {}
            for item in rows(raw.get(kind), "models"):
                aliases = item.get("aliases")
                if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
                    raise Error("channel_unavailable", 503)
                for alias in aliases:
                    if alias in allowed:
                        end = item.get("retires_on")
                        # A later row must never silently undo an earlier retirement.
                        if kind == "video" and alias in observed[kind] and observed[kind][alias] != end:
                            raise Error("channel_unavailable", 503)
                        observed[kind][alias] = end
        names = [item.get("name") for item in rows(tools, "tools")]
        if not all(isinstance(name, str) and name for name in names):
            raise Error("channel_unavailable", 503)
        self.budget_catalog = observed
        return {"models": {kind: sorted(available_models(kind, (observed,))) for kind in observed}, "tools": names}

    def quote(self, payload):
        amount = self.prices.get(payload["model"])
        return amount if type(amount) is int and amount >= 0 else None


def local_session(token, port=18000, timeout=600.0):
    @asynccontextmanager
    async def session():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token},
                                      trust_env=False, follow_redirects=False,
                                      timeout=httpx2.Timeout(timeout, connect=10.0)) as http:
            async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http) as streams:
                from mcp.client import ClientSession
                async with ClientSession(*streams) as client:
                    await client.initialize()
                    yield client
    return session
