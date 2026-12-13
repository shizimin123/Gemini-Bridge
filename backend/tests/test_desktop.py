"""独立桌面审批伴侣与固定域名隧道单元测试。"""

from __future__ import annotations

import asyncio
import http.client
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

import os
import anyio
from unittest.mock import MagicMock

from gemini_bridge.cli import named_tunnel, start_named_tunnel_process
from gemini_bridge import native_host
from gemini_bridge.control_store import Store
import threading
import httpx

from gemini_bridge.desktop_ui import (
    ApprovalWatcher,
    DesktopBridgeApi,
    LocalStaticAssetServer,
    ServiceController,
    SingleInstanceGuard,
    _resolve_window_icon,
    count_pending_links,
    extract_approval_code,
    load_desktop_prefs,
    resolve_skill_dir,
    resolve_ui_dir,
    run_desktop_companion,
    sanitize_desktop_prefs,
    save_desktop_prefs,
    set_window_on_top,
)
from gemini_bridge.cli import main as cli_main
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.owner_auth import OwnerAuth, SCOPE, digest
from gemini_bridge.project_registry import Projects
from gemini_bridge.service import build_app
from gemini_bridge.settings import read_json, write_json
from gemini_bridge.workspace_admin import WorkspaceAdmin


class DesktopUiTests(unittest.TestCase):
    def test_running_tray_refreshes_after_native_language_change(self):
        webview = MagicMock()
        tray = MagicMock()
        tray.Icon.return_value.visible = True

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(sys.modules, {"webview": webview, "pystray": tray}),
            patch("gemini_bridge.desktop_ui.LocalStaticAssetServer"),
            patch("gemini_bridge.desktop_ui._load_tray_image"),
            patch("gemini_bridge.desktop_ui.ApprovalWatcher") as watcher,
        ):
            directory = Path(tmp)
            save_ui_lang_pref(directory, "zh-CN")
            controller = ServiceController(directory)

            def run_ui(setup, **_kwargs):
                setup()
                refresh = watcher.call_args.kwargs["on_tick"]
                labels = [call.args[0] for call in tray.MenuItem.call_args_list]
                self.assertEqual([label(None) for label in labels], [
                    "打开控制台", "复制 MCP 网址", "启动本机服务", "窗口始终置顶", "退出 Gemini Bridge",
                ])
                self.assertEqual(webview.create_window.call_args.kwargs["title"], "Gemini Bridge · 本机审批伴侣")
                refresh()
                tray.Icon.return_value.update_menu.assert_not_called()

                reply = native_host.dispatch({"v": 1, "op": "prefs.setLanguage", "lang": "en"}, directory=directory)
                self.assertTrue(reply["ok"], reply)
                refresh()
                self.assertEqual([label(None) for label in labels], [
                    "Open Console", "Copy MCP URL", "Start Local Service", "Always on Top", "Quit Gemini Bridge",
                ])
                self.assertEqual(webview.create_window.return_value.title, "Gemini Bridge · Local Approval Companion")
                refresh()
                tray.Icon.return_value.update_menu.assert_called_once()

            webview.start.side_effect = run_ui
            run_desktop_companion(directory, controller=controller)

    def test_service_errors_follow_saved_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_ui_lang_pref(directory, "en")
            controller = ServiceController(directory)
            # The previous worker is still alive after stop's join attempt.
            controller._worker = MagicMock()
            controller._worker.is_alive.return_value = True
            api = DesktopBridgeApi(directory, controller=controller)
            self.assertEqual(api.start_service()["error"], "The service is running or starting. Stop it first or select Restart.")
            self.assertEqual(api.approve_link("")["error"], "No valid pairing code found. Copy the full code or link from the confirmation page.")

            self.assertTrue(api.dispatch({"v": 1, "op": "prefs.setLanguage", "lang": "zh-CN"})["ok"])
            result = api.restart_service()
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "旧服务正在关闭中，请稍候再试。")
            self.assertEqual(api.add_folder_path("")["error"], "未选择有效目录。")

    def test_extract_approval_code_variants(self):
        hex_code = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718"
        self.assertEqual(extract_approval_code(hex_code), hex_code)
        self.assertEqual(
            extract_approval_code(f"https://demo-123.trycloudflare.com/owner/{hex_code}"),
            hex_code,
        )
        self.assertEqual(
            extract_approval_code(f"gemini-bridge approve {hex_code}"),
            hex_code,
        )
        legacy_code = "-AbCdEfGhIjKlMnOpQrStUvWxYz01234"
        self.assertEqual(extract_approval_code(f"gemini-bridge approve -- {legacy_code}"), legacy_code)
        self.assertIsNone(extract_approval_code("not-a-valid-code"))
        self.assertIsNone(extract_approval_code(""))

    def test_resolve_ui_and_skill_dirs(self):
        ui_dir = resolve_ui_dir()
        self.assertTrue((ui_dir / "index.html").is_file())
        self.assertTrue((ui_dir / "panel.js").is_file())
        skill_dir = resolve_skill_dir()
        self.assertIsNotNone(skill_dir)
        self.assertTrue((skill_dir / "SKILL.md").is_file())

    def test_static_server_security_boundaries(self):
        ui_dir = resolve_ui_dir()
        srv = LocalStaticAssetServer(ui_dir)
        srv.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=2)
            conn.request("GET", "/index.html?desktop=1")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")
            self.assertIn(b"desktop-bar", body)

            # 非法 Host 头必须被 403 拒绝（防止 DNS Rebinding）
            conn.request("GET", "/index.html?desktop=1", headers={"Host": "evil.example.com"})
            resp_host = conn.getresponse()
            resp_host.read()
            self.assertEqual(resp_host.status, 403)

            # 禁止访问目录列表或越权路径
            conn.request("GET", "/icons/")
            resp2 = conn.getresponse()
            resp2.read()
            self.assertIn(resp2.status, (403, 404))

            conn.request("GET", "/../build.mjs")
            resp3 = conn.getresponse()
            resp3.read()
            self.assertIn(resp3.status, (403, 404))
            conn.close()
        finally:
            srv.stop()

    def test_desktop_api_approve_link_and_add_folder(self):
        # 在工作区根目录下创建非受保护测试目录（避免 Windows AppData\Local\Temp 触发安全边界拦截）
        base = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=base) as proj_parent:
            state = Path(tmp) / "state"
            state.mkdir()
            project_dir = Path(proj_parent) / "demo project"
            project_dir.mkdir()
            origin = "https://demo.example.com"
            write_json(state / "runtime.json", {"port": 47645, "origin": origin, "nonce": "n1"})
            write_json(state / "projects.json", {"default": None, "projects": {}})

            auth = OwnerAuth(state / "owner.sqlite3", origin, "registered project permissions")
            client = OAuthClientInformationFull(
                client_id="client-1",
                redirect_uris=["https://oauth-redirect.googleusercontent.com/r/demo"],
            )
            params = AuthorizationParams(
                state="st1",
                scopes=[SCOPE],
                code_challenge="challenge",
                redirect_uri="https://oauth-redirect.googleusercontent.com/r/demo",
                redirect_uri_provided_explicitly=True,
                resource=origin + "/mcp",
            )
            owner_url = asyncio.run(auth.authorize(client, params))
            self.assertEqual(count_pending_links(state), 1)

            api = DesktopBridgeApi(state)
            info = api.get_desktop_info()
            self.assertEqual(info["mcpEndpoint"], f"{origin}/mcp")
            self.assertEqual(info["pendingLinks"], 1)

            # 支持直接粘贴完整确认页链接完成批准
            res = api.approve_link(owner_url)
            self.assertTrue(res["ok"], res)
            self.assertEqual(count_pending_links(state), 0)

            # 离线状态添加项目目录
            add_res = api.add_folder_path(str(project_dir))
            self.assertTrue(add_res["ok"], add_res)
            saved = json.loads((state / "projects.json").read_text(encoding="utf-8"))
            self.assertEqual(add_res["projectId"], "demo-project")
            self.assertEqual(saved["projects"][add_res["projectId"]]["root"], str(project_dir))

    def test_offline_remove_then_readd_does_not_restore_grants(self):
        base = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=base) as folders:
            state = Path(tmp)
            write_json(state / "projects.json", {"default": None, "projects": {}})
            api = DesktopBridgeApi(state)
            project = Path(folders) / "demo"
            other = Path(folders) / "other"
            for folder in (project, other):
                folder.mkdir()
                self.assertTrue(api.add_folder_path(str(folder))["ok"])
            store = Store(state / "control.sqlite3")
            cid = "conn_test"
            origin = "https://bridge.example.com"
            store.sync_links(origin, {cid: "Test"})
            projects = read_json(state / "projects.json", {})["projects"]
            policy = dict.fromkeys(("read", "write", "delete", "push", "power"), "allow")
            policy.update(connectionId=cid, tasks={}, plugins={})
            for project_id in projects:
                store.save(project_id, policy, 0, projects, set())
            with store.tx() as db:
                def enqueue(instance, project_id):
                    return store.enqueue(db, instance, cid, project_id, "write_file", ["file"], "test",
                                         None, {"path": "file"}, {"action": "write_file"}, 1)
                pending = enqueue(origin, "demo")
                approved = enqueue("https://previous.example.com", "demo")
                unaffected = enqueue(origin, "other")
            store.decide(approved, "allow_once")

            self.assertTrue(api.remove_project("demo")["ok"])
            with store.tx() as db:
                self.assertEqual(store.policy(db, cid, "demo"), (0, {}))
            # Older versions could have left a policy row for this now-unregistered ID.
            store.save("demo", policy, 0, projects, set())
            self.assertEqual(api.add_folder_path(str(project))["projectId"], "demo")
            with store.tx() as db:
                self.assertEqual(store.policy(db, cid, "demo"), (0, {}))
                self.assertEqual(store.policy(db, cid, "other"), (1, policy))
                self.assertEqual(dict(db.execute("SELECT id,status FROM approvals")),
                                 {pending: "stale", approved: "stale", unaffected: "pending"})

    def test_approval_watcher_triggers_once_and_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            store = Store(state / "control.sqlite3")
            seen_events = []
            cleared = []
            watcher = ApprovalWatcher(
                state,
                on_new_pending=lambda ids: seen_events.append(ids),
                on_all_cleared=lambda: cleared.append(True),
            )
            self.assertEqual(watcher.poll_once(), set())
            self.assertEqual(seen_events, [])

            store.sync_links("https://demo.example.com", {"link-1": "Gemini · demo"})
            # 插入一条待审批记录
            with store.tx() as db:
                aid = store.enqueue(
                    db,
                    "https://demo.example.com",
                    "link-1",
                    "demo",
                    "write",
                    ["hello.txt"],
                    "create file",
                    "+hi",
                    {"path": "hello.txt"},
                    {"digest": "abc"},
                    1,
                )
            self.assertEqual(watcher.poll_once(), {aid})
            self.assertEqual(seen_events, [[aid]])
            # 同一待审批不重复弹窗
            self.assertEqual(watcher.poll_once(), {aid})
            self.assertEqual(len(seen_events), 1)

            # 拒绝后清空，触发解除临时置顶
            store.decide(aid, "deny", instance="https://demo.example.com")
            self.assertEqual(watcher.poll_once(), set())
            self.assertEqual(cleared, [True])

    def test_named_tunnel_requires_https_origin(self):
        with self.assertRaises(ValueError):
            with named_tunnel("fake-token", "http://127.0.0.1:47645", 47645):
                pass
        with patch("gemini_bridge.cli._find_cloudflared", return_value=None):
            with self.assertRaises(ValueError):
                with named_tunnel("fake-token", "https://mcp.example.com", 47645):
                    pass

    def test_secret_url_auth_mode_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            write_json(state / "projects.json", {"default": None, "projects": {}})
            with self.assertRaises(ValueError):
                build_app(state, 47645, "https://oauth.example.com", plugins=[], nonce="nonce-1", auth_mode="secret-url")
        with self.assertRaises(SystemExit) as ctx:
            cli_main(["serve", "--auth", "secret-url"])
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertEqual(sanitize_desktop_prefs({"authMode": "secret-url"})["authMode"], "oauth")

    def test_service_controller_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            started_calls = []

            def fake_run(directory, args, *, mode=None, on_ready=None, stop_event=None):
                started_calls.append((mode, args.auth))
                class DummySvc:
                    should_exit = False
                svc = DummySvc()
                if on_ready:
                    on_ready("https://ctrl.example.com", svc, "/mcp", args.auth)
                while not stop_event.is_set() and not svc.should_exit:
                    stop_event.wait(0.05)

            ctrl = ServiceController(state, runner=fake_run)
            res = ctrl.start({"mode": "tunnel", "authMode": "secret-url"})
            self.assertTrue(res["ok"])
            for _ in range(40):
                if ctrl.status()["lifecycle"] == "running":
                    break
                threading.Event().wait(0.05)
            st1 = ctrl.status()
            self.assertEqual(st1["lifecycle"], "running")
            self.assertEqual(st1["authMode"], "oauth")
            self.assertEqual(st1["mcpEndpoint"], "https://ctrl.example.com/mcp")
            self.assertEqual(load_desktop_prefs(state)["authMode"], "oauth")

            ctrl.restart({"mode": "serve"})
            for _ in range(40):
                if ctrl.status()["lifecycle"] == "running":
                    break
                threading.Event().wait(0.05)
            st2 = ctrl.status()
            self.assertEqual(st2["lifecycle"], "running")
            self.assertEqual(st2["mode"], "serve")

            stopped = ctrl.stop()
            self.assertTrue(stopped["ok"])
            self.assertEqual(ctrl.status()["lifecycle"], "stopped")
            self.assertEqual(started_calls, [("tunnel", "oauth"), ("serve", "oauth")])

    def test_single_instance_guard_prevents_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            g1 = SingleInstanceGuard(sd)
            g2 = SingleInstanceGuard(sd)
            self.assertTrue(g1.acquire())
            try:
                self.assertFalse(g2.acquire())
                g2.signal_existing()
                self.assertTrue((sd / "desktop_wakeup").is_file())
            finally:
                g1.release()
            # 释放后新实例可正常获取锁
            g3 = SingleInstanceGuard(sd)
            self.assertTrue(g3.acquire())
            g3.release()

    def test_stop_cancels_quick_tunnel_before_it_reports_an_address(self):
        reading_output = threading.Event()
        tunnel_exited = threading.Event()

        def read_output(_size):
            reading_output.set()
            tunnel_exited.wait()
            return b""

        proc = MagicMock()
        proc.stdout.read1.side_effect = read_output
        proc.poll.return_value = None
        proc.terminate.side_effect = tunnel_exited.set

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"GEMINI_BRIDGE_TUNNEL_TOKEN": ""}),
            patch("gemini_bridge.cli._find_cloudflared", return_value="cloudflared"),
            patch("gemini_bridge.cli.subprocess.Popen", return_value=proc),
        ):
            controller = ServiceController(Path(tmp))
            try:
                self.assertTrue(controller.start({"mode": "tunnel", "port": 47645})["ok"])
                self.assertTrue(reading_output.wait(2))
                stopped = controller.stop()
                self.assertEqual(stopped["lifecycle"], "stopped")
                proc.terminate.assert_called_once()
            finally:
                tunnel_exited.set()
                controller.stop()

    def test_named_tunnel_passes_token_via_env_not_argv(self):
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdout.read1.return_value = b""
        secret_tok = "cf-secret-token-value-xyz"
        with patch("gemini_bridge.cli._find_cloudflared", return_value="/usr/bin/cloudflared"),              patch("subprocess.Popen", return_value=fake_proc) as popen_mock:
            origin, proc = start_named_tunnel_process(secret_tok, "https://mcp.example.com", 47645)
            self.assertEqual(origin, "https://mcp.example.com")
            self.assertIs(proc, fake_proc)
            argv = popen_mock.call_args.args[0]
            env = popen_mock.call_args.kwargs["env"]
            self.assertNotIn("--token", argv)
            self.assertNotIn(secret_tok, argv)
            self.assertEqual(env.get("TUNNEL_TOKEN"), secret_tok)

    def test_quick_tunnel_ignores_api_trycloudflare_error_urls(self):
        from gemini_bridge.cli import start_quick_tunnel_process

        # 1. Error log mentioning https://api.trycloudflare.com/tunnel must fail instead of returning a fake origin.
        eof_proc = MagicMock()
        eof_proc.poll.return_value = 1
        eof_proc.stdout.read1.side_effect = [
            b'2026-12-11T00:00:00Z ERR failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": EOF\n',
            b"",
        ]
        with (
            patch("gemini_bridge.cli._find_cloudflared", return_value="cloudflared"),
            patch("gemini_bridge.cli.subprocess.Popen", return_value=eof_proc),
        ):
            with self.assertRaises(ValueError) as ctx:
                start_quick_tunnel_process(47645, provider="cloudflare")
            self.assertIn("api.trycloudflare.com/tunnel", str(ctx.exception))

        # 2. 429 on api.trycloudflare.com/tunnel must surface rate-limit guidance rather than matching api.trycloudflare.com.
        rl_proc = MagicMock()
        rl_proc.poll.return_value = 1
        rl_proc.stdout.read1.side_effect = [
            b'ERR Post "https://api.trycloudflare.com/tunnel": 429 Too Many Requests\n',
            b"",
        ]
        with (
            patch("gemini_bridge.cli._find_cloudflared", return_value="cloudflared"),
            patch("gemini_bridge.cli.subprocess.Popen", return_value=rl_proc),
        ):
            with self.assertRaises(ValueError) as ctx:
                start_quick_tunnel_process(47645, provider="cloudflare")
            self.assertIn("429", str(ctx.exception))

        # 3. Retry after api.trycloudflare.com error still picks up a real tunnel subdomain (including api-* prefix).
        ok_proc = MagicMock()
        ok_proc.poll.return_value = None
        ok_proc.stdout.read1.side_effect = [
            b'ERR Post "https://api.trycloudflare.com/tunnel": EOF\n',
            b'INF |  https://api-dog-cat-bird.trycloudflare.com  |\n',
            b"",
        ]
        with (
            patch("gemini_bridge.cli._find_cloudflared", return_value="cloudflared"),
            patch("gemini_bridge.cli.subprocess.Popen", return_value=ok_proc),
        ):
            origin, proc = start_quick_tunnel_process(47645, provider="cloudflare")
            self.assertEqual(origin, "https://api-dog-cat-bird.trycloudflare.com")
            self.assertIs(proc, ok_proc)

    def test_quick_tunnel_auto_falls_back_to_localhost_run_on_429(self):
        import io
        from gemini_bridge import cli as bridge_cli

        cf_proc = MagicMock()
        cf_proc.poll.return_value = 1
        cf_proc.stdout.read1.side_effect = [
            b'ERR quick tunnel provisioning failed with status 429\n',
            b"",
        ]
        ssh_proc = MagicMock()
        ssh_proc.pid = 54321
        ssh_proc.poll.return_value = None
        ssh_proc.stdout.read1.side_effect = [
            b'To manage custom domains go to https://admin.localhost.run/\n',
            b'b62b577f916d47.app.lhr.life tunneled with tls termination, https://b62b577f916d47.app.lhr.life\n',
            b"",
        ]
        stderr_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with (
                patch("gemini_bridge.cli._find_cloudflared", return_value="cloudflared"),
                patch("gemini_bridge.cli._find_ssh", return_value="/usr/bin/ssh"),
                patch("gemini_bridge.cli._attach_windows_kill_on_close_job", return_value=None),
                patch("gemini_bridge.cli.subprocess.Popen", side_effect=[cf_proc, ssh_proc]) as popen_mock,
                patch("sys.stderr", stderr_buf),
            ):
                origin, proc = bridge_cli.start_quick_tunnel_process(47645, directory=state, provider="auto")
                self.assertEqual(origin, "https://b62b577f916d47.app.lhr.life")
                self.assertIs(proc, ssh_proc)
                self.assertEqual(popen_mock.call_count, 2)
                ssh_argv = popen_mock.call_args_list[1].args[0]
                self.assertIn("nokey@localhost.run", ssh_argv)
                self.assertIn("PubkeyAuthentication=no", ssh_argv)
                self.assertIn("localhost.run", stderr_buf.getvalue())
                saved = json.loads((state / "tunnel.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["pid"], 54321)
                self.assertEqual(saved["process"], "ssh")
                bridge_cli.stop_tunnel_process(proc)
                self.assertFalse((state / "tunnel.json").exists())

    def test_tunnel_tracks_managed_pid_cleans_stale_and_warns_external_cloudflared(self):
        import io
        from gemini_bridge import cli as bridge_cli

        self.assertFalse(bridge_cli._is_cloudflared_pid(os.getpid()))

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            meta = state / "tunnel.json"
            meta.write_text(json.dumps({"pid": 999999, "kind": "named"}), encoding="utf-8")

            fake_proc = MagicMock()
            fake_proc.pid = 43210
            fake_proc.poll.return_value = None
            fake_proc.stdout.read1.return_value = b""

            stderr_buf = io.StringIO()
            with (
                patch("gemini_bridge.cli._find_cloudflared", return_value="/usr/bin/cloudflared"),
                patch("gemini_bridge.cli._terminate_pid", return_value=True) as term_mock,
                patch("gemini_bridge.cli._find_external_cloudflared_pids", return_value=[4242, 7777]),
                patch("gemini_bridge.cli._attach_windows_kill_on_close_job", return_value=None),
                patch("gemini_bridge.cli.subprocess.Popen", return_value=fake_proc),
                patch("sys.stderr", stderr_buf),
            ):
                origin, proc = start_named_tunnel_process(
                    "fake-token", "https://mcp.example.com", 47645, directory=state
                )
                self.assertEqual(origin, "https://mcp.example.com")
                term_mock.assert_called_once_with(999999)
                saved = json.loads(meta.read_text(encoding="utf-8"))
                self.assertEqual(saved["pid"], 43210)
                self.assertEqual(saved["kind"], "named")
                self.assertIn("4242, 7777", stderr_buf.getvalue())
                self.assertIn("4242, 7777", getattr(proc, "_gb_tunnel_warning", ""))

                bridge_cli.stop_tunnel_process(proc)
                self.assertFalse(meta.exists())

    @unittest.skipUnless(os.name == "nt", "Windows Job Object test")
    def test_windows_kill_on_close_job_terminates_tunnel_child_when_job_closes(self):
        import subprocess
        from gemini_bridge import cli as bridge_cli

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            job = bridge_cli._attach_windows_kill_on_close_job(proc)
            self.assertIsNotNone(job)
            self.assertIs(getattr(proc, "_gb_windows_job", None), job)
            # Closing only the job handle simulates parent crash / window close.
            job.Close()
            proc._gb_windows_job = None
            proc.wait(timeout=3)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)

    def test_prefs_port_range_auto_mkdir_and_no_env_mutation(self):
        self.assertIsNone(sanitize_desktop_prefs({"port": 80})["port"])
        self.assertIsNone(sanitize_desktop_prefs({"port": 1023})["port"])
        self.assertEqual(sanitize_desktop_prefs({"port": 1024})["port"], 1024)
        self.assertEqual(sanitize_desktop_prefs({"port": 65535})["port"], 65535)
        self.assertIsNone(sanitize_desktop_prefs({"port": 70000})["port"])

        with tempfile.TemporaryDirectory() as tmp:
            fresh_dir = Path(tmp) / "uninitialized" / "state"
            self.assertFalse(fresh_dir.exists())
            saved = save_desktop_prefs(fresh_dir, {"mode": "serve", "authMode": "secret-url", "port": 48000})
            self.assertEqual(saved["authMode"], "oauth")
            self.assertTrue((fresh_dir / "desktop_prefs.json").is_file())

            # dispatch 显式传入目录，不应篡改进程级 GEMINI_BRIDGE_STATE_DIR
            sentinel = os.environ.get("GEMINI_BRIDGE_STATE_DIR")
            api = DesktopBridgeApi(fresh_dir)
            reply = api.dispatch({"v": 1, "op": "dashboard.get"})
            self.assertTrue(reply["ok"])
            self.assertEqual(os.environ.get("GEMINI_BRIDGE_STATE_DIR"), sentinel)

    def test_oauth_notifications_cancelled_cancels_running_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            write_json(state / "projects.json", {"default": None, "projects": {}})
            origin = "https://cancel.example.com"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))
            app = build_app(state, 47645, origin, plugins=[], nonce="nonce-c")
            route = next(r for r in app.routes if getattr(r, "path", None) == "/mcp")
            cancellation = None
            for cell in route.app.__closure__ or ():
                if hasattr(cell.cell_contents, "calls") and hasattr(cell.cell_contents, "cancel_notification"):
                    cancellation = cell.cell_contents
                    break
            self.assertIsNotNone(cancellation)

            async def exercise():
                headers = {
                    "host": "cancel.example.com",
                    "accept": "application/json, text/event-stream",
                    "content-type": "application/json",
                    "authorization": f"Bearer {tok.access_token}",
                }
                async with app.router.lifespan_context(app):
                    scope = anyio.CancelScope()
                    cancellation.calls[(cid, 99)] = scope
                    try:
                        transport = httpx.ASGITransport(app=app)
                        async with httpx.AsyncClient(transport=transport, base_url=origin) as client:
                            resp = await client.post(
                                "/mcp",
                                headers=headers,
                                json={
                                    "jsonrpc": "2.0",
                                    "method": "notifications/cancelled",
                                    "params": {"requestId": 99, "reason": "user aborted"},
                                },
                            )
                            self.assertEqual(resp.status_code, 202, resp.text)
                            self.assertTrue(scope.cancel_called)
                    finally:
                        cancellation.calls.pop((cid, 99), None)

            asyncio.run(exercise())

    def test_window_icon_and_safe_on_top(self):
        ui_dir = resolve_ui_dir()
        with tempfile.TemporaryDirectory() as tmp:
            icon_path = _resolve_window_icon(ui_dir, Path(tmp))
            self.assertIsNotNone(icon_path)
            self.assertTrue(Path(icon_path).is_file())
            self.assertEqual(Path(icon_path).suffix.lower(), ".ico")

            # 静态服务允许读取 icon.ico
            srv = LocalStaticAssetServer(ui_dir)
            srv.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=2)
                conn.request("GET", "/icons/icon.ico")
                resp = conn.getresponse()
                data = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertGreater(len(data), 100)
                conn.close()
            finally:
                srv.stop()

            # 无 uid 的轻量 Mock 窗口安全走 on_top 属性
            class DummyWindow:
                on_top = False

            dummy = DummyWindow()
            self.assertTrue(set_window_on_top(dummy, True))
            self.assertTrue(dummy.on_top)
            self.assertTrue(set_window_on_top(dummy, False))
            self.assertFalse(dummy.on_top)

            # Windows 下带 uid 的 pywebview 窗口异常/未命中实例时，绝不回退写 window.on_top
            class GuardedWin32Window:
                uid = "missing-winforms-uid"

                @property
                def on_top(self):
                    return False

                @on_top.setter
                def on_top(self, _value):
                    raise AssertionError("win32 真实窗口异常路径绝不能回退写 window.on_top")

            guarded = GuardedWin32Window()
            with patch("gemini_bridge.desktop_ui.sys.platform", "win32"):
                with self.assertLogs("gemini_bridge.desktop_ui", level="WARNING"):
                    self.assertFalse(set_window_on_top(guarded, True))

            api = DesktopBridgeApi(Path(tmp))
            api.attach_window(guarded)
            with patch("gemini_bridge.desktop_ui.sys.platform", "win32"):
                with self.assertLogs("gemini_bridge.desktop_ui", level="WARNING"):
                    res = api.set_always_on_top(True)
            self.assertFalse(res["ok"])
            self.assertFalse(res["alwaysOnTop"])
            self.assertFalse(api.user_pinned)

        # CSS 必须包含全局 [hidden] { display: none !important; } 防止 flex 覆盖隐藏配对码表单
        css = (ui_dir / "style.css").read_text(encoding="utf-8")
        self.assertIn("[hidden]", css)
        self.assertIn("display: none !important;", css)

    def test_projects_remove_preserves_disk_dir_and_cleans_control_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            ws1 = Path(tmp) / "ws-one"
            ws2 = Path(tmp) / "ws-two"
            ws1.mkdir()
            ws2.mkdir()
            sentinel1 = ws1 / "keep-me.txt"
            sentinel1.write_text("still-on-disk", encoding="utf-8")

            registry_path = state / "projects.json"
            write_json(registry_path, {
                "default": "ws-one",
                "projects": {
                    "ws-one": {"root": str(ws1), "instructions": [], "tasks": {}},
                    "ws-two": {"root": str(ws2), "instructions": [], "tasks": {}},
                },
            })

            # 1) 离线桌面伴侣 API：移除默认工作区 ws-one 后应自动顺延 ws-two，且磁盘目录完好无损
            api = DesktopBridgeApi(state)
            off_reply = api.remove_project("ws-one")
            self.assertTrue(off_reply["ok"], off_reply)
            self.assertEqual(off_reply["removedId"], "ws-one")
            self.assertEqual(off_reply["defaultProjectId"], "ws-two")
            self.assertTrue(sentinel1.is_file())
            self.assertEqual(sentinel1.read_text(encoding="utf-8"), "still-on-disk")
            disk_after_off = read_json(registry_path, {})
            self.assertEqual(disk_after_off["default"], "ws-two")
            self.assertNotIn("ws-one", disk_after_off["projects"])

            # 2) 在线热管理 WorkspaceAdmin：移除 ws-two 时同步清理权限表、把 pending 审批置 stale、刷新目录列表且保留磁盘目录
            sentinel2 = ws2 / "keep-two.txt"
            sentinel2.write_text("safe", encoding="utf-8")
            origin = "https://bridge.example.com"
            store = Store(state / "control.sqlite3")
            projects_map = {"ws-two": {"root": str(ws2), "tasks": {}}}
            store.register_catalog(
                origin,
                {
                    "default": "ws-two",
                    "projects": projects_map,
                    "plugins": [],
                    "commands": True,
                },
                {"conn_test": "Test"},
            )
            store.sync_links(origin, {"conn_test": "Test"})
            store.save(
                "ws-two",
                {
                    "connectionId": "conn_test",
                    "read": "allow",
                    "write": "ask",
                    "delete": "deny",
                    "push": "deny",
                    "power": "deny",
                    "command": "ask",
                    "commandAllowPrefixes": [],
                    "tasks": {},
                    "plugins": {},
                },
                0,
                projects_map,
                set(),
                commands=True,
            )
            with store.tx() as db:
                aid = store.enqueue(
                    db,
                    origin,
                    "conn_test",
                    "ws-two",
                    "write_file",
                    ["keep-two.txt"],
                    "test",
                    None,
                    {"path": "keep-two.txt"},
                    {"action": "write_file"},
                    1,
                )
            catalog = Projects(registry_path, state, state)
            admin = WorkspaceAdmin(catalog, store, origin, registry_path, write_json)
            live_result = admin.remove("ws-two")
            self.assertEqual(live_result, {"removedId": "ws-two", "defaultProjectId": None, "projectsCount": 0})
            self.assertEqual(catalog.config["projects"], {})
            self.assertEqual(store.catalog(origin)["projects"], {})
            with store.tx() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM policies").fetchone()[0], 0)
                status = db.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()[0]
                self.assertEqual(status, "stale")
            self.assertTrue(sentinel2.is_file())

            with self.assertRaises(ValueError):
                admin.remove("missing-ws")

    def test_failed_run_cleans_up_created_tunnel_process(self):
        proc = MagicMock()
        proc.poll.return_value = None
        stop_calls = []

        def fake_stop(target):
            if target is not None:
                stop_calls.append(target)

        def failing_run(*_args, **_kwargs):
            raise OSError(10048, "Address already in use")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"GEMINI_BRIDGE_TUNNEL_TOKEN": ""}),
            patch("gemini_bridge.cli.start_quick_tunnel_process", return_value=("https://fail.trycloudflare.com", proc)),
            patch("gemini_bridge.cli.stop_tunnel_process", side_effect=fake_stop),
            patch("gemini_bridge.cli.run", side_effect=failing_run),
        ):
            ctrl = ServiceController(Path(tmp))
            res = ctrl.start({"mode": "tunnel", "port": 47645})
            self.assertTrue(res["ok"])
            for _ in range(40):
                if ctrl.status()["lifecycle"] == "error":
                    break
                threading.Event().wait(0.05)
            self.assertEqual(ctrl.status()["lifecycle"], "error")
            self.assertEqual(stop_calls, [proc])
            self.assertIsNone(ctrl._tunnel_proc)


class PortFallbackTests(unittest.TestCase):
    def _make_args(self, port=None):
        from types import SimpleNamespace

        return SimpleNamespace(
            command="serve",
            mode="serve",
            auth="oauth",
            origin="https://example.com",
            tunnel_token=None,
            port=port,
            no_plugins=True,
            plugin=None,
            enable_power=False,
        )

    def test_default_port_blocked_falls_back_to_ephemeral(self):
        from gemini_bridge import cli

        bound_ports = []
        fake_sock = MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        fake_sock.getsockname.return_value = ("127.0.0.1", 54321)

        def fake_bind(addr):
            bound_ports.append(addr[1])
            if addr[1] != 0:
                err = OSError(10013, "Permission denied")
                err.winerror = 10013
                raise err

        fake_sock.bind.side_effect = fake_bind
        fake_svc = MagicMock()
        ready_info = []

        def fake_on_ready(origin, service, mcp_path="/mcp", auth_mode="oauth"):
            ready_info.append((origin, mcp_path))

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "GEMINI_BRIDGE_PORT"}, clear=True),
            patch("gemini_bridge.cli.socket.socket", return_value=fake_sock),
            patch("gemini_bridge.service.server", return_value=fake_svc) as mock_server,
        ):
            cli.run(Path(tmp), self._make_args(port=None), on_ready=fake_on_ready)
            self.assertEqual(bound_ports, [47645, 0])
            self.assertEqual(mock_server.call_args.args[1], 54321)
            self.assertEqual(ready_info, [("https://example.com", "/mcp")])

    def test_explicit_port_blocked_still_raises(self):
        from gemini_bridge import cli

        fake_sock = MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        err = OSError(10013, "Permission denied")
        err.winerror = 10013
        fake_sock.bind.side_effect = err

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("gemini_bridge.cli.socket.socket", return_value=fake_sock),
        ):
            with self.assertRaises(OSError):
                cli.run(Path(tmp), self._make_args(port=47645))

    def test_external_tunnel_never_switches_port(self):
        from gemini_bridge import cli

        fake_sock = MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        err = OSError(10013, "Permission denied")
        err.winerror = 10013
        fake_sock.bind.side_effect = err

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != "GEMINI_BRIDGE_PORT"}, clear=True),
            patch("gemini_bridge.cli.socket.socket", return_value=fake_sock),
        ):
            with self.assertRaises(OSError):
                cli.run(
                    Path(tmp),
                    self._make_args(port=None),
                    external_tunnel=("https://tunnel.example.com", MagicMock()),
                )


if __name__ == "__main__":
    unittest.main()
