import asyncio
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from gemini_bridge.cli import main as cli_main
from gemini_bridge.control_store import Store
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.owner_auth import OwnerAuth, digest
from gemini_bridge.permission_engine import Permissions, resolve_approval_wait_seconds
from gemini_bridge.service import build_app


class ApprovalWaitTests(unittest.IsolatedAsyncioTestCase):
    def test_resolve_approval_wait_seconds(self):
        prev = os.environ.pop("GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS", None)
        try:
            self.assertEqual(resolve_approval_wait_seconds(), 0.0)
            self.assertEqual(resolve_approval_wait_seconds(12.5), 12.5)
            self.assertEqual(resolve_approval_wait_seconds(120.0), 45.0)
            self.assertEqual(resolve_approval_wait_seconds(-5.0), 0.0)

            os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = "18"
            self.assertEqual(resolve_approval_wait_seconds(), 18.0)
            os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = "999"
            self.assertEqual(resolve_approval_wait_seconds(), 45.0)
            os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = "bad"
            self.assertEqual(resolve_approval_wait_seconds(), 0.0)
        finally:
            if prev is None:
                os.environ.pop("GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS", None)
            else:
                os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = prev

    def test_cli_accepts_approval_wait_flag(self):
        output = StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as ctx:
            cli_main(["serve", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--approval-wait", output.getvalue())

    async def test_wait_stops_when_connection_is_revoked(self):
        with TemporaryDirectory() as tmp_name:
            directory = Path(tmp_name)
            save_ui_lang_pref(directory, "en")
            perms = object.__new__(Permissions)
            perms.store = Store(directory / "control.sqlite3")
            perms.auth = SimpleNamespace(connections=Mock(side_effect=[{"link": "Gemini"}, {}]))
            with perms.store.tx() as db:
                aid = perms.store.enqueue(db, "test", "link", "demo", "read_file", [], "Read", None, {}, {}, 0)
            with self.assertRaisesRegex(PermissionError, "revoked"):
                await asyncio.wait_for(perms._wait_for_approval("link", aid, 45), timeout=2)

    async def test_short_wait_returns_result_or_falls_back_to_pending(self):
        captured = []
        orig_init = Permissions.__init__

        def spy_init(inner_self, *args, **kwargs):
            orig_init(inner_self, *args, **kwargs)
            captured.append(inner_self)

        Permissions.__init__ = spy_init
        try:
            with TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                state = tmp / "state"
                proj = tmp / "proj"
                state.mkdir()
                proj.mkdir()
                save_ui_lang_pref(state, "en")
                hello = (proj / "hello.txt").resolve()
                hello.write_text("hello world\n", encoding="utf-8")
                (state / "projects.json").write_text(
                    json.dumps({"default": "demo", "projects": {"demo": {"root": str(proj.resolve())}}}),
                    encoding="utf-8",
                )

                origin = "http://127.0.0.1:47645"
                owner_auth = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
                with owner_auth.tx() as db:
                    tok = owner_auth.issue(db, "test-client")
                expected_cid = owner_auth.connection_id(digest(tok.refresh_token))
                build_app(
                    state, 47645, origin,
                    nonce="fixture-nonce", approval_wait=2.5,
                )
                perms = captured[0]
                perms.projects.guard = lambda v: Path(v).resolve()
                cid = expected_cid
                with perms.store.tx() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO policies VALUES (?,?,?,?)",
                        (cid, "demo", 1, json.dumps({"read": "ask", "write": "ask", "command": "ask"})),
                    )

                worker = asyncio.create_task(perms.worker())
                try:
                    # 1. Approved within wait window -> returns direct result without pending
                    async def decide_soon(decision):
                        for _ in range(30):
                            await asyncio.sleep(0.05)
                            with perms.store.tx() as db:
                                row = db.execute("SELECT id FROM approvals WHERE status='pending'").fetchone()
                            if row:
                                perms.store.decide(row["id"], decision, instance=perms.instance)
                                return
                        self.fail("No pending approval was queued")

                    task = asyncio.create_task(decide_soon("allow_once"))
                    res = await perms.call(cid, "read_file", {"path": str(hello)})
                    await task
                    self.assertFalse(res.isError)
                    payload = json.loads(res.content[0].text)
                    self.assertNotEqual(payload.get("status"), "pending")
                    self.assertIn("hello world", payload.get("content", ""))

                    # 2. Denied within wait window -> raises PermissionError immediately
                    task = asyncio.create_task(decide_soon("deny"))
                    with self.assertRaisesRegex(PermissionError, "denied"):
                        await perms.call(cid, "read_file", {"path": str(hello)})
                    await task

                    # A granted request whose tool raises is not a permission denial.
                    task = asyncio.create_task(decide_soon("allow_once"))
                    with patch.object(perms, "execute", AsyncMock(side_effect=OSError("fixture failure"))):
                        with self.assertRaisesRegex(RuntimeError, "failed during execution"):
                            await perms.call(cid, "read_file", {"path": str(hello)})
                        await task

                    # 3. Timeout falls back to pending, and approval_status waits for decision
                    perms.approval_wait = 0.4
                    pending_res = await perms.call(cid, "read_file", {"path": str(hello)})
                    self.assertEqual(pending_res.structuredContent["status"], "pending")
                    aid = pending_res.structuredContent["id"]

                    perms.approval_wait = 2.5

                    async def approve_by_id():
                        await asyncio.sleep(0.3)
                        perms.store.decide(aid, "allow_once", instance=perms.instance)

                    task = asyncio.create_task(approve_by_id())
                    status_res = await perms.call(cid, "approval_status", {"id": aid})
                    await task
                    self.assertEqual(status_res.structuredContent["status"], "succeeded")
                    self.assertTrue(any("hello world" in getattr(b, "text", "") for b in status_res.content))

                    # 4. wait=0 preserves immediate pending
                    perms.approval_wait = 0.0
                    imm = await perms.call(cid, "read_file", {"path": str(hello)})
                    self.assertEqual(imm.structuredContent["status"], "pending")
                    perms.store.decide(imm.structuredContent["id"], "deny", instance=perms.instance)
                finally:
                    worker.cancel()
                    try:
                        await worker
                    except asyncio.CancelledError:
                        pass
        finally:
            Permissions.__init__ = orig_init
