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
    _FileFormatter,
    _display_width,
    _format_elapsed,
    _pad_display,
    _shorten_path,
    configure_call_logging,
    sanitize_args,
    sanitize_http_path,
    summarize_args,
    summarize_result,
    tool_display_name,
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

    def test_semantic_summarize_args_and_result_remove_noise(self):
        self.assertEqual(
            summarize_args("read_lines", {
                "path": "szxy-campus-security/szxy-security-microserver-surveillance/src/main/java/com/lezhi/szxy/security/surveillance/core/service/impl/AfAiWarningItemServiceImpl.java",
                "start_line": 340,
                "max_lines": 90,
                "session_id": "GB-SECRET-1234",
            }, short_path=True),
            "szxy-campus-security/…/impl/AfAiWarningItemServiceImpl.java (L340, 90行)",
        )
        self.assertNotIn("session_id", summarize_args("search_files", {
            "query": "WarningPushEvent",
            "mode": "text",
            "under": "szxy-campus-security/szxy-security-microserver-surveillance",
            "session_id": "GB-SECRET-1234",
        }))
        self.assertEqual(
            summarize_args("read_project_files", {
                "files": [
                    {"path": "a/b/First.java"},
                    {"path": "a/b/Second.java"},
                    {"path": "a/b/Third.java"},
                    {"path": "a/b/Fourth.java"},
                ],
                "session_id": "GB-SECRET",
            }),
            "4 个文件 (First.java, Second.java, Third.java...)",
        )
        self.assertEqual(
            summarize_result(
                {"path": "D:\\repo\\App.java", "sha256": "abc123", "start_line": 340, "total_lines": 500, "next_line": 430, "text": "..."},
                tool_name="read_lines",
            ),
            ("succeeded", "读取 90 行 (L340-429 / 共 500 行)"),
        )
        self.assertEqual(
            summarize_result(
                {"checkout": "D:\\repo", "matches": [{"path": "a.java"}, {"path": "b.java"}, {"path": "a.java"}]},
                tool_name="search_files",
            ),
            ("succeeded", "命中 3 处 (2 个文件)"),
        )
        self.assertEqual(
            summarize_result(
                {"checkout": "D:\\repo", "results": [{"requested_path": "a/Foo.java", "ok": True}, {"requested_path": "b/Bar.java", "ok": False}]},
                tool_name="read_project_files",
            ),
            ("succeeded", "成功 1/2 个文件 (Foo.java)"),
        )
        self.assertEqual(
            summarize_result(
                {"path": "D:\\repo", "entries": [{"name": "src"}, {"name": "tests"}]},
                tool_name="list_directory",
            ),
            ("succeeded", "共 2 项 (src, tests)"),
        )

    def test_format_elapsed_and_shorten_path(self):
        self.assertEqual(_format_elapsed(218), "218ms")
        self.assertEqual(_format_elapsed(15891), "15.9s")
        self.assertEqual(tool_display_name("read_lines"), "按行读取代码")
        self.assertEqual(tool_display_name("search_files"), "搜索文件与代码")
        self.assertEqual(tool_display_name("read_project_files"), "批量读取项目文件")
        self.assertEqual(tool_display_name("custom_tool_xyz"), "custom_tool_xyz")
        self.assertEqual(_display_width("按行读取代码"), 12)
        self.assertEqual(_display_width(_pad_display("按行读取代码", 22)), 22)
        self.assertEqual(_display_width(_pad_display("HTTP 请求", 22)), 22)
        short = _shorten_path("szxy-campus-security/szxy-security-microserver-surveillance/src/main/java/impl/AfAiWarningItemServiceImpl.java")
        self.assertEqual(short, "szxy-campus-security/…/impl/AfAiWarningItemServiceImpl.java")
        self.assertEqual(_shorten_path("backend/call_log.py"), "backend/call_log.py")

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
        self.assertIn("boom", summary)

        cmd_status, cmd_summary = summarize_result(
            {"job_id": "job1", "exit_code": 1, "stderr_tail": "FileNotFoundError: missing.py", "error_highlights": ""},
            tool_name="run_command",
        )
        self.assertEqual(cmd_status, "failed")
        self.assertIn("job=job1", cmd_summary)
        self.assertIn("FileNotFoundError: missing.py", cmd_summary)

        hi_status, hi_summary = summarize_result(
            {"job_id": "job2", "exit_code": 1, "error_highlights": "L12: AssertionError: bad", "stderr_tail": "tail noise"},
            tool_name="run_command",
        )
        self.assertEqual(hi_status, "failed")
        self.assertIn("AssertionError: bad", hi_summary)

        batch_ok_status, batch_ok_summary = summarize_result(
            {"results": [{"ok": True, "matches": [{"path": "a.py"}]}, {"ok": True, "matches": []}]},
            tool_name="batch_search",
        )
        self.assertEqual((batch_ok_status, batch_ok_summary), ("succeeded", "成功 2/2 个查询，共命中 1 处"))

        batch_err_status, batch_err_summary = summarize_result(
            {"results": [{"ok": False, "error": "Search timed out; narrow the under path"}, {"ok": False, "error": "other"}]},
            tool_name="batch_search",
        )
        self.assertEqual(batch_err_status, "succeeded")
        self.assertIn("成功 0/2 个查询，共命中 0 处", batch_err_summary)
        self.assertIn("失败 2: Search timed out", batch_err_summary)

    def test_multiline_git_exec_is_compacted_to_single_line(self):
        args = {
            "repo_path": "szxy-campus-security",
            "subcommand": "commit",
            "args": ["-m", "feat(security): title\n\n- bullet one\r\n- bullet two"],
        }
        summary = summarize_args("git_exec", args, short_path=False)
        self.assertNotIn("\n", summary)
        self.assertNotIn("\r", summary)
        self.assertIn("feat(security): title - bullet one", summary)

        formatter = _FileFormatter()
        record = logging.LogRecord(
            name="gemini_bridge.calls",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="",
            args=(),
            exc_info=None,
        )
        record.call_event = {
            "kind": "mcp_start",
            "tool": "git_exec",
            "conn": "38064bde",
            "chat": "/app/chat1",
            "arguments": args,
        }
        formatted = formatter.format(record)
        self.assertNotIn("\n", formatted)
        self.assertNotIn("\r", formatted)
        self.assertIn("[MCP ->] action=执行 Git 变更 / 推送 tool=git_exec", formatted)

    def test_cancelled_command_prefers_cancelled_state_without_error_tail(self):
        status, summary = summarize_result(
            {
                "job_id": "job-stop",
                "state": "cancelled",
                "exit_code": 1,
                "stdout_tail": "=== STEP security-base: very long maven output ===",
                "stderr_tail": "cancelled noise",
            },
            tool_name="stop_command",
        )
        self.assertEqual(status, "cancelled")
        self.assertEqual(summary, "job=job-stop exit=1")
        self.assertNotIn("STEP security-base", summary)
        self.assertNotIn("cancelled noise", summary)

        fail_status, fail_summary = summarize_result(
            {
                "job_id": "job-fail",
                "state": "failed",
                "exit_code": 1,
                "stdout_tail": "fatal error tail",
            },
            tool_name="run_command",
        )
        self.assertEqual(fail_status, "failed")
        self.assertIn("fatal error tail", fail_summary)

    def test_duplicate_basenames_disambiguated_in_batch_summaries(self):
        arg_summary = summarize_args("read_project_files", {
            "files": [
                {"path": "mod-a/pom.xml"},
                {"path": "mod-b/pom.xml"},
                {"path": "README.md"},
            ]
        })
        self.assertEqual(arg_summary, "3 个文件 (mod-a/pom.xml, mod-b/pom.xml, README.md)")

        res_status, res_summary = summarize_result(
            {
                "results": [
                    {"ok": True, "requested_path": "mod-a/pom.xml"},
                    {"ok": True, "requested_path": "mod-b/pom.xml"},
                ]
            },
            tool_name="read_project_files",
        )
        self.assertEqual(res_status, "succeeded")
        self.assertEqual(res_summary, "成功 2/2 个文件 (mod-a/pom.xml, mod-b/pom.xml)")

        unique_summary = summarize_args("patch_project_files", {
            "files": [
                {"path": "src/a/Alpha.java"},
                {"path": "src/b/Beta.java"},
            ]
        })
        self.assertEqual(unique_summary, "2 个文件 (Alpha.java, Beta.java)")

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
            (proj / "hello.txt").write_text("hello\nworld\n", encoding="utf-8")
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

                            r_lines = await client.post("/mcp", json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "read_lines", "arguments": {"path": "hello.txt", "start_line": 1, "max_lines": 10}},
                            })
                            self.assertEqual(r_lines.status_code, 200)

                            r_write = await client.post("/mcp", json={
                                "jsonrpc": "2.0",
                                "id": 3,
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
                                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
                            )
                            self.assertGreaterEqual(r_unauth.status_code, 400)

                    asyncio.run(exercise())
                finally:
                    configure_call_logging(verbose=False, log_file=None)

            console_text = stdout_buf.getvalue()
            file_text = log_path.read_text(encoding="utf-8")

            # 控制台输出紧凑可视化单行，使用中文动作名，不含原始 JSON 与 sha256/session_id 噪音
            self.assertNotIn("/healthz", console_text)
            self.assertNotIn("sha256", console_text)
            self.assertNotIn("session_id", console_text)
            self.assertIn("▶ 浏览目录", console_text)
            self.assertIn("共 1 项 (hello.txt)", console_text)
            self.assertIn("▶ 按行读取代码", console_text)
            self.assertIn("hello.txt (L1, 10行)", console_text)
            self.assertIn("读取 2 行 (L1-2 / 共 2 行)", console_text)
            self.assertIn("▶ 写入文件", console_text)
            self.assertIn("out.txt (700 字符)", console_text)
            self.assertIn("⏳ 写入文件", console_text)
            self.assertIn("approval=", console_text)
            self.assertIn("✓ HTTP 请求", console_text)
            self.assertIn("✗ HTTP 请求", console_text)

            # 轮转日志文件保留完整结构化纯文本且绝无 ANSI 转义码
            self.assertNotIn("\x1b[", file_text)
            self.assertNotIn("/healthz", file_text)
            self.assertNotIn("sha256", file_text)
            self.assertIn("[HTTP] GET /.well-known/oauth-protected-resource/mcp status=200", file_text)
            self.assertIn("[HTTP] POST /mcp status=401", file_text)
            self.assertIn("[MCP ->] action=浏览目录 tool=list_directory", file_text)
            self.assertIn("[MCP <-] action=按行读取代码 tool=read_lines", file_text)
            self.assertIn("[MCP <-] action=写入文件 tool=write_file", file_text)
            self.assertIn("status=pending", file_text)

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

    def test_segmented_read_project_files_shows_line_offsets(self):
        arg_summary = summarize_args("read_project_files", {
            "files": [
                {"path": "scripts/sdd_check.py", "start_line": 1},
                {"path": "scripts/sdd_check.py", "start_line": 201},
                {"path": "prd.md"},
            ]
        })
        self.assertEqual(arg_summary, "3 个文件 (sdd_check.py:L1, sdd_check.py:L201, prd.md)")

        res_status, res_summary = summarize_result(
            {
                "results": [
                    {"ok": True, "requested_path": "scripts/sdd_check.py", "start_line": 1},
                    {"ok": True, "requested_path": "scripts/sdd_check.py", "start_line": 201},
                    {"ok": True, "requested_path": "prd.md", "start_line": 1},
                ]
            },
            tool_name="read_project_files",
        )
        self.assertEqual(res_status, "succeeded")
        self.assertEqual(res_summary, "成功 3/3 个文件 (sdd_check.py:L1, sdd_check.py:L201...)")

    def test_batch_error_suffix_includes_failed_target_label(self):
        file_status, file_summary = summarize_result(
            {
                "results": [
                    {"ok": True, "requested_path": "a/Ok.java", "start_line": 1},
                    {"ok": False, "requested_path": "tests/FooTest.java", "error": "[WinError 2] 系统找不到指定的文件。"},
                ]
            },
            tool_name="read_project_files",
        )
        self.assertEqual(file_status, "succeeded")
        self.assertEqual(file_summary, "成功 1/2 个文件 (Ok.java) (失败 1: FooTest.java: [WinError 2] 系统找不到指定的文件。)")

        search_status, search_summary = summarize_result(
            {
                "results": [
                    {"ok": True, "query": "OK", "matches": [{"path": "x.java"}]},
                    {"ok": False, "query": "FEAT-005", "error": "Search timed out; narrow the under path"},
                ]
            },
            tool_name="batch_search",
        )
        self.assertEqual(search_status, "succeeded")
        self.assertEqual(search_summary, '成功 1/2 个查询，共命中 1 处 (失败 1: "FEAT-005": Search timed out; narrow the under path)')

    def test_write_errors_partial_search_traceback_and_end_line_logs(self):
        self.assertEqual(
            summarize_args("read_lines", {"path": "Foo.java", "start_line": 10, "end_line": 25}),
            "Foo.java (L10-L25)",
        )

        w_status, w_summary = summarize_result(
            {
                "results": [
                    {"ok": False, "requested_path": "a/Spec.md", "error": "File exists"},
                    {"ok": False, "requested_path": "b/Plan.md", "error": "File exists"},
                ]
            },
            tool_name="write_project_files",
        )
        self.assertEqual(w_status, "succeeded")
        self.assertEqual(w_summary, "写入 0/2 个文件 (失败 2: Spec.md: File exists)")

        p_status, p_summary = summarize_result(
            {
                "results": [
                    {"ok": True, "query": "file.storage.type", "partial": True, "matches": [{"path": "application.yml"}]},
                    {"ok": False, "query": "001", "error": "Search timed out; narrow the under path"},
                ]
            },
            tool_name="batch_search",
        )
        self.assertEqual(p_status, "succeeded")
        self.assertEqual(p_summary, '成功 1/2 个查询，共命中 1 处 (部分超时 1) (失败 1: "001": Search timed out; narrow the under path)')

        tb_status, tb_summary = summarize_result(
            {
                "job_id": "job-tb",
                "exit_code": 1,
                "stderr_tail": (
                    "Traceback (most recent call last):\n"
                    "  File \"<frozen runpy>\", line 198, in _run_module_as_main\n"
                    "  File \"D:\\app\\check.py\", line 12, in <module>\n"
                    "PermissionError: [WinError 786] Blocked by policy\n"
                ),
            },
            tool_name="run_command",
        )
        self.assertEqual(tb_status, "failed")
        self.assertIn("PermissionError: [WinError 786] Blocked by policy", tb_summary)
        self.assertNotIn("<frozen runpy>", tb_summary)

    def test_ticket_rejection_is_logged_and_echoed_session_id_is_never_leaked(self):
        import base64

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory(dir=repo_root) as proj_parent:
            root = Path(folder)
            state, project = root / "state", Path(proj_parent) / "demo"
            state.mkdir()
            project.mkdir()
            (project / "hello.txt").write_text("hi\n", encoding="utf-8")
            (project / "dot.gif").write_bytes(base64.b64decode(
                "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
            ))
            save_ui_lang_pref(state, "zh-CN")
            (state / "projects.json").write_text(json.dumps({"default": "demo", "projects": {
                "demo": {"root": str(project), "tasks": {}, "instructions": []}}}))
            origin = "https://call-log-ticket.example"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))

            log_path = root / "bridge.log"
            stdout_buf = StringIO()
            with patch("sys.stdout", stdout_buf):
                configure_call_logging(verbose=True, log_file=log_path, max_bytes=1024 * 1024, backup_count=2)
                try:
                    app = build_app(state, 48789, origin, nonce="nonce-ticket-log", plugins=[])
                    with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                        dispatch({
                            "v": 1, "op": "policy.save", "projectId": "demo", "revision": 0,
                            "policy": {"connectionId": cid, "read": "allow", "write": "ask", "delete": "deny",
                                       "command": "ask", "push": "deny", "power": "deny", "tasks": {}, "plugins": {}},
                        }, state)
                        token = dispatch({"v": 1, "op": "session.ticket", "cid": cid, "path": "/app/logged-chat"}, state)["data"]["sessionToken"]

                    async def exercise():
                        async with app.router.lifespan_context(app), httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url=origin,
                            headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
                        ) as client:
                            bad_call = await client.post("/mcp", json={
                                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "read_file", "arguments": {"path": "hello.txt"}},
                            })
                            self.assertTrue(bad_call.json()["result"]["isError"])

                            good_read = await client.post("/mcp", json={
                                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                "params": {"name": "read_file", "arguments": {"path": "hello.txt", "session_id": token}},
                            })
                            self.assertFalse(good_read.json()["result"]["isError"], good_read.json())

                            good_img = await client.post("/mcp", json={
                                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                "params": {"name": "read_image", "arguments": {"path": "dot.gif", "session_id": token}},
                            })
                            self.assertFalse(good_img.json()["result"]["isError"], good_img.json())

                    asyncio.run(exercise())
                finally:
                    configure_call_logging(verbose=False, log_file=None)

            console_text = stdout_buf.getvalue()
            file_text = log_path.read_text(encoding="utf-8")
            self.assertIn("status=error", file_text)
            self.assertIn("缺少 session_id", file_text)
            self.assertIn("✗ 读取文件", console_text)
            self.assertNotIn(token, file_text)
            self.assertNotIn(token, console_text)
            succeeded_lines = [line for line in file_text.splitlines() if "status=succeeded" in line]
            self.assertEqual(len(succeeded_lines), 2)
            for line in succeeded_lines:
                self.assertNotIn("_session_id", line)
            for line in console_text.splitlines():
                if "✓ " in line:
                    self.assertNotIn("_session_id", line)


if __name__ == "__main__":
    unittest.main()
