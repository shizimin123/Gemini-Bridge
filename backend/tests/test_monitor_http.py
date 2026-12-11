"""Unit tests for the optional /monitor/* HTTP endpoints and monitor-token CLI."""

import hashlib
import json
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from starlette.testclient import TestClient

from gemini_bridge.control_store import Store
from gemini_bridge.monitor import ensure_monitor_token, redact_sensitive
from gemini_bridge.owner_auth import OwnerAuth
from gemini_bridge.service import build_app
from gemini_bridge.settings import write_json

ORIGIN = "https://gb.example.test"


class MonitorHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.proj_dir = self.state / "demo"
        self.proj_dir.mkdir()
        write_json(
            self.state / "projects.json",
            {
                "default": "demo",
                "projects": {
                    "demo": {
                        "root": str(self.proj_dir),
                        "instructions": [],
                        "tasks": {
                            "test": {"argv": ["true"], "timeout": 10, "artifacts": "outputs/{tag}"}
                        },
                    }
                },
            },
        )
        auth = OwnerAuth(self.state / "owner.sqlite3", ORIGIN, "registered project permissions")
        key = hashlib.sha256(b"monitor-seed-refresh").hexdigest()
        record = json.dumps(
            {
                "token": key,
                "client_id": "client",
                "scopes": ["mcp"],
                "expires_at": time.time() + 86400 * 30,
                "resource": ORIGIN + "/mcp",
                "subject": "test",
            }
        )
        with auth.tx() as db:
            auth.put(db, "refresh", key, "client", 86400 * 30, record)
        self.cid = next(iter(auth.connections()))

    def tearDown(self):
        self._tmp.cleanup()

    def _client(self, *, monitor: bool):
        app = build_app(
            self.state,
            47645,
            ORIGIN,
            nonce="test-nonce",
            plugins=[],
            monitor=monitor,
        )
        return TestClient(app, base_url=ORIGIN)

    def test_disabled_by_default(self):
        token = ensure_monitor_token(self.state)
        with self._client(monitor=False) as client:
            resp = client.get("/monitor/dashboard", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(resp.status_code, 404)

    def test_auth_rejection_returns_404_with_no_store(self):
        token = ensure_monitor_token(self.state)
        with self._client(monitor=True) as client:
            for headers in (
                {},
                {"Authorization": "Basic abcdef"},
                {"Authorization": "Bearer wrong-token-value-12345678901234567890"},
            ):
                r = client.get("/monitor/dashboard", headers=headers)
                self.assertEqual(r.status_code, 404)
                self.assertEqual(r.headers.get("cache-control"), "no-store")
                self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")

            ok = client.get("/monitor/dashboard", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(ok.status_code, 200)
            body = ok.json()
            self.assertTrue(body["ok"])
            data = body["data"]
            self.assertEqual(data["mode"], "remote-monitor")
            self.assertEqual(data["service"]["state"], "ready")
            self.assertEqual(data["projects"][0]["id"], "demo")
            caps = data["capabilities"]
            self.assertTrue(caps["stopCall"])
            self.assertFalse(caps["policyEdit"])
            self.assertFalse(caps["approvalDecide"])
            self.assertFalse(caps["workspaceAdd"])
            self.assertFalse(caps["workspaceRemove"])
            self.assertFalse(caps["pathReveal"])

            # Token rotation takes effect immediately without restarting the app
            new_token = ensure_monitor_token(self.state, rotate=True)
            self.assertNotEqual(new_token, token)
            self.assertEqual(
                client.get("/monitor/dashboard", headers={"Authorization": f"Bearer {token}"}).status_code,
                404,
            )
            self.assertEqual(
                client.get("/monitor/dashboard", headers={"Authorization": f"Bearer {new_token}"}).status_code,
                200,
            )

    def test_activity_redaction_and_write_routes_absent(self):
        token = ensure_monitor_token(self.state)
        with self._client(monitor=True) as client:
            store = Store(self.state / "control.sqlite3", note_instance=ORIGIN)
            with store.tx() as db:
                store.event(
                    db,
                    None,
                    self.cid,
                    "demo",
                    "run_command",
                    "succeeded",
                    "curl -H 'Authorization: Bearer secret_token_1234567890' https://user:pass123@example.com",
                    "api_key=super_secret_key_99\n-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
                )

            r = client.get("/monitor/activity", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(r.status_code, 200)
            items = r.json()["data"]["items"]
            self.assertEqual(len(items), 1)
            self.assertNotIn("secret_token_1234567890", items[0]["summary"])
            self.assertNotIn("pass123", items[0]["summary"])
            self.assertIn("[REDACTED]", items[0]["summary"])
            self.assertNotIn("super_secret_key_99", items[0]["log"])
            self.assertIn("[REDACTED_PRIVATE_KEY]", items[0]["log"])

            # Read routes reject POST; non-existent control write routes return 404
            self.assertEqual(
                client.post("/monitor/dashboard", headers={"Authorization": f"Bearer {token}"}).status_code,
                405,
            )
            for forbidden in ("/monitor/policy", "/monitor/approvals/123/decide", "/monitor/projects"):
                self.assertEqual(
                    client.post(forbidden, headers={"Authorization": f"Bearer {token}"}).status_code,
                    404,
                )

    def test_stop_call_endpoint_nonblocking_and_validates_id(self):
        token = ensure_monitor_token(self.state)
        headers = {"Authorization": f"Bearer {token}"}
        with self._client(monitor=True) as client:
            bad = client.post("/monitor/calls/not-a-hex-id/stop", headers=headers)
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(bad.json()["error"]["code"], "invalid_request")

            store = Store(self.state / "control.sqlite3", note_instance=ORIGIN)
            with store.tx() as db:
                call_id = store.start_tool_call(db, ORIGIN, "demo", "run_command", summary="sleep 30")
            store.bind_local_job(ORIGIN, call_id, None, self.cid)

            # Simulate monitor_jobs noticing requested=1 and marking the job interrupted
            def complete_stop():
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if call_id in store.requested_stops(ORIGIN):
                        store.finish_tool_call(ORIGIN, call_id, "interrupted")
                        return
                    time.sleep(0.02)

            worker = threading.Thread(target=complete_stop, daemon=True)
            worker.start()
            resp = client.post(f"/monitor/calls/{call_id}/stop", headers=headers)
            worker.join(timeout=3.0)

            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["data"], {"id": call_id, "stopped": True, "status": "interrupted"})

    def test_redact_sensitive_helper(self):
        self.assertIsNone(redact_sensitive(None))
        self.assertEqual(redact_sensitive(""), "")
        self.assertEqual(
            redact_sensitive("password=hello_world token: abcdef123456"),
            "password=[REDACTED] token: [REDACTED]",
        )


if __name__ == "__main__":
    unittest.main()
