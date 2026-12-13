import asyncio
from io import StringIO
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from gemini_bridge.call_log import (
    CALL_LOGGER_NAME,
    configure_call_logging,
    sanitize_args,
    sanitize_http_path,
    summarize_result,
)
from gemini_bridge.cli import main as cli_main
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.native_host import dispatch
from gemini_bridge.owner_auth import OwnerAuth, digest
from gemini_bridge.service import build_app


class CallLogTests(unittest.TestCase):
    def tearDown(self):
        configure_call_logging(verbose=False, log_file=None)

    def test_sanitize_args_redacts_secrets_and_truncates_large_values(self):
        long_text = "A" * 800
        rendered = sanitize_args({
            "path": "src/app.py",
            "session_id": "GB-1234-5678-90AB",
            "access_token": "secret-tok",
            "nested": {"password": "pw", "api_key": "k-1"},
            "content": long_text,
        })
        self.assertIn('"session_id": "<redacted>"', rendered)
        self.assertIn('"access_token": "<redacted>"', rendered)
        self.assertIn('"password": "<redacted>"', rendered)
        self.assertIn('"api_key": "<redacted>"', rendered)
        self.assertNotIn("GB-1234-5678-90AB", rendered)
        self.assertNotIn("secret-tok", rendered)
        self.assertIn("<truncated 800 chars>", rendered)

    def test_sanitize_http_path_masks_tickets(self):
        self.assertEqual(sanitize_http_path("/owner/abc123def456"), "/owner/<ticket>")
        self.assertEqual(sanitize_http_path("/upload/tok_xyz"), "/upload/<ticket>")
        self.assertEqual(sanitize_http_path("/download/tok_xyz"), "/download/<ticket>")
        self.assertEqual(sanitize_http_path("/.well-known/oauth-protected-resource/mcp"), "/.well-known/oauth-protected-resource/mcp")

    def test_summarize_result_pending_and_dict(self):
        self.assertEqual(
            summarize_result({"status": "pending", "id": "apr_001"}),
            ("pending", "approval=apr_001"),
        )
        status, summary = summarize_result({"exit_code": 1, "stderr": "boom"})
        self.assertEqual(status, "failed")
        self.assertIn("exit=1", summary)

    def test_rotating_file_handler_rotates_within_backup_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "logs" / "bridge.log"
            logger = configure_call_logging(verbose=False, log_file=log_path, max_bytes=300, backup_count=2)
            try:
                for i in range(40):
                    logger.info("[MCP ->] tool=read_file seq=%02d payload=%s", i, "x" * 40)
            finally:
                configure_call_logging(verbose=False, log_file=None)

            self.assertTrue(log_path.is_file())
            self.assertTrue((Path(tmp) / "logs" / "bridge.log.1").is_file())
            self.assertTrue((Path(tmp) / "logs" / "bridge.log.2").is_file())
            self.assertFalse((Path(tmp) / "logs" / "bridge.log.3").exists())

    def test_end_to_end_mcp_and_http_call_logging(self):
        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=repo_root) as proj_parent:
            root = Path(tmp)
            state = root / "state"
            proj = Path(proj_parent) / "demo"
            state.mkdir()
            proj.mkdir()
            (proj / "hello.txt").write_text("hello", encoding="utf-8")
            save_ui_lang_pref(state, "zh-CN")
            (state / "projects.json").write_text(json.dumps({
                "default": "demo",
                "projects": {"demo": {"root": str(proj), "tasks": {}, "instructions": []}},
            }), encoding="utf-8")

            origin = "https://logtest.example"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))

            log_path = root / "bridge.log"
            stdout_buf = StringIO()
            with patch("sys.stdout", stdout_buf):
                configure_call_logging(verbose=True, log_file=log_path, max_bytes=1024 * 1024, backup_count=2)
                try:
                    self.assertEqual(logging.getLogger("mcp.server.lowlevel.server").level, logging.WARNING)
                    self.assertEqual(logging.getLogger("mcp.server.streamable_http").level, logging.WARNING)

                    app = build_app(state, 48788, origin, nonce="nonce-log", plugins=[])
                    with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                        reply = dispatch({
                            "v": 1,
                            "op": "policy.save",
                            "projectId": "demo",
                            "revision": 0,
                            "policy": {
                                "connectionId": cid,
                                "read": "allow",
                                "write": "ask",
                                "delete": "deny",
                                "command": "ask",
                                "push": "deny",
                                "power": "deny",
                                "tasks": {},
                                "plugins": {},
                            },
                        }, state)
                    self.assertTrue(reply["ok"], reply)

                    async def exercise():
                        async with app.router.lifespan_context(app), httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url=origin,
                            headers={
                                "Accept": "application/json, text/event-stream",
                                "Authorization": f"Bearer {tok.access_token}",
                            },
                        ) as client:
                            health = await client.get("/healthz")
                            self.assertEqual(health.status_code, 200)

                            meta = await client.get("/.well-known/oauth-protected-resource/mcp")
                            self.assertEqual(meta.status_code, 200)

                            r_list = await client.post("/mcp", json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "list_directory", "arguments": {"path": "."}},
                            })
                            self.assertEqual(r_list.status_code, 200)

                            r_write = await client.post("/mcp", json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {
                                    "name": "write_file",
                                    "arguments": {"path": "out.txt", "content": "Z" * 700},
                                },
                            })
                            self.assertEqual(r_write.status_code, 200)

                            r_unauth = await client.post(
                                "/mcp",
                                headers={"Accept": "application/json, text/event-stream", "Authorization": ""},
                                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                            )
                            self.assertGreaterEqual(r_unauth.status_code, 400)

                    asyncio.run(exercise())
                finally:
                    configure_call_logging(verbose=False, log_file=None)

            console_text = stdout_buf.getvalue()
            file_text = log_path.read_text(encoding="utf-8")
            for text in (console_text, file_text):
                self.assertNotIn("/healthz", text)
                self.assertIn("[HTTP] GET /.well-known/oauth-protected-resource/mcp status=200", text)
                self.assertIn("[HTTP] POST /mcp status=401", text)
                self.assertIn("[MCP ->] tool=list_directory", text)
                self.assertIn("[MCP <-] tool=list_directory", text)
                self.assertIn("[MCP ->] tool=write_file", text)
                self.assertIn("<truncated 700 chars>", text)
                self.assertIn("[MCP <-] tool=write_file", text)
                self.assertIn("status=pending", text)

    def test_cli_accepts_verbose_and_log_flags(self):
        out = StringIO()
        with patch("sys.stdout", out), self.assertRaises(SystemExit) as ctx:
            cli_main(["serve", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = out.getvalue()
        self.assertIn("--verbose", help_text)
        self.assertIn("--log-file", help_text)
        self.assertIn("--log-max-mb", help_text)
        self.assertIn("--log-backups", help_text)


if __name__ == "__main__":
    unittest.main()
