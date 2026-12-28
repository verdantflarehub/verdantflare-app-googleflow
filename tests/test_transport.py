import asyncio
import secrets
import socket
import subprocess
import sys
import unittest

from mcp.server import MCPServer
import uvicorn

from google_flow_gateway.gflow_client import GFlow, local_session
from google_flow_gateway.runtime import Listener


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def test_budget_events_survive_both_listener_configs(self):
        # Run in isolation because configuring Uvicorn changes process-wide logging.
        result = subprocess.run([sys.executable, "-c", """
import logging
from google_flow_gateway.runtime import listener_config
from google_flow_gateway.quote_access import QuoteAccess
for _ in range(2):
    assert not listener_config(None).access_log
logging.getLogger("uvicorn.error").info("private")
access = QuoteAccess({}, "GOOGLE_FLOW")
access.record("image-mcp", None, 200)
access.record("video-mcp", "video-mcp", 403)
access.record("private", None, 200)
"""], check=True, capture_output=True, text=True)
        self.assertEqual([line.split("budget ", 1)[-1] for line in result.stderr.splitlines()], [
            "channel=GOOGLE_FLOW caller=image-mcp identity=compatibility status=200",
            "channel=GOOGLE_FLOW caller=video-mcp identity=dedicated status=403",
        ])
        self.assertEqual(result.stdout, "")

    async def test_loopback_streamable_mcp_bearer_and_redaction(self):
        fake = MCPServer("offline")
        seen = []
        token = secrets.token_urlsafe(32)

        @fake.tool()
        def gflow_auth_status() -> dict:
            return {"status": "authenticated", "user_email": "private"}

        @fake.tool()
        def gflow_get_credits() -> dict:
            return {"credits": 14, "service_tier": "fixture"}

        target = fake.streamable_http_app(stateless_http=True, json_response=True)
        async def guarded(scope, receive, send):
            if scope["type"] == "http":
                seen.append(dict(scope["headers"]).get(b"authorization") == ("Bearer " + token).encode())
            await target(scope, receive, send)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            sock.setblocking(False)
            port = sock.getsockname()[1]
            server = Listener(uvicorn.Config(guarded, access_log=False, log_level="error", ws="none"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(8):
                    while not server.started:
                        await asyncio.sleep(.02)
                    account = await GFlow(local_session(token, port)).account()
                self.assertEqual(account["authorized"], True)
                self.assertEqual(account["credits"], 14)
                self.assertEqual(account["tier"], "fixture")
                self.assertEqual(account["email"], "private")
                self.assertIsInstance(account["updated_at"], float)
                self.assertTrue(seen)
                self.assertTrue(all(seen))
            finally:
                server.should_exit = True
                await task
