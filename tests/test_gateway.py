import asyncio
from contextlib import asynccontextmanager
import hashlib
import io
import json
import logging
import subprocess
from pathlib import Path
import secrets
import tempfile
import unittest

import httpx
from mcp.client import Client
from mcp.server import MCPServer
from PIL import Image

from google_flow_gateway.dashboard import DashboardAssets, build
from google_flow_gateway import __version__
from google_flow_gateway.gflow_client import GFlow
from google_flow_gateway.gpu_lease import Lease
from google_flow_gateway.management import management
from google_flow_gateway.media import Media
from google_flow_gateway.policy import DEFAULTS, Error
from google_flow_gateway.queue import Queue, encode
from google_flow_gateway.server import Gateway, execution

logging.getLogger("httpx").setLevel(logging.WARNING)


class Clock:
    def __init__(self):
        self.now = 123456
    def __call__(self):
        return self.now


class FakeFlow:
    def __init__(self, root):
        self.mcp = MCPServer("fixture")
        self.authorized = True
        self.mode = "success"
        self.count = self.reads = self.total = self.active = self.peak = 0
        self.gate = asyncio.Event()
        self.gate.set()
        self.entered = asyncio.Queue()
        self.path = root / "result.png"
        Image.new("RGB", (4, 4)).save(self.path)
        self.price = 3

        @self.mcp.tool()
        def gflow_auth_status() -> dict:
            self.total += 1
            return {"status": "authenticated" if self.authorized else "unauthenticated"}

        @self.mcp.tool()
        def gflow_get_credits() -> dict:
            return {"credits": getattr(self, "balance", 10000)}

        @self.mcp.tool()
        def gflow_list_models() -> dict:
            return {"image": {"models": [{"aliases": ["nano2", "unlisted"]}]},
                    "video": {"models": [{"aliases": ["veo-lite"]}]}}

        @self.mcp.tool()
        def gflow_list_tools() -> dict:
            return {"tools": []}

        @self.mcp.tool()
        async def gflow_generate_image(prompt: str, model: str) -> dict:
            self.count += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
            await self.entered.put(True)
            try:
                await self.gate.wait()
                if self.mode == "unknown":
                    return {"status": "unrecognized"}
                if self.mode == "403":
                    return {"error": {"code": "UNUSUAL_ACTIVITY", "status": 403, "charged": "no"}}
                return {"status": "completed", "flow_media_id": "asset", "files": [str(self.path)], "credits_used": self.price}
            finally:
                self.active -= 1

        @self.mcp.tool()
        def gflow_download_media(media_id: str) -> dict:
            self.reads += 1
            return {"path": str(self.path), "media_id": media_id, "credits_used": self.price}

        @self.mcp.tool()
        def gflow_generate_video(prompt: str, model: str) -> dict:
            self.count += 1
            return {"status": "completed", "flow_media_id": "video-asset",
                    "files": [str(root / "fixture.mp4")], "credits_used": self.price}

        @self.mcp.tool()
        def gflow_upscale_image(media_id: str, scale: str = "2k") -> dict:
            if self.mode == "upscale_error":
                raise RuntimeError("upscale_failed")
            if self.mode == "upscale_missing":
                return {"path": str(root / "nonexistent-upscaled.png")}
            up_path = root / f"result_{scale}.png"
            Image.new("RGB", (8, 8)).save(up_path)
            return {"path": str(up_path), "media_id": media_id, "scale": scale}

        @self.mcp.tool()
        def gflow_upscale_video(media_id: str, scale: str = "1080p", project: str | None = None) -> dict:
            if self.mode == "upscale_error":
                raise RuntimeError("upscale_failed")
            if self.mode == "upscale_missing":
                return {"path": str(root / "nonexistent-upscaled.mp4")}
            return {"path": str(root / "fixture.mp4"), "media_id": media_id, "scale": scale}


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        base = Path(".test-work")
        base.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.clock = Clock()
        self.q = Queue(self.root / "q.sqlite", self.clock)
        self.addCleanup(lambda: self.q.db.close())
        self.fake = FakeFlow(self.root)
        self.g = Gateway(self.q, GFlow(lambda: Client(self.fake.mcp), {"nano2": 3}),
                         Media(self.root / "cache"), self.root, "org")
        token, admin = secrets.token_hex(32), secrets.token_hex(32)
        self.x = httpx.AsyncClient(transport=httpx.ASGITransport(app=execution(self.g, token)), base_url="http://test",
              headers={"Authorization": "Bearer " + token, "x-organization-id": "org", "x-project-id": "p",
                       "x-user-id": "user", "x-project-write": "true"})
        self.m = httpx.AsyncClient(transport=httpx.ASGITransport(app=management(self.g, admin, "station")), base_url="http://test",
              headers={"Authorization": "Bearer " + admin, "x-organization-id": "org",
                       "x-user-id": "operator", "x-station-id": "station"})
        self.addAsyncCleanup(self.x.aclose)
        self.addAsyncCleanup(self.m.aclose)

    async def test_budget_dedicated_pair_retires_shared_token(self):
        from unittest.mock import patch
        import os

        keys = {role: secrets.token_hex(32) for role in ("image", "video")}
        env = {"GOOGLE_FLOW_" + role.upper() + "_BUDGET_TOKEN": key for role, key in keys.items()}
        token = secrets.token_hex(32)
        with patch.dict(os.environ, env, clear=True):
            app = execution(self.g, token)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers=self.x.headers) as api:
            for role, other in (("image", "video"), ("video", "image")):
                body = {"action": "list", "operation": role + ".generate"}
                for secret, expected in ((keys[role], 200), (keys[other], 403), (token, 403)):
                    headers = {"Authorization": "Bearer " + secret, "X-Caller-Id": role + "-mcp"}
                    result = await api.post("/v1/budget", headers=headers, json=body)
                    self.assertEqual(result.status_code, expected)
                headers = {"Authorization": "Bearer " + keys[role]}
                self.assertEqual((await api.post("/v1/calls", headers=headers, json={})).status_code, 401)
            self.assertEqual(self.q.db.execute("select count(*) from calls").fetchone()[0], 0)
            self.assertEqual(self.fake.count, 0)

    async def test_retired_aliases_excluded_from_preflight_and_budget(self):
        from datetime import UTC, datetime
        from unittest.mock import patch
        raw = {"image": {"models": [{"aliases": ["nano2"]}]},
               "video": {"models": [{"aliases": ["veo-fast", "veo-quality"]},
                                    {"aliases": ["veo-lite"], "retires_on": "2026-12-08"},
                                    {"aliases": ["omni-1.2-flash"]}]}}
        listing = {"operation": "video.generate", "action": "list"}
        with patch.object(self.g.client, "tool", side_effect=[raw, {"tools": []}] * 3), \
                patch("google_flow_gateway.gflow_client.datetime") as clock:
            for day, expected in ((6, ["omni-1.2-flash", "veo-fast", "veo-lite", "veo-quality"]),
                                  (7, ["omni-1.2-flash", "veo-lite"]), (8, ["omni-1.2-flash"])):
                clock.now.return_value = datetime(2026, 12, day, tzinfo=UTC)
                catalog = (await self.x.get("/v1/capabilities")).json()["models"]
                self.assertEqual(catalog["video"], expected)
                self.assertEqual(catalog["image"], ["nano2"])
                rows = (await self.x.post("/v1/budget", json=listing)).json()["models"]
                self.assertEqual([row["model_id"] for row in rows], expected)

    async def test_retired_video_rejected_before_intent_preserves_existing_key(self):
        from datetime import UTC, datetime
        from unittest.mock import patch
        owner = encode(["org", "p", "user"])
        data = self.payload("original") | {"model": "veo-fast", "capability": "video"}
        key, payload = self.g.normalize(data)
        row = self.q.intent(owner, key, payload)
        self.assertTrue(self.q.admit(row["id"], 3, 100))
        self.q.outcome(row["id"], None, reason="acceptance_unknown")
        before = self.q.usage()
        self.g.client.budget_catalog = {"video": {"veo-lite": "2026-12-08"}}
        with patch("google_flow_gateway.gflow_client.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 8, tzinfo=UTC)
            for path, model in (("/v1/jobs", "veo-quality"), ("/v1/calls", "veo-fast"),
                                ("/v1/jobs", "veo-lite")):
                request = self.payload(model, path) | {"model": model, "capability": "video"}
                reply = await self.x.post(path, json=request)
                self.assertEqual(reply.status_code, 422)
                self.assertEqual(reply.json()["code"], "capability_not_supported")
                self.assertIsNone(self.q.find("key", model))
            replay = await self.x.post("/v1/calls", json=data)
            self.assertEqual(replay.json()["call_id"], row["id"])
            self.assertIsNone(replay.json()["accepted"])
        self.assertEqual(self.q.usage(), before)
        self.assertEqual(self.fake.total, 0)
        self.assertEqual(self.fake.count, 0)

    async def test_budget_observed_catalog(self):
        from unittest.mock import patch
        await self.g.client.catalog()
        with patch.object(self.g.client, "tool", side_effect=AssertionError("unexpected upstream call")):
            path = "/v1/budget"
            listing = {"action": "list", "operation": "image.generate"}
            rows = (await self.x.post(path, json=listing)).json()["models"]
            self.assertEqual([r["model_id"] for r in rows], ["nano2"])
            request = dict(listing, action="quote", model_id="nano3", count=1, spec={})
            self.assertEqual((await self.x.post(path, json=request)).status_code, 422)
            self.g.client.budget_catalog["video"] = {"veo-lite": "2000-01-01"}
            listing["operation"] = "video.generate"
            self.assertEqual((await self.x.post(path, json=listing)).json()["models"], [])

    async def test_budget_preserves_generation_subtotal_when_upscale_rate_is_missing(self):
        before = self.q.db.total_changes
        self.g.client.prices.update({"nano2": 3, "nano3": 0, "omni-1.2-flash": 10})
        self.g.client.prices.pop("nano21", None)
        for operation, model, spec, subtotal in (
            ("image.generate", "nano2", {"upscale": "2k"}, "6"),
            ("image.edit", "nano3", {"upscale": "4k", "reference_count": 1}, "0"),
            ("video.generate", "omni-1.2-flash", {"duration_seconds": 8, "upscale": "1080p"}, "20"),
            ("image.generate", "nano21", {"upscale": "2k"}, None),
            ("video.generate", "omni-1.2-flash",
             {"duration_seconds": 8, "video_count": 1, "upscale": "1080p"}, None),
        ):
            with self.subTest(model=model, spec=spec):
                req = dict(action="quote", operation=operation, model_id=model, count=2, spec=spec)
                response = await self.x.post("/v1/budget", json=req)
                self.assertEqual(response.status_code, 200)
                quote = response.json()
                self.assertIsNone(quote["amount"])
                if subtotal is None:
                    self.assertEqual((quote["status"], quote["reason"]), ("unknown", "rate_unknown"))
                    self.assertNotIn("items", quote)
                else:
                    self.assertEqual((quote["status"], quote["reason"]), ("partial", "upscale_rate_unknown"))
                    self.assertEqual(quote["items"], [{"unit": "credits", "amount": subtotal}])
        self.assertEqual(self.q.db.total_changes, before)
        self.assertEqual((self.fake.count, self.fake.reads), (0, 0))

    async def test_budget_only_reads_model_prices(self):
        self.g.client.prices.update({"veo-lite": 10, "veo-fast": 20, "veo-quality": 100})
        self.g.admitted = lambda: False
        before = self.q.db.total_changes
        path = "/v1/budget"
        listing = {"action": "list", "operation": "video.generate"}
        from datetime import UTC, datetime
        from unittest.mock import patch
        with patch("google_flow_gateway.gflow_client.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 6, tzinfo=UTC)
            for model, price in (("veo-lite", "10"), ("veo-fast", "20"), ("veo-quality", "100")):
                req = dict(listing, action="quote", model_id=model, count=1, spec={"duration_seconds": 8})
                result = (await self.x.post(path, json=req)).json()
                self.assertEqual((result["unit"], result["amount"]), ("credits", price))
            self.assertEqual((await self.x.post(path, json=dict(req, count=2))).json()["amount"], "200")
            clock.now.return_value = datetime(2026, 12, 7, tzinfo=UTC)
            rows = (await self.x.post(path, json=listing)).json()["models"]
            self.assertEqual({r["model_id"] for r in rows}, {"veo-lite", "omni-1.2-flash"})
            for model in ("veo-fast", "veo-quality"):
                denied = await self.x.post(path, json=dict(req, model_id=model))
                self.assertEqual(denied.status_code, 422)
                self.assertEqual(denied.json()["error"]["code"], "capability_not_supported")
        req["model_id"] = "veo-lite"
        for spec in ({"duration_seconds": 5}, {"duration_seconds": 8, "reference_count": True},
                     {"duration_seconds": 8, "approval": None}, {"prompt": "x"}):
            self.assertEqual((await self.x.post(path, json=dict(req, spec=spec))).status_code, 422)
        edit = dict(req, operation="image.edit", model_id="nano3", spec={"reference_count": 1})
        self.assertIsNone((await self.x.post(path, json=edit)).json()["amount"])
        self.assertEqual((await self.x.post(path, json=listing, headers={"x-project-write": "false"})).status_code, 403)
        self.assertEqual(self.q.db.total_changes, before)

    def payload(self, key, path="/v1/calls"):
        return {"idempotency_key" if path == "/v1/calls" else "request_id": key,
                "model": "nano2", "capability": "image", "parameters": {"prompt": "test"}}

    async def submit(self, key, path="/v1/calls"):
        res = await self.x.post(path, json=self.payload(key, path))
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    async def config(self, **changes):
        self.assertEqual((await self.m.put("/policy", json=changes)).status_code, 200)

    async def test_defaults_and_invalid_fields(self):
        self.assertEqual((await self.m.get("/policy")).json(), {
            "concurrency": 1, "min_interval_seconds": 0, "daily_submit_limit": 0,
            "on_unusual_activity": "pause", "cooldown_minutes": 0, "on_submission_unknown": "hold"})
        for field, value in [("concurrency", 0), ("concurrency", -1), ("on_submission_unknown", 0), ("on_unusual_activity", 0)]:
            with self.subTest(field=field, value=value):
                res = await self.m.put("/policy", json={field: value})
                self.assertEqual((res.status_code, res.json()["field"]), (422, field))
        self.assertEqual((await self.m.get("/policy")).json(), DEFAULTS)

    async def test_activity_counts_installation_calls(self):
        bare = {"Authorization": self.m.headers["authorization"]}
        res = await self.m.get("/v1/activity", headers=bare)
        self.assertEqual((res.status_code, res.json()),
                         (200, {"schema_version": 1, "scope": "installation", "submitted_count": 0, "active_count": 0}))
        await self.submit("activity-1")
        for state, active in (("pending", 1), ("dispatching", 1), ("running", 1), ("submission_unknown", 1),
                              ("succeeded", 0), ("failed", 0)):
            with self.subTest(state=state):
                with self.q.transaction():
                    self.q.db.execute("UPDATE calls SET state=?", (state,))
                res = await self.m.get("/v1/activity", headers=bare)
                self.assertEqual((res.status_code, res.json()["submitted_count"], res.json()["active_count"]),
                                 (200, 1, active))
        self.assertEqual((await self.x.get("/v1/activity")).status_code, 404)
        self.assertEqual((await self.m.get("/v1/activity", headers={"Authorization": "Bearer wrong"})).status_code, 401)
        with self.q.transaction():
            self.q.db.execute("UPDATE calls SET state='mystery'")
        self.assertEqual((await self.m.get("/v1/activity", headers=bare)).status_code, 503)

    async def test_dual_listener_scope(self):
        self.assertEqual((await self.x.get("/policy")).status_code, 404)
        self.assertEqual((await self.m.get("/v1/models")).status_code, 404)
        self.assertEqual((await self.m.get("/overview", headers={"authorization": self.x.headers["authorization"]})).status_code, 401)
        self.assertEqual((await self.x.get("/v1/models", headers={"authorization": self.m.headers["authorization"]})).status_code, 401)

    async def test_interval_thresholds_hot_reload(self):
        for limit in (5, 11):
            with self.subTest(limit=limit):
                await self.config(min_interval_seconds=0)
                await self.submit(f"start-{limit}")
                await self.config(min_interval_seconds=limit)
                self.clock.now += limit - 1
                key = f"b-{limit}"
                self.assertEqual((await self.submit(key))["state"], "pending")
                self.clock.now += 1
                self.assertEqual((await self.submit(key))["state"], "succeeded")
                self.clock.now += limit + 1
                self.assertEqual((await self.submit(f"after-{limit}"))["state"], "succeeded")
                await self.config(min_interval_seconds=0)
                self.assertEqual((await self.submit(f"zero-{limit}"))["state"], "succeeded")

    async def test_daily_submit_thresholds_hot_reload(self):
        for limit in (2, 3):
            await self.m.post("/channel/reset-count")
            await self.config(daily_submit_limit=limit)
            for n in range(limit):
                self.assertEqual((await self.submit(f"{limit}-{n}"))["state"], "succeeded")
            self.assertEqual((await self.submit(f"x-{limit}"))["state"], "pending")
            await self.config(daily_submit_limit=0)
            self.assertEqual((await self.submit(f"x-{limit}"))["state"], "succeeded")

    async def test_duplicate_quote_and_execution_fields_never_reach_queue(self):
        from unittest.mock import AsyncMock

        before = self.q.usage()
        self.g.dispatch = AsyncMock()
        quote = b'{"action":"quote","operation":"image.generate","model_id":"nano2",'
        for fields in (b'"count":4,"count":1,"spec":{}',
                       b'"count":1,"spec":{"reference_count":1,"reference_count":0}',
                       b'"count":1,"spec":{"budget_limit":0},"spec":{}'):
            response = await self.x.post("/v1/budget", content=quote + fields + b'}')
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {"error": {"code": "invalid_argument", "field": "request"}})
        for path in ("/v1/jobs", "/v1/calls"):
            raw = json.dumps(self.payload("duplicate", path)).encode()
            ambiguous = raw.replace(b'"parameters":', b'"parameters":{"budget_limit":0},"parameters":')
            response = await self.x.post(path, content=ambiguous)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["code"], "invalid_request")
        self.assertEqual(self.q.db.execute("SELECT count(*) FROM calls").fetchone()[0], 0)
        self.assertEqual(self.q.usage(), before)
        self.assertEqual(self.fake.total, 0)
        self.g.dispatch.assert_not_awaited()
        response = await self.x.post("/v1/budget", content=quote + b'"count":4,"spec":{}}')
        self.assertEqual(response.json()["amount"], "12")
        response = await self.x.post("/v1/calls", json=self.payload("duplicate"))
        self.assertEqual(response.json()["state"], "pending")
        self.g.dispatch.assert_awaited_once()

    async def test_quotes_without_execution_limits(self):
        for field in ("per_job_credit_limit", "daily_credit_limit"):
            self.assertEqual((await self.m.put("/policy", json={field: 1})).status_code, 422)
        for field in ("budget_limit", "points", "max_credits", "price_ceiling", "budget_unit",
                      "platform_points", "budget_per_call", "total_budget",
                      "budget", "quote_id", "approval", "approved", "approval_id", "budget_approved"):
            for extra in ({field: None}, {"parameters": {"prompt": "test", field: 0}}):
                res = await self.x.post("/v1/calls", json=self.payload("old") | extra)
                self.assertEqual(res.status_code, 422)
                self.assertEqual(res.json()["code"], "unsupported_parameter")
                self.assertEqual(res.json()["field"], field)
                self.assertIn("Update", res.json()["message"])
                self.assertFalse(res.json()["accepted"])
        self.g.client.prices.pop("nano2", None)
        spec = self.payload("price")
        spec.pop("idempotency_key")
        self.assertEqual((await self.x.post("/v1/cost", json=spec)).status_code, 404)
        inquiry = dict(action="quote", operation="image.generate", model_id="nano2", count=1, spec={})
        quote = (await self.x.post("/v1/budget", json=inquiry)).json()
        self.assertEqual((quote["status"], quote["amount"], quote["reason"]), ("unknown", None, "rate_unknown"))
        self.assertEqual(self.q.db.execute("select count(*) from calls").fetchone()[0], 0)
        self.assertEqual(self.fake.count, 0)
        self.assertEqual((await self.submit("unknown"))["state"], "succeeded")
        self.g.client.prices["nano2"] = 0
        zero = (await self.x.post("/v1/budget", json=inquiry)).json()
        self.assertEqual((zero["status"], zero["unit"], zero["amount"]), ("estimated", "credits", "0"))
        row = self.q.intent("org", "empty", spec)
        self.assertFalse(self.q.admit(row["id"], None, 0))
        self.assertEqual(self.q.find("id", row["id"])["reason"], "quota_exhausted")

    async def test_old_pending_requires_new_decision(self):
        owner = encode(["org", "p", "user"])
        before = self.q.usage()
        for limit in (0, 10):
            key, payload = self.g.normalize(self.payload(f"legacy-{limit}"))
            row = self.q.intent(owner, key, payload | {"budget_limit": limit})
            replay = await self.submit(key)
            lookup = await self.x.get("/v1/calls/by-idempotency/" + key)
            self.assertEqual(lookup.status_code, 200)
            for receipt in (replay, lookup.json()):
                self.assertEqual(receipt["call_id"], row["id"])
                self.assertEqual(receipt["state"], "failed")
                self.assertIs(receipt["accepted"], False)
                self.assertEqual(receipt["reason_code"], "unsupported_parameter")
                self.assertEqual(receipt["field"], "budget_limit")
                self.assertIn("Update", receipt["message"])
            self.assertEqual(self.q.find("id", row["id"])["payload"], row["payload"])
        self.assertEqual(self.fake.total, 0)
        self.assertEqual(self.q.usage(), before)

    async def test_legacy_replay_preserves_unknown_reserve_and_completed_charge(self):
        owner = encode(["org", "p", "user"])
        for name, accepted in (("completed", True), ("unknown", None)):
            key, payload = self.g.normalize(self.payload(name))
            row = self.q.intent(owner, key, payload)
            self.assertTrue(self.q.admit(row["id"], 3, 100))
            # Restore the pre-upgrade payload on a call that already passed admission.
            with self.q.transaction():
                self.q.db.execute("UPDATE calls SET payload=? WHERE id=?",
                                  (encode(payload | {"budget_limit": 8}), row["id"]))
            self.q.outcome(row["id"], accepted, spent=3 if accepted else None)
            original = dict(self.q.find("id", row["id"]))
            usage = self.q.usage()
            self.assertEqual(usage["credits"], 3)
            self.assertEqual(usage["reserved"], 0 if accepted else 3)
            for path in ("/v1/jobs", "/v1/calls"):
                receipt = await self.submit(key, path)
                self.assertEqual(receipt["call_id"], row["id"])
                self.assertIs(receipt["accepted"], accepted)
                self.assertEqual(receipt["reserved"], 0 if accepted else 3)
                self.assertEqual(receipt["credits"], 3 if accepted else None)
                self.assertNotIn("field", receipt)
                self.assertNotIn("message", receipt)
            self.assertEqual(dict(self.q.find("id", row["id"])), original)
            self.assertEqual(self.q.usage(), usage)
        self.assertEqual(self.fake.total, 0)

    async def test_cross_entry_concurrency_barrier(self):
        for limit in (1, 2):
            await self.config(concurrency=limit)
            self.fake.peak = 0
            self.fake.gate.clear()
            tasks = []
            try:
                for n in range(limit):
                    path = "/v1/jobs" if n % 2 else "/v1/calls"
                    tasks.append(asyncio.create_task(self.submit(f"run-{limit}-{n}", path)))
                    if n == 0:
                        await asyncio.wait_for(self.fake.entered.get(), 4)
                    else:
                        # A second admitted call waits for the same Chrome profile.
                        async with asyncio.timeout(4):
                            while self.q.db.execute(
                                "SELECT count(*) FROM calls WHERE state IN ('dispatching','running')"
                            ).fetchone()[0] < limit:
                                await asyncio.sleep(0.01)
                self.assertEqual((await self.submit(f"wait-{limit}", "/v1/jobs"))["state"], "pending")
                self.assertEqual(self.fake.peak, 1)
            finally:
                self.fake.gate.set()
                results = await asyncio.gather(*tasks)
                self.assertEqual([r["state"] for r in results], ["succeeded"] * limit)
                await self.g.tick()
                while not self.fake.entered.empty():
                    self.fake.entered.get_nowait()

    async def test_cross_entry_budget_and_failure_release(self):
        self.fake.balance = 5
        await self.config(concurrency=2, on_unusual_activity="continue")
        self.fake.gate.clear()
        self.fake.mode = "403"
        task = asyncio.create_task(self.submit("first"))
        try:
            await asyncio.wait_for(self.fake.entered.get(), 4)
            self.assertEqual((await self.submit("second", "/v1/jobs"))["state"], "failed")
            self.assertEqual(self.q.usage()["reserved"], 3)
            self.assertEqual(self.fake.count, 1)
        finally:
            self.fake.gate.set()
            await task
        self.assertEqual(self.q.usage(), {"reserved": 0, "submits": 0, "credits": 0})

    async def test_unusual_activity_actions_and_cooldown(self):
        self.fake.mode = "403"
        await self.config(on_unusual_activity="continue")
        await self.submit("continue")
        self.assertEqual(self.q.status()["status"], "active")
        await self.config(on_unusual_activity="pause")
        await self.submit("pause")
        self.clock.now += 9000
        self.assertEqual(self.q.status()["reason"], "unusual_activity")
        await self.m.post("/channel/resume")
        await self.config(cooldown_minutes=2)
        await self.submit("cool")
        self.clock.now += 119
        self.assertEqual(self.q.status()["status"], "paused")
        self.clock.now += 1
        self.assertEqual(self.q.status()["status"], "active")

    async def test_manual_resume_all_reasons_and_audit(self):
        for reason in ("manual", "unusual_activity", "credit_limit", "submission_unknown", "authorization_required"):
            with self.q.transaction():
                self.q.pause(reason)
            res = await self.m.post("/channel/resume")
            self.assertEqual(res.status_code, 200)
            log = (await self.m.get("/audit")).json()[0]
            self.assertEqual((log["actor"], log["detail"]["old"]["reason"], log["detail"]["new"]),
                             ("operator", reason, "active"))
        self.fake.authorized = False
        self.assertEqual((await self.x.post("/v1/calls", json=self.payload("noauth"))).status_code, 403)
        self.assertEqual(self.q.status()["reason"], "authorization_required")
        await self.m.post("/channel/resume")
        self.assertEqual((await self.x.post("/v1/calls", json=self.payload("again"))).status_code, 403)
        self.assertEqual(self.fake.count, 0)

    async def test_clear_cooldown_and_counter_reset_keep_history(self):
        await self.submit("keep")
        await self.config(cooldown_minutes=1)
        self.fake.mode = "403"
        await self.submit("pause")
        await self.m.post("/channel/clear-cooldown")
        self.clock.now += 120
        self.assertIsNone(self.q.status()["until"])
        self.assertEqual(self.q.status()["status"], "paused")
        self.assertEqual(self.q.usage()["credits"], 3)
        await self.m.post("/channel/reset-count")
        self.assertEqual(self.q.usage()["credits"], 0)
        self.assertEqual(len((await self.m.get("/calls")).json()), 2)
        actions = [r["action"] for r in (await self.m.get("/audit")).json()]
        self.assertIn("succeeded", actions)
        self.assertIn("clear-cooldown", actions)
        self.assertIn("reset-count", actions)

    async def test_idempotency_replay_conflict_and_project_access(self):
        call = await self.submit("same")
        for path in ("/v1/jobs", "/v1/calls"):
            self.assertEqual((await self.submit("same", path))["call_id"], call["call_id"])
            data = self.payload("same", path)
            data["parameters"]["prompt"] = "different"
            self.assertEqual((await self.x.post(path, json=data)).status_code, 409)
        self.assertEqual(self.fake.count, 1)
        self.assertEqual((await self.x.get("/v1/jobs/same", headers={"x-project-id":"other"})).status_code, 403)

    async def test_untrusted_context_denied_before_mcp(self):
        data = self.payload("forged")
        for headers in ({"x-organization-id": "other"}, {"x-project-write": "false"}):
            self.assertEqual((await self.x.post("/v1/calls", json=data, headers=headers)).status_code, 403)
        self.assertEqual((await self.x.post("/v1/calls", json=data | {"principal": {"admin": True}})).status_code, 422)
        self.assertEqual(self.fake.total, 0)

    async def test_cross_entry_unknown_hold_pause_no_auto_resubmit(self):
        self.fake.mode = "unknown"
        for i, action in enumerate(("hold", "pause")):
            await self.config(on_submission_unknown=action)
            key = "unknown-"+action
            call = await self.submit(key, "/v1/jobs")
            self.assertEqual((call["accepted"], call["state"]), (None, "submission_unknown"))
            self.assertEqual(self.q.status()["status"], "active" if action == "hold" else "paused")
            await self.g.tick()
            self.assertEqual((await self.submit(key))["call_id"], call["call_id"])
            self.assertEqual(self.fake.count, i+1)

    async def reconcile(self, action):
        self.fake.mode = "unknown"
        call = await self.submit("unknown")
        data = {"action": action, "revision": 0}
        if action == "bind":
            data["media_id"] = "asset"
        url = "/calls/"+call["call_id"]+"/reconcile"
        self.assertEqual((await self.m.post(url, json=data)).status_code, 200)
        self.assertEqual((await self.m.post(url, json=data)).status_code, 409)
        self.fake.mode = "success"
        await self.g.tick()
        await self.g.tick()
        self.assertEqual(self.fake.count, 2 if action == "retry" else 1)
        self.assertEqual(self.fake.reads, int(action == "bind"))
        self.assertEqual(self.q.usage()["reserved"], 0)
        self.assertEqual(self.q.usage()["credits"], 0 if action == "fail" else 3)
        self.assertEqual(self.q.find("key","unknown")["state"], "failed" if action == "fail" else "succeeded")

    async def test_reconcile_bind_existing(self):
        await self.reconcile("bind")

    async def test_reconcile_fail_release_once(self):
        await self.reconcile("fail")

    async def test_reconcile_retry_once(self):
        await self.reconcile("retry")

    async def test_restart_unknown_never_resubmitted(self):
        data = self.payload("interrupted")
        key, payload = self.g.normalize(data)
        row = self.q.intent("owner", key, payload)
        self.q.admit(row["id"], 3, 100)
        self.q.db.close()
        self.q = Queue(self.root / "q.sqlite", self.clock)
        self.g.q = self.q
        await self.g.tick()
        self.assertEqual(self.q.find("key", key)["state"], "submission_unknown")
        self.assertEqual(self.q.usage()["reserved"], 3)
        self.assertEqual(self.fake.count, 0)

    async def test_media_valid_spoof_digest_corrupt_path(self):
        raw = self.fake.path.read_bytes()
        async def upload(data, mime, digest=None):
            return await self.x.put("/v1/inputs", content=data, headers={"content-type": mime,
                            "x-content-sha256": digest or hashlib.sha256(data).hexdigest()})
        self.assertEqual((await upload(raw,"image/png")).status_code, 200)
        self.assertEqual((await upload(raw,"image/jpeg")).status_code, 422)
        self.assertEqual((await upload(raw,"image/png","0"*64)).status_code, 422)
        self.assertEqual((await upload(raw[:24],"image/png")).status_code, 422)
        data = self.payload("path")
        data["parameters"]["reference_images"] = ["../any.png"]
        self.assertEqual((await self.x.post("/v1/calls", json=data)).status_code, 422)
        self.assertEqual(self.fake.count, 0)
        call = await self.submit("valid")
        response = await self.x.get("/v1/calls/"+call["call_id"]+"/result")
        self.assertEqual(response.content, raw)
        self.assertEqual(response.headers["x-content-sha256"], hashlib.sha256(raw).hexdigest())

    async def test_dashboard_bundle_and_five_tabs(self):
        build(Path("dashboard"), self.root/"bundle", __version__)
        assets = DashboardAssets(self.root/"bundle")
        modules = [assets.asset(k)[0].decode() for k in assets.files if k.endswith(".mjs")]
        for label in ("账号", "调用记录", "审计日志", "模型与价目", "策略", "授权"):
            self.assertIn(label, "".join(modules))
        self.assertIn("sdk.app.request", "".join(modules))
        self.assertEqual(json.loads(assets.declaration)["appId"], "google-flow")

    async def test_missing_upstream_charge_preserves_result_and_reservation(self):
        self.fake.price = None
        result = await self.submit("missing-charge")
        self.assertEqual((result["state"], result["credits"], result["reserved"]), ("succeeded", None, 3))
        self.assertEqual((await self.x.get("/v1/jobs/missing-charge/content")).content, self.fake.path.read_bytes())
        self.assertEqual(self.fake.count, 1)

    async def test_valid_video_content_and_cache_integrity(self):
        target = self.root / "fixture.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=16x16:r=1",
                        "-frames:v", "2", "-c:v", "mpeg4", "-movflags", "+faststart", str(target)], check=True)
        raw = target.read_bytes()
        meta = self.g.media.put(raw, "video/mp4")
        self.assertEqual((meta["width"],meta["height"],meta["duration"]), (16,16,2))
        self.assertEqual(self.g.media.read(meta["sha256"]), raw)
        with self.assertRaises(Error):
            self.g.media.put(raw[:30], "video/mp4")
        (self.g.media.root / meta["sha256"]).write_bytes(b"changed")
        with self.assertRaises(Error):
            self.g.media.read(meta["sha256"])

    async def artifact_response_loss(self, stage):
        from artifact_fixture import check_response_loss
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=16x16:r=1",
                        "-frames:v", "2", "-c:v", "mpeg4", "-movflags", "+faststart",
                        str(self.root / "fixture.mp4")], check=True)
        self.g.client.prices["veo-lite"] = 3
        data = self.payload("video-task", "/v1/jobs") | {"model":"veo-lite", "capability":"video"}
        response = await self.x.post("/v1/jobs", json=data)
        self.assertEqual(response.json()["state"], "succeeded")
        if self.g.client._account_refresh_task is not None:
            await self.g.client._account_refresh_task
        raw = await self.x.get("/v1/jobs/video-task/content")
        self.assertEqual(raw.status_code, 200)
        path = self.root / "consumer.mp4"
        path.write_bytes(raw.content)
        await asyncio.to_thread(check_response_loss, self, self.root, stage, path)
        self.assertEqual(self.fake.count, 1)

    async def test_video_artifact_prepare_response_lost(self):
        await self.artifact_response_loss("prepare")

    async def test_video_artifact_put_response_lost(self):
        await self.artifact_response_loss("put")

    async def test_video_artifact_commit_response_lost(self):
        await self.artifact_response_loss("commit")

    async def test_veo_quality_rejects_reference_images_at_gateway(self):
        data = self.payload("vq-ref", "/v1/jobs") | {
            "model": "veo-quality",
            "capability": "video",
            "parameters": {"prompt": "dance", "aspect": "9:16", "duration": 8, "reference_images": ["a" * 64]},
        }
        response = await self.x.post("/v1/jobs", json=data)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {"code": "invalid_field", "field": "reference_images"})
        self.assertEqual(self.fake.count, 0)

    async def test_collection_restart_never_submits_upscale_twice(self):
        from unittest.mock import AsyncMock, Mock
        from google_flow_gateway.server import view

        for kind, model, scale, actual in (("image", "nano2", "2k", 7),
                                           ("video", "omni-1.2-flash", "1080p", None)):
            with self.subTest(kind=kind):
                payload = dict(capability=kind, model=model, parameters={"upscale": scale})
                cid = self.q.intent("test", kind, payload)["id"]
                self.assertTrue(self.q.admit(cid, 3, 500))
                self.q.generation_completed(cid, "asset", actual)
                client = self.g.client
                reply = {"path": str(self.fake.path), "credits_used": 99}
                interrupted = kind == "video"
                client.tool = AsyncMock(side_effect=[asyncio.CancelledError() if interrupted else reply, reply])
                self.g.media.collect = Mock(side_effect=Error("invalid_media"))
                saved = self.q.find("id", cid)
                with self.assertRaises(asyncio.CancelledError if interrupted else Error):
                    await self.g.collect(saved, {"files": ["original"]})
                self.q.db.close()
                self.q = Queue(self.root / "q.sqlite", self.clock)
                self.g.q = self.q
                self.g.media.collect = Mock(return_value={"mime": kind})
                await self.g.collect(self.q.find("id", cid))
                calls = [call.args[0] for call in client.tool.await_args_list]
                self.assertEqual(calls, ["gflow_upscale_" + kind, "gflow_download_media"])
                row = self.q.intent("test", kind, payload)
                self.assertEqual((row["id"], row["state"], view(row)["credits"], row["reserve"]),
                                 (cid, "succeeded", actual, 3 if actual is None else 0))
                with self.assertRaises(Error) as stale:
                    self.q.claim_upscale(saved)
                self.assertEqual(stale.exception.code, "revision_conflict")
                meta = json.loads(self.q.db.execute("SELECT metadata FROM results WHERE id=?", (cid,)).fetchone()[0])
                self.assertEqual((meta["upscale_status"], meta["upscale_target"]), ("fallback_original", scale))

    async def test_upscale_succeeded_and_fallback_original(self):
        for mode, expected_status in (
            ("success", "upscaled"),
            ("upscale_error", "fallback_original"),
            ("upscale_missing", "fallback_original"),
        ):
            with self.subTest(mode=mode):
                self.fake.mode = mode
                key = f"up-{mode}"
                data = self.payload(key, "/v1/calls")
                data["parameters"]["upscale"] = "2k"
                res = await self.x.post("/v1/calls", json=data)
                self.assertEqual(res.status_code, 200, res.text)
                body = res.json()
                self.assertEqual(body["state"], "succeeded")
                self.assertEqual(body["upscale_status"], expected_status)
                self.assertEqual(body["upscale_target"], "2k")

    async def test_video_edit_request_check_and_pre_send_refusal_vs_unknown(self):
        from google_flow_gateway.video_edit import (
            _strip_audio_for_flow_upload,
            _video_edit_request_check,
            classify_video_edit_exception,
        )
        from gflow_cli.api.transports._mc_common import ABORTED_BEFORE_SEND
        from gflow_cli.errors import GFlowError, WireFormatError

        vid_id = "vid-11111111"
        img_id = "img-22222222"
        check = _video_edit_request_check(vid_id, (img_id,))

        self.assertIsNone(check("other_rpc", ""))
        self.assertIsInstance(check("jIps6", ""), WireFormatError)
        self.assertIsInstance(check("jIps6", f"{vid_id} {img_id}"), WireFormatError)
        self.assertIsInstance(check("jIps6", f"macaron_cookie_edit {vid_id}"), WireFormatError)
        self.assertIsInstance(check("jIps6", f"macaron_cookie_edit {img_id}"), WireFormatError)
        self.assertIsNone(check("jIps6", f"macaron_cookie_edit {vid_id} {img_id}"))

        refused_exc = WireFormatError(detail="submit_refused_before_send", route="batchexecute:jIps6")
        refused_exc.charged = "no"
        refused_exc.remediation_hint = ABORTED_BEFORE_SEND
        refused_res = classify_video_edit_exception(refused_exc, entered_submit=True)
        self.assertEqual(refused_res["error"]["charged"], "no")
        self.assertIs(refused_res["error"]["accepted"], False)

        pre_click_res = classify_video_edit_exception(RuntimeError("video_reference_attach_timeout"), entered_submit=False)
        self.assertEqual(pre_click_res["error"]["charged"], "no")
        self.assertIs(pre_click_res["error"]["accepted"], False)

        post_click_exc = GFlowError(detail="timed out waiting for workflow media id", charged="maybe")
        unknown_res = classify_video_edit_exception(post_click_exc, entered_submit=True)
        self.assertEqual(unknown_res["error"]["charged"], "maybe")
        self.assertIsNone(unknown_res["error"]["accepted"])

        # Dispatch integration: pre-send refusal -> failed/rejected (reserve=0), post-click timeout -> submission_unknown (reserve=10)
        target = self.root / "fixture_with_audio.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=16x16:r=1",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        "-frames:v", "2", "-c:v", "mpeg4", "-c:a", "aac", "-shortest",
                        "-movflags", "+faststart", str(target)], check=True)
        stripped = _strip_audio_for_flow_upload(target)
        stripped_path = self.root / "stripped.mp4"
        stripped_path.write_bytes(stripped)
        streams = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(stripped_path)],
            capture_output=True, text=True, check=True,
        ).stdout.strip().splitlines()
        self.assertEqual(streams, ["video"])
        vraw = target.read_bytes()
        vdigest = hashlib.sha256(vraw).hexdigest()
        iraw = self.fake.path.read_bytes()
        idigest = hashlib.sha256(iraw).hexdigest()
        self.assertEqual((await self.x.put("/v1/inputs", content=vraw, headers={"content-type": "video/mp4", "x-content-sha256": vdigest})).status_code, 200)
        self.assertEqual((await self.x.put("/v1/inputs", content=iraw, headers={"content-type": "image/png", "x-content-sha256": idigest})).status_code, 200)
        self.g.client.prices["omni-1.2-flash"] = 10

        orig_catalog = self.g.client.catalog
        async def _fake_catalog():
            cat = await orig_catalog()
            cat["models"]["video"] = sorted(set(cat["models"]["video"]) | {"omni-1.2-flash"})
            return cat
        self.g.client.catalog = _fake_catalog

        async def _mock_pre_send(**kwargs):
            self.assertNotIn("max_credits", kwargs)
            return refused_res
        self.g.client.generate_video_edit = _mock_pre_send
        job1 = {
            "request_id": "edit-refused",
            "model": "omni-1.2-flash",
            "capability": "video",
            "parameters": {"prompt": "swap", "aspect": "16:9", "duration": 3, "reference_images": [idigest], "reference_videos": [vdigest]},
        }
        r1 = (await self.x.post("/v1/jobs", json=job1)).json()
        self.assertEqual((r1["state"], r1["accepted"], r1["reason_code"], r1["reserved"]), ("failed", False, "rejected", 0))

        async def _mock_local(**kwargs):
            self.assertNotIn("max_credits", kwargs)
            return classify_video_edit_exception(AttributeError("private-prompt"), entered_submit=False, stage="settings")

        self.g.client.generate_video_edit = _mock_local
        local = dict(job1, request_id="edit-local")
        reply = (await self.x.post("/v1/jobs", json=local)).json()
        self.assertEqual((reply["reason_code"], reply["reserved"]), ("edit_adapter_error", 0))
        log = self.q.db.execute("SELECT detail FROM audit WHERE action='failed' ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        self.assertNotIn("private-prompt", log)
        self.assertEqual(json.loads(log)["diagnostic"], {"stage": "settings", "type": "AttributeError"})

        async def _mock_unknown(**kwargs):
            from types import SimpleNamespace
            kwargs["on_started"](SimpleNamespace(project_id="project", workflow_id="workflow",
                                                 media_id="output", prompt="private-prompt"))
            return unknown_res
        self.g.client.generate_video_edit = _mock_unknown
        job2 = dict(job1, request_id="edit-unknown")
        r2 = (await self.x.post("/v1/jobs", json=job2)).json()
        self.assertEqual((r2["state"], r2["accepted"], r2["reason_code"], r2["reserved"]), ("submission_unknown", None, "acceptance_unknown", 10))

        self.assertIsNone(r2["credits"])
        await self.g.tick()
        replay = (await self.x.post("/v1/jobs", json=job2)).json()
        self.assertEqual(replay["call_id"], r2["call_id"])
        audit = self.q.db.execute("SELECT detail FROM audit WHERE action='edit_started'").fetchall()
        self.assertEqual([json.loads(r[0]) for r in audit], [
            {"call_id": r2["call_id"], "account_id": "default", "revision": 0, "project_id": "project", "workflow_id": "workflow", "media_id": "output"}
        ])

        from unittest.mock import AsyncMock
        self.g.client.generate_video_edit = AsyncMock(return_value={
            "status": "ok", "flow_media_id": "output", "files": [str(target)], "credits_used": 7,
        })
        completed = (await self.x.post("/v1/jobs", json=dict(job1, request_id="edit-done"))).json()
        self.assertEqual((completed["state"], completed["credits"], completed["reserved"]), ("succeeded", 7, 0))

    async def test_generation_charge_survives_download_and_restart(self):
        from unittest.mock import AsyncMock, Mock
        from google_flow_gateway.server import view
        self.g.media.collect = Mock(return_value={"mime": "image/png"})
        self.g.client.cached_account = AsyncMock(return_value={"authorized": True, "credits": 500})
        self.g.client.catalog = AsyncMock(return_value={"models": {"image": ["nano2"], "video": ["veo-lite"]}})
        self.g.client.trigger_account_refresh = Mock()
        self.g.client.prices["veo-lite"] = 10
        for kind, model, rate in (("image", "nano2", 3), ("video", "veo-lite", 10)):
            for actual in (17, 0, None):
                with self.subTest(kind=kind, actual=actual):
                    key = f"{kind}-{actual}"
                    payload = dict(capability=kind, model=model, parameters={"prompt": "test"})
                    row = self.q.intent("test", key, payload)
                    self.g.client.tool = AsyncMock(side_effect=[
                        {"flow_media_id": "media", "credits_used": actual},
                        {"path": None}, {"path": "download", "credits_used": 99}])
                    await self.g.dispatch(row)
                    reopened = Queue(self.root / "q.sqlite", self.clock)
                    try:
                        saved = reopened.find("key", key)
                    finally:
                        reopened.db.close()
                    reserve = rate if actual is None else 0
                    self.assertEqual((view(saved)["credits"], saved["reserve"]), (actual, reserve))
                    await self.g.collect(saved)
                    final = self.q.intent("test", key, payload)
                    await self.g.dispatch(final)
                    self.assertEqual((final["state"], view(final)["credits"], final["reserve"]),
                                     ("succeeded", actual, reserve))
                    self.assertEqual(self.g.client.tool.await_count, 3)
        self.assertEqual(self.q.usage()["credits"], 34)
        self.assertEqual(self.q.usage()["reserved"], 13)

    async def test_legacy_unknown_and_download_are_not_zero_charge(self):
        from unittest.mock import AsyncMock, Mock
        from google_flow_gateway.server import view
        self.g.client.tool = AsyncMock(return_value={"path": "download", "credits_used": 0})
        self.g.media.collect = Mock(return_value={"mime": "image/png"})
        for amount in (0, 3):
            payload = dict(capability="image", model="nano2", parameters={"prompt": "test"})
            cid = self.q.intent("test", f"old-{amount}", payload)["id"]
            self.assertTrue(self.q.admit(cid, amount, 100))
            self.assertIsNone(view(self.q.find("id", cid))["credits"])
            self.q.outcome(cid, None, reason="acceptance_unknown")
            unknown = self.q.find("id", cid)
            self.assertIsNone(view(unknown)["credits"])
            self.assertEqual(unknown["reserve"], amount)
            self.q.reconcile(cid, unknown["revision"], "bind", "test", media="existing")
            await self.g.collect(self.q.find("id", cid))
            result = view(self.q.find("id", cid))
            self.assertEqual((result["credits"], result["reserved"]), (None, amount))

    async def test_generation_timeout_preserves_charge_certainty(self):
        from google_flow_gateway.server import view
        payload = dict(capability="video", model="veo-lite", parameters={"prompt": "test"})
        for name, actual in (("legacy", None), ("missing", None), ("zero", 0), ("paid", 7)):
            cid = self.q.intent("test", name, payload)["id"]
            self.assertTrue(self.q.admit(cid, 10, 100))
            if name == "legacy":
                self.q.outcome(cid, True, media="existing")
            else:
                self.q.generation_completed(cid, "new", actual)
            self.g._fail_collect_timeout(self.q.find("id", cid))
            result = view(self.q.find("id", cid))
            self.assertEqual((result["state"], result["credits"], result["reserved"], result["reason_code"]),
                             ("failed", actual, 0, "collect_timeout"))

    async def test_edit_receipt_survives_download_and_restart(self):
        from unittest.mock import AsyncMock, Mock
        from google_flow_gateway.server import view
        payload = dict(capability="video", model="omni-1.2-flash",
                       parameters={"reference_videos": ["source"]})
        self.g.media.collect = Mock(return_value={"mime": "video/mp4"})
        self.g.client.tool = AsyncMock(return_value={"path": "clip.mp4", "credits_used": 0})
        for index, (actual, expected) in enumerate(((17, 17), (0, 0), (None, None), (False, None),
                                                   (-1, None), ("24", None), (2**63, None))):
            with self.subTest(actual=actual):
                cid = self.q.intent("test", f"edit-{index}", payload)["id"]
                self.q.admit(cid, 24, 1000)
                self.q.generation_completed(cid, "clip", actual)
                self.q.generation_completed(cid, "other", 99)
                with self.subTest(stage="restart"):
                    reopened = Queue(self.root / "q.sqlite", self.clock)
                    row = reopened.find("id", cid)
                    reopened.db.close()
                    self.assertEqual(row["media"], "clip")
                    self.assertEqual(view(row)["credits"], expected)
                await self.g.collect(row)
                result = view(self.q.find("id", cid))
                reserve = 24 if expected is None else 0
                self.assertEqual((result["state"], result["credits"], result["reserved"]),
                                 ("succeeded", expected, reserve))
                log = self.q.db.execute("SELECT detail FROM audit WHERE action='succeeded' ORDER BY id DESC LIMIT 1").fetchone()
                audit = json.loads(log[0])
                self.assertEqual((audit["actual_credits"], audit["reserved"]), (expected, reserve))
        self.assertEqual(self.q.usage()["credits"], 17)
        self.assertEqual(self.q.usage()["reserved"], 120)

    async def test_edit_collection_timeout_keeps_unconfirmed_reserve(self):
        from google_flow_gateway.server import view
        payload = dict(capability="video", model="omni-1.2-flash", parameters={"reference_videos": ["source"]})
        for index, actual in enumerate((None, 12, 0)):
            cid = self.q.intent("test", f"timeout-{index}", payload)["id"]
            self.q.admit(cid, 24, 1000)
            self.q.generation_completed(cid, "clip", actual)
            self.g._fail_collect_timeout(self.q.find("id", cid))
            result = view(self.q.find("id", cid))
            self.assertEqual((result["state"], result["credits"], result["reserved"]),
                             ("failed", actual, 24 if actual is None else 0))

    async def test_cleanup_unknown_releases_reserve_and_isolates_owner(self):
        self.fake.mode = "unknown"
        res = await self.submit("stuck-1")
        self.assertEqual((res["state"], res["accepted"]), ("submission_unknown", None))

        # Cross-project caller cannot clean another project's call
        other_headers = {
            "X-Project-Id": "p-other",
            "X-Project-Write": "true",
        }
        other_resp = await self.x.post("/v1/calls/cleanup-unknown", headers=other_headers, json={"operation_ids": ["stuck-1"]})
        self.assertEqual(other_resp.status_code, 200, other_resp.text)
        self.assertEqual(other_resp.json(), {"cleaned_count": 0, "rejected_operations": []})
        self.assertEqual(self.q.find("key", "stuck-1")["state"], "submission_unknown")

        # Same owner cleans and releases reserve
        clean_resp = await self.x.post("/v1/calls/cleanup-unknown", json={"operation_ids": ["stuck-1"]})
        self.assertEqual(clean_resp.status_code, 200, clean_resp.text)
        self.assertEqual(clean_resp.json(), {"cleaned_count": 1, "rejected_operations": ["stuck-1"]})
        row = self.q.find("key", "stuck-1")
        self.assertEqual((row["state"], row["accepted"], row["reserve"], row["reason"]), ("failed", 0, 0, "cleaned_unknown"))
