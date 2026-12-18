import asyncio
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx

from gemini_bridge.control_store import Problem, Store
from gemini_bridge.files import add_file_tools
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.native_host import dispatch
from gemini_bridge.owner_auth import OwnerAuth, digest
from gemini_bridge.permission_engine import Permissions, ProtectedMCP
from gemini_bridge.permission_scope import Scope
from gemini_bridge.plugins import PluginContext
from gemini_bridge.project_registry import Projects
from gemini_bridge.service import build_app


class ChatTicketTests(unittest.TestCase):
    def setUp(self):
        if os.name == "nt":
            env_dir = tempfile.TemporaryDirectory()
            self.addCleanup(env_dir.cleanup)
            env_root = Path(env_dir.name)
            for sub in ("home", "local", "roaming"):
                (env_root / sub).mkdir(exist_ok=True)
            self.enterContext(patch.object(Path, "home", return_value=env_root / "home"))
            self.enterContext(patch.dict(os.environ, {
                "LOCALAPPDATA": str(env_root / "local"),
                "APPDATA": str(env_root / "roaming"),
            }))

    def test_dashboard_includes_requested_chat_outside_recent_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            store = Store(directory / "control.sqlite3")
            store.sync_links("local", {"link": "Gemini"})
            old_path = "/app/older-chat"
            token = store.chat_ticket("local", "link", old_path)["sessionToken"]
            store.set_chat_project("local", "link", old_path, "beta")
            for i in range(50):
                store.chat_ticket("local", "link", f"/app/recent-{i}")

            with patch("gemini_bridge.native_host.health", return_value=("local", {})):
                request = {"v": 1, "op": "dashboard.get"}
                recent = dispatch(request, directory)["data"]["chatSessions"]
                scoped = dispatch({**request, "chatPath": old_path}, directory)["data"]["chatSessions"]
                newest = dispatch({**request, "chatPath": "/app/recent-49"}, directory)["data"]["chatSessions"]
            self.assertEqual(len(recent), 50)
            self.assertEqual(newest, recent)
            self.assertEqual(scoped[:-1], recent)
            self.assertEqual(scoped[-1], {
                "cid": "link", "path": old_path, "mode": "inherit", "project": "beta", "revision": 2,
            })
            self.assertNotIn(token, json.dumps(scoped))

    def test_binding_is_per_connection_and_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "store.db")
            store.sync_links("local", {"link": "Gemini", "other": "CLI"})
            draft = "draft:" + str(uuid.uuid4())
            def issue(path, candidate=None):
                return store.chat_ticket("local", "link", path, candidate)["sessionToken"]

            token = issue(draft)
            self.assertRegex(token, r"^GB-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
            self.assertEqual(issue(draft), token)
            self.assertEqual(issue("/app/A", token), token)
            self.assertEqual(issue("/app/A"), token)
            self.assertNotEqual(issue("/app/B"), token)
            with self.assertRaises(Problem):
                issue("/app/B", token)
            with self.assertRaises(Problem):
                issue("/app/C", token)
            with self.assertRaises(PermissionError):
                store.check_chat_ticket("other", token)
            store.check_chat_ticket("other", None)

    def test_sibling_gemini_oauth_links_share_ticket_on_same_origin(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "store.db")
            store.sync_links("origin-a", {
                "link-a1": "Gemini · 11111111",
                "link-a2": "Gemini · 22222222",
                "cli-1": "CLI",
            })
            token = store.chat_ticket("origin-a", "link-a1", "/app/chat-1")["sessionToken"]
            exact = store.check_chat_ticket("link-a1", token)
            self.assertEqual(exact["path"], "/app/chat-1")
            sibling = store.check_chat_ticket("link-a2", token)
            self.assertEqual(sibling["cid"], "link-a1")
            self.assertEqual(sibling["path"], "/app/chat-1")
            self.assertEqual(sibling["token"], token)
            with self.assertRaises(PermissionError):
                store.check_chat_ticket("link-a2", "GB-0000-0000-0000")
            with self.assertRaises(PermissionError):
                store.check_chat_ticket("cli-1", token)
            store.sync_links("origin-b", {"link-b1": "Gemini · 33333333"})
            with self.assertRaises(PermissionError):
                store.check_chat_ticket("link-b1", token)

    def test_chat_ticket_rebinds_old_gemini_chat_after_tunnel_restart_and_preserves_isolation(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "store.db")
            store.sync_links("https://old.trycloudflare.com", {
                "link-old": "Gemini · 11111111",
                "cli-old": "CLI",
            })
            token = store.chat_ticket("https://old.trycloudflare.com", "link-old", "/app/chat-1")["sessionToken"]
            store.set_chat_mode("https://old.trycloudflare.com", "link-old", "/app/chat-1", "readonly")
            cli_token = store.chat_ticket("https://old.trycloudflare.com", "cli-old", "/app/cli-chat")["sessionToken"]

            # Simulate Quick Tunnel restart (new origin + new Gemini link ID).
            store.sync_links("https://new.trycloudflare.com", {
                "link-new": "Gemini · 22222222",
                "cli-new": "CLI",
            })
            # Passive remote MCP call on new origin is still rejected before explicit local rebind.
            with self.assertRaises(PermissionError):
                store.check_chat_ticket("link-new", token)

            # Another chat path CANNOT hijack /app/chat-1's ticket across tunnel restart.
            with self.assertRaises(Problem):
                store.chat_ticket("https://new.trycloudflare.com", "link-new", "/app/chat-other", token)

            # Non-Gemini connections CANNOT rebind a Gemini ticket, nor can Gemini rebind a CLI ticket.
            with self.assertRaises(Problem):
                store.chat_ticket("https://new.trycloudflare.com", "cli-new", "/app/chat-1", token)
            with self.assertRaises(Problem):
                store.chat_ticket("https://new.trycloudflare.com", "link-new", "/app/cli-chat", cli_token)

            # Explicit local fill on the SAME chat path rebinds the ticket and preserves its readonly mode.
            rebound = store.chat_ticket("https://new.trycloudflare.com", "link-new", "/app/chat-1", token)
            self.assertEqual(rebound["sessionToken"], token)
            self.assertEqual(rebound["mode"], "readonly")
            self.assertEqual(rebound["revision"], 2)

            # Subsequent tool calls and mode updates work directly under the new connection.
            checked = store.check_chat_ticket("link-new", token)
            self.assertEqual(checked["cid"], "link-new")
            self.assertEqual(checked["path"], "/app/chat-1")
            self.assertEqual(checked["mode"], "readonly")
            updated = store.set_chat_mode("https://new.trycloudflare.com", "link-new", "/app/chat-1", "ask")
            self.assertEqual(updated["mode"], "ask")

            # After a second restart, calling chat_ticket without draft_token also rebinds the stale chat row.
            store.sync_links("https://third.trycloudflare.com", {"link-third": "Gemini · 33333333"})
            rebound_no_draft = store.chat_ticket("https://third.trycloudflare.com", "link-third", "/app/chat-1")
            self.assertEqual(rebound_no_draft["sessionToken"], token)
            self.assertEqual(rebound_no_draft["mode"], "ask")

            # Unknown legacy token from a wiped DB mints a fresh server-generated ticket instead of deadlocking.
            recovered = store.chat_ticket(
                "https://third.trycloudflare.com", "link-third", "/app/wiped-chat", "GB-DEAD-BEEF-9999"
            )
            self.assertRegex(recovered["sessionToken"], r"^GB-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
            self.assertNotEqual(recovered["sessionToken"], "GB-DEAD-BEEF-9999")
            self.assertEqual(store.check_chat_ticket("link-third", recovered["sessionToken"])["path"], "/app/wiped-chat")

    def test_missing_ticket_precedes_effects_and_note_delivery(self):
        with tempfile.TemporaryDirectory() as folder:
            state, project = Path(folder) / "state", Path(folder) / "demo"
            state.mkdir()
            save_ui_lang_pref(state, "zh-CN")
            project.mkdir()
            (state / "projects.json").write_text(json.dumps({"default": "demo", "projects": {
                "demo": {"root": str(project), "tasks": {}, "instructions": []}}}))
            origin = "https://tickets.example"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))
            app = build_app(state, 48765, origin, nonce="fixture", plugins=[])

            def native(op, **fields):
                with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                    reply = dispatch({"v": 1, "op": op, **fields}, state)
                self.assertTrue(reply["ok"], reply)
                return reply["data"]

            async def exercise():
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=origin,
                    headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
                ) as client:
                    async def request(method, **params):
                        reply = await client.post("/mcp", json={
                            "jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                        return reply.json()["result"]

                    tools = (await request("tools/list"))["tools"]
                    self.assertTrue(all("session_id" in tool["inputSchema"]["properties"] for tool in tools))
                    native("policy.save", projectId="demo", revision=0, policy=dict(
                        connectionId=cid, read="allow", write="allow", delete="deny", command="ask",
                        push="deny", power="deny", tasks={}, plugins={}))
                    token = native("session.ticket", cid=cid, path="/app/A")["sessionToken"]
                    native("notes.enqueue", text="补充", cid=cid, sessionPath="/app/A")
                    args = {"path": "out.txt", "content": "ok"}
                    for extra in ({}, {"session_id": "invalid"}, {"session_token": "invalid"}):
                        result = await request("tools/call", name="write_file", arguments={**args, **extra})
                        self.assertTrue(result["isError"])
                        self.assertIn("填入凭证", result["content"][0]["text"])
                        self.assertFalse((project / "out.txt").exists())
                        self.assertEqual(native("dashboard.get")["ownerNotes"][0]["status"], "queued")
                    # 新参数 session_id 可正常通过
                    result = await request("tools/call", name="write_file", arguments={**args, "session_id": token})
                    self.assertFalse(result["isError"], result)
                    self.assertEqual((project / "out.txt").read_text(), "ok")
                    # 兼容旧参数 session_token 仍可通过
                    result_legacy = await request("tools/call", name="write_file", arguments={"path": "out2.txt", "content": "legacy", "session_token": token})
                    self.assertFalse(result_legacy["isError"], result_legacy)
                    self.assertEqual((project / "out2.txt").read_text(), "legacy")
            asyncio.run(exercise())

    def test_session_modes_isolate_concurrent_chats_and_respect_project_deny(self):
        with tempfile.TemporaryDirectory() as folder:
            state, project = Path(folder) / "state", Path(folder) / "demo"
            state.mkdir()
            save_ui_lang_pref(state, "zh-CN")
            project.mkdir()
            (project / "readme.txt").write_text("hello")
            (state / "projects.json").write_text(json.dumps({"default": "demo", "projects": {
                "demo": {"root": str(project), "tasks": {}, "instructions": []}}}))
            origin = "https://modes.example"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))
            app = build_app(state, 48766, origin, nonce="fixture", plugins=[])

            def native(op, **fields):
                with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                    reply = dispatch({"v": 1, "op": op, **fields}, state)
                self.assertTrue(reply["ok"], reply)
                return reply["data"]

            async def exercise():
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=origin,
                    headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
                ) as client:
                    async def call_tool(name, **arguments):
                        reply = await client.post("/mcp", json={
                            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": name, "arguments": arguments}})
                        return reply.json()["result"]

                    native("policy.save", projectId="demo", revision=0, policy=dict(
                        connectionId=cid, read="allow", write="allow", delete="deny", command="ask",
                        push="deny", power="deny", tasks={}, plugins={}))
                    token_a = native("session.ticket", cid=cid, path="/app/A")["sessionToken"]
                    token_b = native("session.ticket", cid=cid, path="/app/B")["sessionToken"]

                    # A 设为仅只读，B 保持继承默认（可写）
                    updated_a = native("session.mode", cid=cid, path="/app/A", mode="readonly")
                    self.assertEqual(updated_a["mode"], "readonly")
                    self.assertEqual(updated_a["revision"], 2)

                    dash = native("dashboard.get")
                    self.assertTrue(dash["capabilities"].get("sessionModes"))
                    sessions_by_path = {s["path"]: s for s in dash["chatSessions"]}
                    self.assertEqual(sessions_by_path["/app/A"]["mode"], "readonly")
                    self.assertEqual(sessions_by_path["/app/B"]["mode"], "inherit")
                    self.assertNotIn("token", sessions_by_path["/app/A"])
                    self.assertNotIn("sessionToken", sessions_by_path["/app/A"])

                    # 并发验证：A 读成功、A 写被拒；B 读成功、B 写成功
                    read_a, write_a, read_b, write_b = await asyncio.gather(
                        call_tool("read_file", path="readme.txt", session_token=token_a),
                        call_tool("write_file", path="a.txt", content="from-a", session_token=token_a),
                        call_tool("read_file", path="readme.txt", session_token=token_b),
                        call_tool("write_file", path="b.txt", content="from-b", session_token=token_b),
                    )
                    self.assertFalse(read_a["isError"], read_a)
                    result_a = json.loads(read_a["content"][0]["text"])
                    (card_a,) = result_a["file_cards"]
                    self.assertIn(card_a["fileRef"], result_a["file_card_reply"]["block"])
                    target_a = await asyncio.to_thread(
                        native, "fileCards.resolve", fileRef=card_a["fileRef"], chatPath="/app/A")
                    self.assertEqual(target_a, {"path": str(project / "readme.txt"), "kind": "file"})
                    self.assertTrue(write_a["isError"])
                    self.assertIn("仅只读", write_a["content"][0]["text"])
                    self.assertFalse((project / "a.txt").exists())
                    self.assertFalse(read_b["isError"], read_b)
                    self.assertFalse(write_b["isError"], write_b)
                    self.assertEqual((project / "b.txt").read_text(), "from-b")

                    # A 设为 disabled：A 连读也被拒，B 仍可读
                    native("session.mode", cid=cid, path="/app/A", mode="disabled")
                    dis_a = await call_tool("read_file", path="readme.txt", session_token=token_a)
                    ok_b = await call_tool("read_file", path="readme.txt", session_token=token_b)
                    self.assertTrue(dis_a["isError"])
                    self.assertIn("暂停", dis_a["content"][0]["text"])
                    self.assertFalse(ok_b["isError"], ok_b)

                    # A 设为 ask：写操作降级为 pending 审批，A 切回 readonly 时仅 A 的待审批变 stale，不影响 B
                    native("session.mode", cid=cid, path="/app/A", mode="ask")
                    native("session.mode", cid=cid, path="/app/B", mode="ask")
                    pend_a = await call_tool("write_file", path="a_ask.txt", content="1", session_token=token_a)
                    pend_b = await call_tool("write_file", path="b_ask.txt", content="2", session_token=token_b)
                    aid_a = pend_a["structuredContent"]["id"]
                    aid_b = pend_b["structuredContent"]["id"]
                    self.assertEqual(pend_a["structuredContent"]["status"], "pending")
                    self.assertEqual(pend_b["structuredContent"]["status"], "pending")
                    cards = {card["id"]: card for card in native("approvals.list")["items"]}
                    self.assertEqual(cards[aid_b]["allowOptions"], [])
                    with self.assertRaisesRegex(Problem, "只支持单次"):
                        Store(state / "control.sqlite3").decide(aid_b, "allow_all", instance=origin)

                    native("session.mode", cid=cid, path="/app/A", mode="readonly")
                    st_a = await call_tool("approval_status", id=aid_a, session_token=token_a)
                    st_b = await call_tool("approval_status", id=aid_b, session_token=token_b)
                    self.assertEqual(st_a["structuredContent"]["status"], "stale")
                    self.assertEqual(st_b["structuredContent"]["status"], "pending")
                    self.assertFalse((project / "a_ask.txt").exists())
                    self.assertFalse((project / "b_ask.txt").exists())
                    native("approvals.decide", id=aid_b, decision="allow_once")
                    async with asyncio.timeout(5):
                        while not (project / "b_ask.txt").exists():
                            await asyncio.sleep(0.05)
                    self.assertEqual((project / "b_ask.txt").read_text(), "2")

                    # 项目明确禁止优先：项目 write="deny" 时，即使 B 是 inherit 也拒绝写入
                    native("session.mode", cid=cid, path="/app/B", mode="inherit")
                    native("policy.save", projectId="demo", revision=1, policy=dict(
                        connectionId=cid, read="allow", write="deny", delete="deny", command="ask",
                        push="deny", power="deny", tasks={}, plugins={}))
                    denied_b = await call_tool("write_file", path="b_denied.txt", content="no", session_token=token_b)
                    self.assertTrue(denied_b["isError"])
                    self.assertFalse((project / "b_denied.txt").exists())
            asyncio.run(exercise())

    def test_sibling_gemini_oauth_tool_calls_approvals_and_notes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, project = root / "state", root / "demo"
            state.mkdir()
            project.mkdir()
            (project / "readme.txt").write_text("hello sibling", encoding="utf-8")
            save_ui_lang_pref(state, "zh-CN")
            config = state / "projects.json"
            config.write_text(json.dumps({"default": "demo", "projects": {
                "demo": {"root": str(project), "tasks": {}, "instructions": []}}}))
            origin = "https://sibling.example"
            active_links = {
                "link-a1": "Gemini · 11111111",
                "link-a2": "Gemini · 22222222",
                "cli-1": "CLI",
            }

            class SiblingOwnerAuth(OwnerAuth):
                def connections(self):
                    return dict(active_links)

            auth = SiblingOwnerAuth(state / "owner.sqlite3", origin, "fixture")
            projects = Projects(config, root, state)
            mcp = ProtectedMCP("Gemini Bridge", stateless_http=True, json_response=True)
            add_file_tools(mcp, root, state, origin, auth.create_upload_ticket, auth.create_download_ticket,
                           projects=projects)
            plugins = PluginContext(mcp, projects, state, auth)
            permissions = Permissions(mcp, projects, auth, state / "control.sqlite3", plugins, approval_wait=0)
            permissions.sync_links()
            store = permissions.store

            store.save(
                "demo",
                dict(connectionId="link-a2", read="allow", write="ask", delete="deny",
                     push="deny", power="deny", tasks={}, plugins={}),
                0,
                projects.config["projects"],
                set(),
            )
            token = store.chat_ticket(origin, "link-a1", "/app/chat-1")["sessionToken"]

            async def exercise():
                # 1. 同源兄弟连接调用只读工具（此前会在 _snapshot_call 误报会话凭证已失效）
                scope_res = await permissions.call("link-a2", "file_access_scope", {"session_id": token})
                self.assertFalse(scope_res.isError, scope_res)
                self.assertEqual(json.loads(scope_res.content[0].text)["registered_projects"], ["demo"])

                read_res = await permissions.call("link-a2", "read_file", {"path": "readme.txt", "session_id": token})
                self.assertFalse(read_res.isError, read_res)
                self.assertIn("hello sibling", read_res.content[0].text)

                # 2. 兄弟连接触发审批 -> 放行执行（涵盖 run_approved 与 validate_publish）
                ask_res = await permissions.call(
                    "link-a2", "write_file", {"path": "ok.txt", "content": "via-sibling", "session_id": token}
                )
                self.assertEqual(ask_res.structuredContent["status"], "pending")
                aid = ask_res.structuredContent["id"]
                store.decide(aid, "allow_once", instance=origin)
                with store.tx() as db:
                    approved_row = db.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
                await permissions.run_approved(approved_row)
                self.assertEqual((project / "ok.txt").read_text(encoding="utf-8"), "via-sibling")
                status_res = await permissions.call("link-a2", "approval_status", {"id": aid, "session_id": token})
                status_data = status_res if isinstance(status_res, dict) else status_res.structuredContent
                self.assertEqual(status_data["status"], "succeeded")

                # 3. 属主连接修改聊天模式 -> 兄弟连接待审批立刻 stale，且后续写入被拦截
                ask_res2 = await permissions.call(
                    "link-a2", "write_file", {"path": "stale.txt", "content": "nope", "session_id": token}
                )
                aid2 = ask_res2.structuredContent["id"]
                store.set_chat_mode(origin, "link-a1", "/app/chat-1", "readonly")
                status_res2 = await permissions.call("link-a2", "approval_status", {"id": aid2, "session_id": token})
                status_data2 = status_res2 if isinstance(status_res2, dict) else status_res2.structuredContent
                self.assertEqual(status_data2["status"], "stale")
                with self.assertRaisesRegex(PermissionError, "仅只读"):
                    await permissions.call(
                        "link-a2", "write_file", {"path": "blocked.txt", "content": "no", "session_id": token}
                    )
                self.assertFalse((project / "blocked.txt").exists())

                # 4. 会话留言与子代理回复路由到兄弟连接
                store.enqueue_note("owner-ping", cid="link-a1", session_path="/app/chat-1")
                reply_id = store.issue_reply("link-a2", token, "codex")
                store.receive_reply(reply_id, "agent-pong", sender="codex")
                noted_res = await permissions.call("link-a2", "read_file", {"path": "readme.txt", "session_id": token})
                noted_data = noted_res.structuredContent or json.loads(noted_res.content[0].text)
                texts = [m["text"] for m in noted_data.get("_owner_messages", [])]
                self.assertEqual(texts, ["owner-ping", "agent-pong"])

                # 5. 非 Gemini 连接仍不可复用，且属主连接移除后兄弟连接立即失效
                with self.assertRaises(PermissionError):
                    await permissions.call("cli-1", "file_access_scope", {"session_id": token})
                active_links.pop("link-a1")
                with self.assertRaises(PermissionError):
                    await permissions.call("link-a2", "file_access_scope", {"session_id": token})

            asyncio.run(exercise())

    def test_session_project_isolates_concurrent_chats_and_approvals(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / "state"
            alpha = root / "alpha"
            beta = root / "beta"
            state.mkdir()
            alpha.mkdir()
            beta.mkdir()
            (alpha / "readme.txt").write_text("alpha-content\n", encoding="utf-8")
            (alpha / "only_alpha.txt").write_text("a", encoding="utf-8")
            (beta / "readme.txt").write_text("beta-content\n", encoding="utf-8")
            (beta / "only_beta.txt").write_text("b", encoding="utf-8")
            save_ui_lang_pref(state, "zh-CN")
            (state / "projects.json").write_text(json.dumps({
                "default": "alpha",
                "projects": {
                    "alpha": {"root": str(alpha), "tasks": {}, "instructions": []},
                    "beta": {"root": str(beta), "tasks": {}, "instructions": []},
                },
            }))
            origin = "https://session-projects.example"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))
            app = build_app(state, 48767, origin, nonce="fixture", plugins=[])

            def native_raw(op, **fields):
                with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                    return dispatch({"v": 1, "op": op, **fields}, state)

            def native(op, **fields):
                reply = native_raw(op, **fields)
                self.assertTrue(reply["ok"], reply)
                return reply["data"]

            async def exercise():
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=origin,
                    headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
                ) as client:
                    async def call_tool(name, **arguments):
                        reply = await client.post("/mcp", json={
                            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": name, "arguments": arguments}})
                        return reply.json()["result"]

                    for proj in ("alpha", "beta"):
                        native("policy.save", projectId=proj, revision=0, policy=dict(
                            connectionId=cid, read="allow", write="ask", delete="deny", command="ask",
                            push="deny", power="deny", tasks={}, plugins={}))

                    token_a = native("session.ticket", cid=cid, path="/app/tab-a")["sessionToken"]
                    token_b = native("session.ticket", cid=cid, path="/app/tab-b")["sessionToken"]

                    # Error validation: unknown project or unregistered chat path
                    bad_proj = native_raw("session.project", cid=cid, path="/app/tab-b", project="missing")
                    self.assertFalse(bad_proj["ok"])
                    self.assertEqual(bad_proj["error"]["code"], "not_found")
                    bad_chat = native_raw("session.project", cid=cid, path="/app/no-ticket", project="beta")
                    self.assertFalse(bad_chat["ok"])
                    self.assertEqual(bad_chat["error"]["code"], "not_found")

                    # Bind tab-b to beta; tab-a remains unbound (inherits global default alpha)
                    bound_b = native("session.project", cid=cid, path="/app/tab-b", project="beta")
                    self.assertEqual(bound_b["project"], "beta")
                    self.assertEqual(bound_b["revision"], 2)

                    dash = native("dashboard.get")
                    self.assertTrue(dash["capabilities"].get("sessionProjects"))
                    sessions_by_path = {s["path"]: s for s in dash["chatSessions"]}
                    self.assertIsNone(sessions_by_path["/app/tab-a"]["project"])
                    self.assertEqual(sessions_by_path["/app/tab-b"]["project"], "beta")

                    # Concurrent calls across both tabs resolve independently
                    scope_a, scope_b, scope_b_explicit, lines_a, lines_b, file_a, file_b, dir_b = await asyncio.gather(
                        call_tool("file_access_scope", session_id=token_a),
                        call_tool("file_access_scope", session_id=token_b),
                        call_tool("file_access_scope", project="alpha", session_id=token_b),
                        call_tool("read_lines", path="readme.txt", session_id=token_a),
                        call_tool("read_lines", path="readme.txt", session_id=token_b),
                        call_tool("read_file", path="readme.txt", session_id=token_a),
                        call_tool("read_file", path="readme.txt", session_id=token_b),
                        call_tool("list_directory", path=".", session_id=token_b),
                    )
                    for res in (scope_a, scope_b, scope_b_explicit, lines_a, lines_b, file_a, file_b, dir_b):
                        self.assertFalse(res["isError"], res)

                    sa = json.loads(scope_a["content"][0]["text"])
                    sb = json.loads(scope_b["content"][0]["text"])
                    sbe = json.loads(scope_b_explicit["content"][0]["text"])
                    self.assertEqual(sa["project"], "alpha")
                    self.assertEqual(Path(sa["file_tools_relative_to"]), alpha.resolve())
                    self.assertEqual(sb["project"], "beta")
                    self.assertEqual(Path(sb["file_tools_relative_to"]), beta.resolve())
                    self.assertEqual(sbe["project"], "alpha")

                    self.assertIn("alpha-content", lines_a["content"][0]["text"])
                    self.assertIn("beta-content", lines_b["content"][0]["text"])
                    self.assertIn("alpha-content", file_a["content"][0]["text"])
                    self.assertIn("beta-content", file_b["content"][0]["text"])
                    self.assertIn("only_beta.txt", dir_b["content"][0]["text"])
                    self.assertNotIn("only_alpha.txt", dir_b["content"][0]["text"])

                    # Relative-path write approval on tab-b targets beta and executes into beta
                    pend_b = await call_tool("write_file", path="from_b.txt", content="ok-b", session_id=token_b)
                    aid_b = pend_b["structuredContent"]["id"]
                    self.assertEqual(pend_b["structuredContent"]["status"], "pending")
                    cards = {c["id"]: c for c in native("approvals.list")["items"]}
                    self.assertEqual(cards[aid_b]["projectId"], "beta")
                    native("approvals.decide", id=aid_b, decision="allow_once")
                    async with asyncio.timeout(5):
                        while not (beta / "from_b.txt").exists():
                            await asyncio.sleep(0.05)
                    self.assertEqual((beta / "from_b.txt").read_text(encoding="utf-8"), "ok-b")
                    self.assertFalse((alpha / "from_b.txt").exists())

                    # Switching tab-b's workspace marks only tab-b's pending approval stale (not tab-a's)
                    pend_a = await call_tool("write_file", path="from_a.txt", content="ok-a", session_id=token_a)
                    pend_b2 = await call_tool("write_file", path="stale_b.txt", content="nope", session_id=token_b)
                    aid_a = pend_a["structuredContent"]["id"]
                    aid_b2 = pend_b2["structuredContent"]["id"]
                    native("session.project", cid=cid, path="/app/tab-b", project="alpha")
                    st_a = await call_tool("approval_status", id=aid_a, session_id=token_a)
                    st_b2 = await call_tool("approval_status", id=aid_b2, session_id=token_b)
                    self.assertEqual(st_a["structuredContent"]["status"], "pending")
                    self.assertEqual(st_b2["structuredContent"]["status"], "stale")
                    native("approvals.decide", id=aid_a, decision="cancel")

                    # Clear binding back to inherit global default (None), then re-bind to beta & remove beta
                    cleared = native("session.project", cid=cid, path="/app/tab-b", project=None)
                    self.assertIsNone(cleared["project"])
                    native("session.project", cid=cid, path="/app/tab-b", project="beta")
                    await asyncio.to_thread(native, "projects.remove", projectId="beta")
                    dash_after_rm = native("dashboard.get")
                    sess_after_rm = {s["path"]: s for s in dash_after_rm["chatSessions"]}
                    self.assertIsNone(sess_after_rm["/app/tab-b"]["project"])
                    fallback_b = await call_tool("file_access_scope", session_id=token_b)
                    self.assertFalse(fallback_b["isError"], fallback_b)
                    self.assertEqual(json.loads(fallback_b["content"][0]["text"])["project"], "alpha")

                    # Rebinding across tunnel restart preserves bound project
                    store = Store(state / "control.sqlite3")
                    store.sync_links("https://old-proj.example", {"link-old": "Gemini · 11111111"})
                    t_rebind = store.chat_ticket("https://old-proj.example", "link-old", "/app/keep")["sessionToken"]
                    store.set_chat_project("https://old-proj.example", "link-old", "/app/keep", "alpha")
                    store.sync_links("https://new-proj.example", {"link-new": "Gemini · 22222222"})
                    rebound = store.chat_ticket("https://new-proj.example", "link-new", "/app/keep", t_rebind)
                    self.assertEqual(rebound["sessionToken"], t_rebind)
                    self.assertEqual(rebound["project"], "alpha")

            asyncio.run(exercise())

    def test_owner_auth_revoke_token_isolates_sibling_links_and_enables_wal(self):
        from mcp.shared.auth import OAuthClientInformationFull

        with tempfile.TemporaryDirectory() as folder:
            auth = OwnerAuth(Path(folder) / "owner.sqlite3", "https://oauth.example", "fixture")
            with auth.tx() as db:
                mode = db.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                t1 = auth.issue(db, "client-1")
                t2 = auth.issue(db, "client-1")
                auth.put(db, "pending", "pending-key", "client-1", 600, '["client-1",{},false]')
                auth.put(db, "code", "code-key", "client-1", 180, '{"code":"code-key"}')

            client = OAuthClientInformationFull(
                client_id="client-1",
                redirect_uris=["https://oauth-redirect.googleusercontent.com/r/demo"],
            )

            async def exercise():
                conns_before = auth.connections()
                self.assertEqual(len(conns_before), 2)

                # 1. Revoking link-1's access token removes ONLY that access token; refresh & link-2 remain valid.
                at1 = await auth.load_access_token(t1.access_token)
                self.assertIsNotNone(at1)
                await auth.revoke_token(at1)
                self.assertIsNone(await auth.load_access_token(t1.access_token))
                self.assertIsNotNone(await auth.load_refresh_token(client, t1.refresh_token))
                self.assertIsNotNone(await auth.load_access_token(t2.access_token))
                self.assertIsNotNone(await auth.load_refresh_token(client, t2.refresh_token))

                # Re-issue a fresh access token on link-1, then revoke link-1's refresh token.
                refreshed = await auth.exchange_refresh_token(
                    client, await auth.load_refresh_token(client, t1.refresh_token), []
                )
                self.assertIsNotNone(await auth.load_access_token(refreshed.access_token))
                rt1 = await auth.load_refresh_token(client, t1.refresh_token)
                await auth.revoke_token(rt1)

                # Link-1 refresh + access are gone; link-2 refresh + access + pending + code stay intact.
                self.assertIsNone(await auth.load_refresh_token(client, t1.refresh_token))
                self.assertIsNone(await auth.load_access_token(refreshed.access_token))
                self.assertIsNotNone(await auth.load_refresh_token(client, t2.refresh_token))
                self.assertIsNotNone(await auth.load_access_token(t2.access_token))
                self.assertEqual(len(auth.connections()), 1)
                with auth.tx() as db:
                    self.assertIsNotNone(auth.get(db, "pending", "pending-key"))
                    self.assertIsNotNone(auth.get(db, "code", "code-key"))

            asyncio.run(exercise())

    def test_dashboard_get_chat_path_includes_older_and_rebound_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state"
            state.mkdir()
            origin = "https://chatpath.example"
            store = Store(state / "control.sqlite3", note_instance=origin)
            links = {"link-1": "Gemini · 11111111"}
            store.sync_links(origin, links)
            store.register_catalog(origin, {"projects": {"alpha": {"root": str(state), "tasks": {}}}, "default": "alpha"}, links)

            for i in range(55):
                store.chat_ticket(origin, "link-1", f"/app/chat-{i}")
            store.set_chat_mode(origin, "link-1", "/app/chat-0", "readonly")
            store.set_chat_project(origin, "link-1", "/app/chat-0", "alpha")

            default_list = store.list_chat_sessions(origin)
            self.assertEqual(len(default_list), 50)
            self.assertNotIn("/app/chat-0", {s["path"] for s in default_list})

            targeted = store.list_chat_sessions(origin, chat_path="/app/chat-0")
            by_path = {s["path"]: s for s in targeted}
            self.assertIn("/app/chat-0", by_path)
            self.assertEqual(by_path["/app/chat-0"]["mode"], "readonly")
            self.assertEqual(by_path["/app/chat-0"]["project"], "alpha")

            with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                reply = dispatch({"v": 1, "op": "dashboard.get", "chatPath": "/app/chat-0"}, state)
                self.assertTrue(reply["ok"], reply)
                dash_paths = {s["path"] for s in reply["data"]["chatSessions"]}
                self.assertIn("/app/chat-0", dash_paths)

                bad = dispatch({"v": 1, "op": "dashboard.get", "chatPath": 123}, state)
                self.assertFalse(bad["ok"])
                self.assertEqual(bad["error"]["code"], "invalid_request")

    def test_chat_ticket_rebind_migrates_notes_and_replies_and_preserves_active_sibling(self):
        with tempfile.TemporaryDirectory() as folder:
            origin = "https://rebind-notes.example"
            store = Store(Path(folder) / "control.sqlite3", note_instance=origin)
            store.sync_links(origin, {
                "link-a1": "Gemini · 11111111",
                "link-a2": "Gemini · 22222222",
            })

            # 1. Active sibling on same instance must NOT steal cid or orphan notes/replies.
            token_active = store.chat_ticket(origin, "link-a1", "/app/active-chat")["sessionToken"]
            store.enqueue_note("stay-with-a1", cid="link-a1", session_path="/app/active-chat")
            reply_active = store.issue_reply("link-a1", token_active, "codex")
            res = store.chat_ticket(origin, "link-a2", "/app/active-chat", draft_token=token_active)
            self.assertEqual(res["sessionToken"], token_active)
            self.assertEqual(store.check_chat_ticket("link-a2", token_active)["cid"], "link-a1")
            delivered_reply = store.receive_reply(reply_active, "reply-active", sender="codex")
            self.assertEqual(delivered_reply["scope"], "session")
            self.assertEqual(delivered_reply["sessionPath"], "/app/active-chat")
            claimed = store.claim_pending_notes("link-a1", "read_file", token_active)
            self.assertEqual([n["text"] for n in claimed], ["stay-with-a1", "reply-active"])

            # 2. Disconnected prior link: rebinding via draft_token AND no-draft migrates notes & reply_bindings.
            token_d = store.chat_ticket(origin, "link-a1", "/app/migrate-draft")["sessionToken"]
            token_s = store.chat_ticket(origin, "link-a1", "/app/migrate-stale")["sessionToken"]
            store.enqueue_note("note-d", cid="link-a1", session_path="/app/migrate-draft")
            store.enqueue_note("note-s", cid="link-a1", session_path="/app/migrate-stale")
            rid_d = store.issue_reply("link-a1", token_d, "codex")
            rid_s = store.issue_reply("link-a1", token_s, "codex")

            # Disconnect link-a1, leaving only link-a2 active on the same instance.
            store.sync_links(origin, {"link-a2": "Gemini · 22222222"})
            rebound_d = store.chat_ticket(origin, "link-a2", "/app/migrate-draft", draft_token=token_d)
            rebound_s = store.chat_ticket(origin, "link-a2", "/app/migrate-stale")
            self.assertEqual(rebound_d["sessionToken"], token_d)
            self.assertEqual(rebound_s["sessionToken"], token_s)

            rep_d = store.receive_reply(rid_d, "reply-d", sender="codex")
            rep_s = store.receive_reply(rid_s, "reply-s", sender="codex")
            self.assertEqual((rep_d["scope"], rep_d["sessionPath"]), ("session", "/app/migrate-draft"))
            self.assertEqual((rep_s["scope"], rep_s["sessionPath"]), ("session", "/app/migrate-stale"))
            self.assertEqual(
                [n["text"] for n in store.claim_pending_notes("link-a2", "read_file", token_d)],
                ["note-d", "reply-d"],
            )
            self.assertEqual(
                [n["text"] for n in store.claim_pending_notes("link-a2", "read_file", token_s)],
                ["note-s", "reply-s"],
            )

    def test_sibling_cross_link_stateful_approvals_handles_and_transfer_tickets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, project = root / "state", root / "demo"
            state.mkdir()
            project.mkdir()
            sample = project / "data.txt"
            sample.write_text("hello", encoding="utf-8")
            save_ui_lang_pref(state, "en")
            config = state / "projects.json"
            config.write_text(json.dumps({"default": "demo", "projects": {
                "demo": {"root": str(project), "tasks": {}, "instructions": []}}}))
            origin = "https://cross-sibling.example"
            active_links = {
                "link-a1": "Gemini · 11111111",
                "link-a2": "Gemini · 22222222",
                "cli-1": "CLI",
            }

            class SiblingAuth(OwnerAuth):
                def connections(self):
                    return dict(active_links)

            auth = SiblingAuth(state / "owner.sqlite3", origin, "fixture")
            projects = Projects(config, root, state)
            mcp = ProtectedMCP("Cross sibling fixture")
            add_file_tools(mcp, root, state, origin, auth.create_upload_ticket, auth.create_download_ticket,
                           projects=projects)
            plugins = PluginContext(mcp, projects, state, auth)
            permissions = Permissions(mcp, projects, auth, state / "control.sqlite3", plugins, approval_wait=0)
            permissions.sync_links()
            store = permissions.store

            for cid_name in ("link-a1", "link-a2"):
                store.save(
                    "demo",
                    dict(connectionId=cid_name, read="allow", write="ask", delete="deny",
                         push="deny", power="deny", tasks={}, plugins={}),
                    0,
                    projects.config["projects"],
                    set(),
                )
            token1 = store.chat_ticket(origin, "link-a1", "/app/chat-1")["sessionToken"]
            token2 = store.chat_ticket(origin, "link-a2", "/app/chat-2")["sessionToken"]

            async def exercise():
                # 1. link-a1 creates approval A1 -> sibling link-a2 checks status (pending -> succeeded with result).
                ask1 = await permissions.call(
                    "link-a1", "write_file", {"path": "out1.txt", "content": "from-a1", "session_id": token1}
                )
                aid1 = ask1.structuredContent["id"]
                st_pending = await permissions.call("link-a2", "approval_status", {"id": aid1, "session_id": token1})
                st_pending_data = st_pending if isinstance(st_pending, dict) else st_pending.structuredContent
                self.assertEqual(st_pending_data["status"], "pending")

                # Different chat token T2 on link-a2 MUST NOT see A1.
                with self.assertRaises(Problem):
                    await permissions.call("link-a2", "approval_status", {"id": aid1, "session_id": token2})

                store.decide(aid1, "allow_once", instance=origin)
                with store.read_tx() as db:
                    approved = db.execute("SELECT * FROM approvals WHERE id=?", (aid1,)).fetchone()
                await permissions.run_approved(approved)
                # Even after finish() sets snapshot=NULL, sibling link-a2 with token1 retrieves result!
                st_done = await permissions.call("link-a2", "approval_status", {"id": aid1, "session_id": token1})
                st_done_data = st_done if isinstance(st_done, dict) else st_done.structuredContent
                self.assertEqual(st_done_data["status"], "succeeded")
                self.assertIn("result", st_done_data)

                # 2. link-a1 creates approval A2 -> sibling link-a2 cancels it with token1 (but T2 cannot).
                ask2 = await permissions.call(
                    "link-a1", "write_file", {"path": "out2.txt", "content": "cancel-me", "session_id": token1}
                )
                aid2 = ask2.structuredContent["id"]
                with self.assertRaises(Problem):
                    await permissions.call("link-a2", "cancel_approval", {"id": aid2, "session_id": token2})
                cancelled = await permissions.call("link-a2", "cancel_approval", {"id": aid2, "session_id": token1})
                cancel_data = cancelled if isinstance(cancelled, dict) else cancelled.structuredContent
                self.assertEqual(cancel_data["status"], "cancelled")

                # 3. Cross-sibling handle resolution for verified session token only.
                sess1 = store.check_chat_ticket("link-a1", token1)
                sess2 = store.check_chat_ticket("link-a2", token2)
                scope = Scope("demo", ("task:build",), [str(project)], "run_task build")
                permissions.remember_handle("job-1", "task", "link-a1", scope, session=sess1)
                row = permissions.resolver.handle("link-a2", "task", "job-1", session=sess1)
                self.assertEqual(row["id"], "job-1")
                with self.assertRaises(PermissionError):
                    permissions.resolver.handle("link-a2", "task", "job-1", session=sess2)
                with self.assertRaises(PermissionError):
                    permissions.resolver.handle("cli-1", "task", "job-1", session=sess1)
                # Stale-instance current_links rows must not allow cross-sibling handle access once revoked on active instance.
                with store.tx() as db:
                    db.execute("INSERT OR REPLACE INTO current_links VALUES (?,?)", ("https://stale-origin.example", "link-a1"))
                    db.execute("INSERT OR REPLACE INTO current_links VALUES (?,?)", ("https://stale-origin.example", "link-a2"))
                    db.execute("DELETE FROM current_links WHERE instance=? AND cid=?", (origin, "link-a1"))
                with self.assertRaises(PermissionError):
                    permissions.resolver.handle("link-a2", "task", "job-1", session=sess1)
                with store.tx() as db:
                    db.execute("DELETE FROM current_links WHERE instance=?", ("https://stale-origin.example",))
                    db.execute("INSERT OR REPLACE INTO current_links VALUES (?,?)", (origin, "link-a1"))

                # 4. Transfer tickets are bound to chat session state and invalidated when disabled/changed.
                dl_res = await permissions.call(
                    "link-a1", "create_download_url", {"path": "data.txt", "session_id": token1}
                )
                dl_data = dl_res.structuredContent or json.loads(dl_res.content[0].text)
                ticket_id = dl_data["download_url"].rsplit("/", 1)[-1]
                info = auth.consume_download_ticket(ticket_id)
                self.assertIn("session", info["binding"])
                permissions.verify_ticket(info)

                # Switching chat to readonly invalidates old ticket (revision bump), while a new readonly download works.
                store.set_chat_mode(origin, "link-a1", "/app/chat-1", "readonly")
                with self.assertRaises(PermissionError):
                    permissions.verify_ticket(info)

                dl_ro = await permissions.call(
                    "link-a1", "create_download_url", {"path": "data.txt", "session_id": token1}
                )
                dl_ro_data = dl_ro.structuredContent or json.loads(dl_ro.content[0].text)
                info_ro = auth.consume_download_ticket(dl_ro_data["download_url"].rsplit("/", 1)[-1])
                permissions.verify_ticket(info_ro)

                # Disabling chat invalidates the readonly download ticket immediately.
                store.set_chat_mode(origin, "link-a1", "/app/chat-1", "disabled")
                with self.assertRaises(PermissionError):
                    permissions.verify_ticket(info_ro)

            asyncio.run(exercise())

    def test_session_id_required_echo_normalization_errors_and_promote_only(self):
        import base64
        import jsonschema

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state, project = root / "state", root / "demo"
            state.mkdir()
            project.mkdir()
            (project / "readme.txt").write_text("echo-ok\n", encoding="utf-8")
            (project / "dot.gif").write_bytes(base64.b64decode(
                "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
            ))
            save_ui_lang_pref(state, "zh-CN")
            (state / "projects.json").write_text(json.dumps({"default": "demo", "projects": {
                "demo": {"root": str(project), "tasks": {}, "instructions": []}}}))
            origin = "https://session-echo.example"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))
            app = build_app(state, 48768, origin, nonce="fixture", plugins=[])

            def native_raw(op, **fields):
                with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                    return dispatch({"v": 1, "op": op, **fields}, state)

            def native(op, **fields):
                reply = native_raw(op, **fields)
                self.assertTrue(reply["ok"], reply)
                return reply["data"]

            async def exercise():
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=origin,
                    headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
                ) as client:
                    async def request(method, **params):
                        reply = await client.post("/mcp", json={
                            "jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                        return reply.json()["result"]

                    # 1. tools/list puts session_id into inputSchema.required & _session_id into outputSchema
                    tools = {t["name"]: t for t in (await request("tools/list"))["tools"]}
                    self.assertTrue(all("session_id" in tool["inputSchema"].get("required", []) for tool in tools.values()))

                    native("policy.save", projectId="demo", revision=0, policy=dict(
                        connectionId=cid, read="allow", write="ask", delete="deny", command="ask",
                        push="deny", power="deny", tasks={}, plugins={}))

                    # 2. Unenrolled connection allows omitted or empty session_id
                    un_omitted = await request("tools/call", name="read_file", arguments={"path": "readme.txt"})
                    un_empty = await request("tools/call", name="read_file", arguments={"path": "readme.txt", "session_id": ""})
                    self.assertFalse(un_omitted["isError"], un_omitted)
                    self.assertFalse(un_empty["isError"], un_empty)
                    self.assertNotIn("_session_id", un_empty.get("structuredContent") or {})

                    # 3. promoteOnly safety boundaries before any ticket is issued for /app/target
                    dash = native("dashboard.get")
                    self.assertTrue(dash["capabilities"].get("sessionTicketPromote"))
                    bad_combo = native_raw("session.ticket", cid=cid, path="/app/target", lookupOnly=True, promoteOnly=True)
                    self.assertFalse(bad_combo["ok"])
                    self.assertEqual(bad_combo["error"]["code"], "invalid_request")
                    p_unknown = native("session.ticket", cid=cid, path="/app/target", draftToken="GB-DEAD-BEEF-9999", promoteOnly=True)
                    self.assertEqual(p_unknown, {"sessionToken": None, "promoted": False})
                    # Must not enroll connection into ticket enforcement
                    still_open = await request("tools/call", name="read_file", arguments={"path": "readme.txt", "session_id": ""})
                    self.assertFalse(still_open["isError"], still_open)

                    # 4. Promote draft:* safely via promoteOnly, while never hijacking another permanent chat
                    draft_path = "draft:" + str(uuid.uuid4())
                    token = native("session.ticket", cid=cid, path=draft_path)["sessionToken"]
                    other_token = native("session.ticket", cid=cid, path="/app/other")["sessionToken"]
                    self.assertEqual(
                        native("session.ticket", cid=cid, path="/app/target", draftToken=other_token, promoteOnly=True),
                        {"sessionToken": None, "promoted": False},
                    )
                    promoted = native("session.ticket", cid=cid, path="/app/target", draftToken=token, promoteOnly=True)
                    self.assertEqual(promoted["sessionToken"], token)
                    self.assertTrue(promoted["promoted"])
                    # Repeat promoteOnly on same path returns existing session with promoted=False
                    promoted_again = native("session.ticket", cid=cid, path="/app/target", draftToken=token, promoteOnly=True)
                    self.assertEqual(promoted_again["sessionToken"], token)
                    self.assertFalse(promoted_again["promoted"])

                    # 5. Missing vs invalid errors are distinct, keep "填入凭证", and do not echo invalid raw value
                    missing_res = await request("tools/call", name="read_file", arguments={"path": "readme.txt", "session_id": "   "})
                    self.assertTrue(missing_res["isError"])
                    self.assertIn("缺少 session_id", missing_res["content"][0]["text"])
                    self.assertIn("_session_id", missing_res["content"][0]["text"])
                    self.assertIn("填入凭证", missing_res["content"][0]["text"])

                    bad_raw = "GB-BAD0-0000-ZZZZ"
                    invalid_res = await request("tools/call", name="read_file", arguments={"path": "readme.txt", "session_id": bad_raw})
                    self.assertTrue(invalid_res["isError"])
                    self.assertIn("session_id 无效", invalid_res["content"][0]["text"])
                    self.assertIn("填入凭证", invalid_res["content"][0]["text"])
                    self.assertNotIn(bad_raw, invalid_res["content"][0]["text"])

                    # 6. Deterministic normalization accepts lowercase, backticks, label prefix, no-hyphen hex
                    compact_hex = token.replace("GB-", "").replace("-", "").lower()
                    for variant in (
                        token.lower(),
                        f"  `{token}`  ",
                        f"会话编号：{token.lower()}",
                        f"gb{compact_hex}",
                    ):
                        ok_res = await request("tools/call", name="read_file", arguments={"path": "readme.txt", "session_id": variant})
                        self.assertFalse(ok_res["isError"], (variant, ok_res))
                        payload = ok_res.get("structuredContent") or json.loads(ok_res["content"][0]["text"])
                        self.assertEqual(payload["_session_id"], token)

                    # 7. Echo _session_id across structured tools, read_image (+ _owner_messages), receipt, status, cancel, interruption
                    scope_res = await request(
                        "tools/call", name="file_access_scope", arguments={"session_id": token}
                    )
                    self.assertFalse(scope_res["isError"], scope_res)
                    scope_data = scope_res.get("structuredContent") or json.loads(scope_res["content"][0]["text"])
                    self.assertEqual(scope_data["_session_id"], token)
                    if "outputSchema" in tools["file_access_scope"]:
                        jsonschema.validate(scope_data, tools["file_access_scope"]["outputSchema"])

                    img_plain = await request("tools/call", name="read_image", arguments={"path": "dot.gif", "session_id": token})
                    self.assertFalse(img_plain["isError"], img_plain)
                    self.assertEqual(json.loads(img_plain["content"][-1]["text"]), {"_session_id": token})

                    native("notes.enqueue", text="图片附注", cid=cid, sessionPath="/app/target")
                    img_noted = await request("tools/call", name="read_image", arguments={"path": "dot.gif", "session_id": token})
                    self.assertFalse(img_noted["isError"], img_noted)
                    img_last = json.loads(img_noted["content"][-1]["text"])
                    self.assertEqual(img_last["_session_id"], token)
                    self.assertEqual([n["text"] for n in img_last["_owner_messages"]], ["图片附注"])

                    ask1 = await request("tools/call", name="write_file", arguments={"path": "w1.txt", "content": "a", "session_id": token})
                    self.assertEqual(ask1["structuredContent"]["_session_id"], token)
                    jsonschema.validate(ask1["structuredContent"], tools["write_file"]["outputSchema"])
                    aid1 = ask1["structuredContent"]["id"]
                    native("approvals.decide", id=aid1, decision="allow_once")
                    async with asyncio.timeout(5):
                        while not (project / "w1.txt").exists():
                            await asyncio.sleep(0.05)
                    # Persisted approval row must NOT contain _session_id
                    with Store(state / "control.sqlite3").read_tx() as db:
                        stored_row = db.execute("SELECT result FROM approvals WHERE id=?", (aid1,)).fetchone()
                    self.assertNotIn("_session_id", stored_row["result"] or "")

                    st1 = await request("tools/call", name="approval_status", arguments={"id": aid1, "session_id": token})
                    self.assertEqual(st1["structuredContent"]["_session_id"], token)
                    self.assertEqual(json.loads(st1["content"][0]["text"])["_session_id"], token)

                    ask2 = await request("tools/call", name="write_file", arguments={"path": "w2.txt", "content": "b", "session_id": token})
                    aid2 = ask2["structuredContent"]["id"]
                    canc = await request("tools/call", name="cancel_approval", arguments={"id": aid2, "session_id": token})
                    self.assertEqual(canc["structuredContent"]["_session_id"], token)

                    native("notes.enqueue", text="叫停", cid=cid, sessionPath="/app/target", mode="steer")
                    interrupted = await request("tools/call", name="write_file", arguments={"path": "w3.txt", "content": "c", "session_id": token})
                    self.assertTrue(interrupted["structuredContent"]["interrupted_by_owner"])
                    self.assertEqual(interrupted["structuredContent"]["_session_id"], token)
                    jsonschema.validate(interrupted["structuredContent"], tools["write_file"]["outputSchema"])

            asyncio.run(exercise())
