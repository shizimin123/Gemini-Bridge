import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx

from gemini_bridge.code_outline import extract_outline, outline_files
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.native_host import dispatch
from gemini_bridge.owner_auth import OwnerAuth, digest
from gemini_bridge.project_registry import Projects
from gemini_bridge.project_tree import find_rg, search
from gemini_bridge.service import build_app


class SearchAndOutlineTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[2]
        self._tmp_state = tempfile.TemporaryDirectory()
        self._tmp_proj = tempfile.TemporaryDirectory(dir=self.repo_root)
        self.addCleanup(self._tmp_state.cleanup)
        self.addCleanup(self._tmp_proj.cleanup)

        self.state = Path(self._tmp_state.name)
        self.proj = Path(self._tmp_proj.name) / "demo"
        self.proj.mkdir()
        save_ui_lang_pref(self.state, "zh-CN")
        (self.state / "projects.json").write_text(
            json.dumps({
                "default": "demo",
                "projects": {"demo": {"root": str(self.proj), "tasks": {}, "instructions": []}},
            }),
            encoding="utf-8",
        )

        # Build sample multi-language files
        (self.proj / ".gitignore").write_text("ignored_dir/\n*.log\n", encoding="utf-8")
        (self.proj / "ignored_dir").mkdir()
        (self.proj / "ignored_dir" / "secret.java").write_text("// WarningPushEvent ignored\n", encoding="utf-8")
        (self.proj / ".git").mkdir()
        (self.proj / ".git" / "config").write_text("WarningPushEvent\n", encoding="utf-8")

        java_dir = self.proj / "src" / "main" / "java" / "com" / "example"
        java_dir.mkdir(parents=True)
        (java_dir / "WarningService.java").write_text(
            "\n".join([
                "package com.example;",
                "",
                "/**",
                " * class FakeInComment { void nope() {} }",
                " */",
                "@Service",
                "public class WarningService {",
                '    private final String tag = "WarningPushEvent";',
                "",
                "    @Override",
                "    public void handleEvent(String id) {",
                "        if (id != null) {",
                "            // WarningPushEvent 中文注释",
                "            dispatchWarning(id);",
                "        }",
                "    }",
                "",
                "    private void dispatchWarning(String id) {",
                "        return;",
                "    }",
                "}",
            ]) + "\n",
            encoding="utf-8",
        )
        (self.proj / "worker.py").write_text(
            "\n".join([
                "class JobRunner:",
                "    async def run(self, item):",
                "        return 'WarningPushEvent'",
                "",
                "def helper():",
                "    return 42",
            ]) + "\n",
            encoding="utf-8",
        )
        (self.proj / "notes.md").write_text(
            "\n".join([
                "# Overview",
                "Intro text",
                "```bash",
                "# Not a heading",
                "```",
                "## Details",
                "More text",
            ]) + "\n",
            encoding="utf-8",
        )
        (self.proj / "config.json").write_text(
            '{\n  "service": {\n    "port": 8080\n  },\n  "enabled": true\n}\n',
            encoding="utf-8",
        )
        self.projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

    def test_find_rg_respects_disable_flag(self):
        with patch.dict(os.environ, {"GEMINI_BRIDGE_RG_BIN": "off"}):
            self.assertIsNone(find_rg())
        with patch.dict(os.environ, {"GEMINI_BRIDGE_RG_BIN": "0"}):
            self.assertIsNone(find_rg())

    def test_search_parity_between_rg_and_python_fallback(self):
        rg_path = find_rg()
        if not rg_path:
            # Check explicit known local path or skip rg parity if not installed in CI
            local_rg = Path.home() / ".cache/opencode/bin/rg.exe"
            if local_rg.is_file():
                rg_path = str(local_rg)
        if not rg_path:
            self.skipTest("ripgrep binary not installed")

        cases = [
            dict(mode="text", query="WarningPushEvent", under=".", glob="*", case_sensitive=False, include_ignored=False, offset=0, limit=20, regex=False, group_by_file=False),
            dict(mode="text", query="WarningPushEvent", under=".", glob="*", case_sensitive=False, include_ignored=False, offset=0, limit=20, regex=False, group_by_file=True),
            dict(mode="text", query="WarningPushEvent", under=".", glob="*", case_sensitive=False, include_ignored=True, offset=0, limit=20, regex=False, group_by_file=False),
            dict(mode="text", query="dispatch.*\\(", under="src", glob="*.java", case_sensitive=True, include_ignored=False, offset=0, limit=20, regex=True, group_by_file=False),
            dict(mode="text", query="中文注释", under=".", glob="*.java", case_sensitive=True, include_ignored=False, offset=0, limit=20, regex=False, group_by_file=False),
            dict(mode="name", query="Warning", under=".", glob="*", case_sensitive=False, include_ignored=False, offset=0, limit=20, regex=False, group_by_file=False),
            dict(mode="name", query="secret", under=".", glob="*", case_sensitive=False, include_ignored=True, offset=0, limit=20, regex=False, group_by_file=False),
        ]

        for kwargs in cases:
            with patch.dict(os.environ, {"GEMINI_BRIDGE_RG_BIN": rg_path}):
                rg_res = search(self.projects, None, None, **kwargs)
            with patch.dict(os.environ, {"GEMINI_BRIDGE_RG_BIN": "off"}):
                py_res = search(self.projects, None, None, **kwargs)
            if kwargs["include_ignored"]:
                key = lambda m: (m["path"], m.get("line", 0), m.get("column", 0))
                self.assertEqual(sorted(rg_res["matches"], key=key), sorted(py_res["matches"], key=key), f"Mismatch for {kwargs}")
            else:
                self.assertEqual(rg_res["matches"], py_res["matches"], f"Mismatch for {kwargs}")
            self.assertEqual(rg_res["next_offset"], py_res["next_offset"], f"Pagination mismatch for {kwargs}")
            for hit in rg_res["matches"]:
                self.assertFalse(hit["path"].startswith(".git"), hit)

    def test_search_rejects_redos_and_falls_back_on_lookbehind(self):
        with self.assertRaises(ValueError):
            search(self.projects, None, None, "text", "(a+)+", ".", "*", False, False, 0, 10, regex=True)

        # Lookbehind is supported by Python `re` but not default Rust regex in `rg`; must transparently fall back.
        res = search(
            self.projects, None, None, "text", r"(?<=return )42", ".", "*.py", True, False, 0, 10, regex=True
        )
        self.assertEqual(len(res["matches"]), 1)
        self.assertEqual(res["matches"][0]["path"], "worker.py")

    def test_extract_outline_java_python_markdown_json(self):
        java_path = self.proj / "src" / "main" / "java" / "com" / "example" / "WarningService.java"
        lang, total, syms, trunc = extract_outline(java_path, java_path.read_text(encoding="utf-8"))
        self.assertEqual(lang, "java")
        self.assertFalse(trunc)
        names = [(s["kind"], s["name"], s["parent"]) for s in syms]
        self.assertIn(("class", "WarningService", None), names)
        self.assertIn(("method", "handleEvent", "WarningService"), names)
        self.assertIn(("method", "dispatchWarning", "WarningService"), names)
        self.assertFalse(any(s["name"] in ("FakeInComment", "nope", "if") for s in syms), syms)

        py_path = self.proj / "worker.py"
        lang, _, py_syms, _ = extract_outline(py_path, py_path.read_text(encoding="utf-8"))
        self.assertEqual(lang, "python")
        self.assertEqual(
            [(s["kind"], s["name"], s["parent"], s["start_line"], s["end_line"]) for s in py_syms],
            [
                ("class", "JobRunner", None, 1, 3),
                ("async_method", "run", "JobRunner", 2, 3),
                ("function", "helper", None, 5, 6),
            ],
        )

        md_path = self.proj / "notes.md"
        lang, _, md_syms, _ = extract_outline(md_path, md_path.read_text(encoding="utf-8"))
        self.assertEqual(lang, "markdown")
        self.assertEqual([(s["kind"], s["name"]) for s in md_syms], [("h1", "Overview"), ("h2", "Details")])

        json_path = self.proj / "config.json"
        lang, _, json_syms, _ = extract_outline(json_path, json_path.read_text(encoding="utf-8"))
        self.assertEqual(lang, "json")
        self.assertEqual([s["name"] for s in json_syms], ["service", "enabled"])

    def test_outline_files_isolates_missing_or_git_paths(self):
        out = outline_files(self.projects, ["worker.py", ".git/config", "missing.py"])
        self.assertEqual(len(out["results"]), 3)
        self.assertTrue(out["results"][0]["ok"])
        self.assertFalse(out["results"][1]["ok"])
        self.assertFalse(out["results"][2]["ok"])

    def test_mcp_batch_search_and_file_outline_enforce_permissions(self):
        origin = "https://search-outline.example"
        owner = OwnerAuth(self.state / "owner.sqlite3", origin, "fixture")
        with owner.tx() as db:
            tok = owner.issue(db, "test-client")
        cid = owner.connection_id(digest(tok.refresh_token))
        app = build_app(self.state, 48791, origin, nonce="nonce-so", plugins=[])

        def native(op, **fields):
            with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                reply = dispatch({"v": 1, "op": op, **fields}, self.state)
            self.assertTrue(reply["ok"], reply)
            return reply["data"]

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                async def call_tool(name, **arguments):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    })
                    self.assertEqual(resp.status_code, 200)
                    return resp.json()["result"]

                # Default read=deny must block both batch_search and file_outline
                denied_batch = await call_tool("batch_search", queries=[{"query": "WarningPushEvent"}])
                self.assertTrue(denied_batch["isError"])
                denied_outline = await call_tool("file_outline", paths=["worker.py"])
                self.assertTrue(denied_outline["isError"])

                # Grant read=allow
                native("policy.save", projectId="demo", revision=0, policy={
                    "connectionId": cid,
                    "read": "allow",
                    "write": "ask",
                    "delete": "deny",
                    "command": "ask",
                    "push": "deny",
                    "power": "deny",
                    "tasks": {},
                    "plugins": {},
                })

                res_batch = await call_tool("batch_search", queries=[
                    {"query": "WarningPushEvent", "mode": "text"},
                    {"query": "(a+)+", "mode": "text", "regex": True},
                ])
                self.assertFalse(res_batch["isError"], res_batch)
                batch_data = res_batch.get("structuredContent") or json.loads(res_batch["content"][0]["text"])
                self.assertTrue(batch_data["results"][0]["ok"])
                self.assertGreaterEqual(len(batch_data["results"][0]["matches"]), 1)
                self.assertFalse(batch_data["results"][1]["ok"])

                res_outline = await call_tool("file_outline", paths=[
                    "src/main/java/com/example/WarningService.java",
                    "worker.py",
                ])
                self.assertFalse(res_outline["isError"], res_outline)
                outline_data = res_outline.get("structuredContent") or json.loads(res_outline["content"][0]["text"])
                self.assertTrue(all(item["ok"] for item in outline_data["results"]))
                self.assertEqual(outline_data["results"][0]["language"], "java")
                self.assertEqual(outline_data["results"][1]["language"], "python")

        asyncio.run(exercise())

    def test_rg_timeout_raises_without_python_fallback(self):
        class _SlowRgProc:
            def __init__(self):
                self._stopped = threading.Event()
                self.stderr = io.BytesIO(b"")
                self.stdout = self._iter_lines()

            def _iter_lines(self):
                self._stopped.wait(timeout=2.0)
                if False:
                    yield b""

            def poll(self):
                return -15 if self._stopped.is_set() else None

            def terminate(self):
                self._stopped.set()

            def kill(self):
                self._stopped.set()

            def wait(self, timeout=None):
                self._stopped.wait(timeout=timeout or 2.0)
                return -15

        for mode in ("text", "name"):
            with (
                patch("gemini_bridge.project_tree.find_rg", return_value="rg"),
                patch("gemini_bridge.project_tree.subprocess.Popen", side_effect=lambda *a, **kw: _SlowRgProc()),
                patch("gemini_bridge.project_tree.files_under") as mock_files_under,
            ):
                with self.assertRaisesRegex(ValueError, "timed out"):
                    search(
                        self.projects, None, None, mode, "WarningPushEvent", ".", "*",
                        False, False, 0, 10, regex=False, timeout_seconds=0.05,
                    )
                mock_files_under.assert_not_called()

    def test_python_fallback_non_regex_respects_timeout(self):
        def _slow_walk(*args, **kwargs):
            for _ in range(5):
                time.sleep(0.03)
                yield (str(self.proj), [], ["worker.py"])

        for mode in ("text", "name"):
            with (
                patch("gemini_bridge.project_tree.find_rg", return_value=None),
                patch("gemini_bridge.project_tree.git", side_effect=FileNotFoundError("no git")),
                patch("gemini_bridge.project_tree.os.walk", side_effect=_slow_walk),
            ):
                with self.assertRaisesRegex(ValueError, "timed out"):
                    search(
                        self.projects, None, None, mode, "WarningPushEvent", ".", "*",
                        False, True, 0, 10, regex=False, timeout_seconds=0.02,
                    )

    def test_batch_search_isolates_timed_out_subquery(self):
        origin = "https://batch-timeout.example"
        owner = OwnerAuth(self.state / "owner.sqlite3", origin, "fixture")
        with owner.tx() as db:
            tok = owner.issue(db, "test-client")
        cid = owner.connection_id(digest(tok.refresh_token))
        app = build_app(self.state, 48792, origin, nonce="nonce-bt", plugins=[])

        with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
            reply = dispatch({
                "v": 1,
                "op": "policy.save",
                "projectId": "demo",
                "revision": 0,
                "policy": {
                    "connectionId": cid,
                    "read": "allow",
                    "write": "deny",
                    "delete": "deny",
                    "command": "deny",
                    "push": "deny",
                    "power": "deny",
                    "tasks": {},
                    "plugins": {},
                },
            }, self.state)
        self.assertTrue(reply["ok"], reply)

        from gemini_bridge import project_tree

        orig_search = project_tree.search

        def _selective_search(*args, **kwargs):
            query_val = args[4] if len(args) > 4 else kwargs.get("query")
            if query_val == "SLOW_QUERY":
                raise ValueError("Search timed out; narrow the under path, glob, or query.")
            return orig_search(*args, **kwargs)

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                with patch("gemini_bridge.project_tree.search", side_effect=_selective_search):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "batch_search",
                            "arguments": {
                                "queries": [
                                    {"query": "WarningPushEvent", "mode": "text"},
                                    {"query": "SLOW_QUERY", "mode": "text"},
                                ],
                            },
                        },
                    })
                self.assertEqual(resp.status_code, 200)
                res = resp.json()["result"]
                self.assertFalse(res["isError"], res)
                data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
                self.assertTrue(data["results"][0]["ok"])
                self.assertGreaterEqual(len(data["results"][0]["matches"]), 1)
                self.assertFalse(data["results"][1]["ok"])
                self.assertIn("timed out", data["results"][1]["error"])

        asyncio.run(exercise())

    def test_multirepo_parent_checkouts_and_nested_git_read(self):
        git_bin = shutil.which("git")
        if not git_bin:
            self.skipTest("git binary not installed")

        with tempfile.TemporaryDirectory() as tmp_state_dir, tempfile.TemporaryDirectory(dir=self.repo_root) as tmp_ws_dir:
            state = Path(tmp_state_dir)
            ws = Path(tmp_ws_dir) / "workspace"
            ws.mkdir()
            (ws / "docs").mkdir()
            (ws / "docs" / "readme.md").write_text("# Docs\n", encoding="utf-8")
            subrepo = ws / "subrepo"
            subrepo.mkdir()
            subprocess.run([git_bin, "init", "-q", str(subrepo)], check=True)
            (subrepo / "hello.txt").write_text("hi\n", encoding="utf-8")

            save_ui_lang_pref(state, "zh-CN")
            (state / "projects.json").write_text(
                json.dumps({
                    "default": "ws",
                    "projects": {"ws": {"root": str(ws), "tasks": {}, "instructions": []}},
                }),
                encoding="utf-8",
            )
            projects = Projects(state / "projects.json", None if os.name == "nt" else Path("/"), state)
            self.assertEqual(projects.checkouts(ws), {})

            origin = "https://multirepo.example"
            owner = OwnerAuth(state / "owner.sqlite3", origin, "fixture")
            with owner.tx() as db:
                tok = owner.issue(db, "test-client")
            cid = owner.connection_id(digest(tok.refresh_token))
            app = build_app(state, 48793, origin, nonce="nonce-mr", plugins=[])

            with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                reply = dispatch({
                    "v": 1,
                    "op": "policy.save",
                    "projectId": "ws",
                    "revision": 0,
                    "policy": {
                        "connectionId": cid,
                        "read": "allow",
                        "write": "deny",
                        "delete": "deny",
                        "command": "deny",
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
                    headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
                ) as client:
                    resp_ok = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "git_read", "arguments": {"repo_path": "subrepo", "action": "status"}},
                    })
                    self.assertEqual(resp_ok.status_code, 200)
                    res_ok = resp_ok.json()["result"]
                    self.assertFalse(res_ok["isError"], res_ok)
                    ok_data = res_ok.get("structuredContent") or json.loads(res_ok["content"][0]["text"])
                    self.assertEqual(ok_data["exit_code"], 0)
                    self.assertIn("hello.txt", ok_data["stdout"])

                    resp_deny = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "git_read", "arguments": {"repo_path": "docs", "action": "status"}},
                    })
                    self.assertEqual(resp_deny.status_code, 200)
                    res_deny = resp_deny.json()["result"]
                    self.assertTrue(res_deny["isError"], res_deny)

            asyncio.run(exercise())

    def test_rg_skips_default_heavy_dirs_unless_ignored_or_explicit(self):
        if not find_rg():
            self.skipTest("ripgrep binary not available")

        for rel in (
            "node_modules/pkg/index.js",
            "target/classes/Gen.java",
            ".idea/misc.xml",
            "src/App.java",
        ):
            target = self.proj / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("const TargetMarkerToken = 1;\n", encoding="utf-8")

        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

        default_res = search(projects, None, None, "text", "TargetMarkerToken", ".", "*", False, False, 0, 50)
        self.assertEqual([m["path"] for m in default_res["matches"]], ["src/App.java"])

        explicit_res = search(projects, None, None, "text", "TargetMarkerToken", "target", "*", False, False, 0, 50)
        self.assertEqual([m["path"] for m in explicit_res["matches"]], ["target/classes/Gen.java"])

        ignored_res = search(projects, None, None, "text", "TargetMarkerToken", ".", "*", False, True, 0, 50)
        self.assertEqual(
            {m["path"] for m in ignored_res["matches"]},
            {"node_modules/pkg/index.js", "target/classes/Gen.java", ".idea/misc.xml", "src/App.java"},
        )

    def test_batch_search_merges_same_scope_text_queries_into_single_rg(self):
        if not find_rg():
            self.skipTest("ripgrep binary not available")

        (self.proj / "AuthDemo.java").write_text(
            "before line\npublic class SecurityAuthControl {\n  void check() { AlphaToken(); BetaToken(); }\n}\nafter line\n",
            encoding="utf-8",
        )
        origin = "https://batch-merge.example"
        owner = OwnerAuth(self.state / "owner.sqlite3", origin, "fixture")
        with owner.tx() as db:
            tok = owner.issue(db, "test-client")
        cid = owner.connection_id(digest(tok.refresh_token))
        app = build_app(self.state, 48794, origin, nonce="nonce-bm", plugins=[])

        with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
            reply = dispatch({
                "v": 1,
                "op": "policy.save",
                "projectId": "demo",
                "revision": 0,
                "policy": {
                    "connectionId": cid,
                    "read": "allow",
                    "write": "deny",
                    "delete": "deny",
                    "command": "deny",
                    "push": "deny",
                    "power": "deny",
                    "tasks": {},
                    "plugins": {},
                },
            }, self.state)
        self.assertTrue(reply["ok"], reply)

        orig_popen = subprocess.Popen
        spawn_cmds: list[list[str]] = []

        def _counting_popen(cmd, *args, **kwargs):
            if cmd and os.path.basename(str(cmd[0])).casefold().startswith("rg"):
                spawn_cmds.append(list(cmd))
            return orig_popen(cmd, *args, **kwargs)

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                with patch("gemini_bridge.project_tree.subprocess.Popen", side_effect=_counting_popen):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "batch_search",
                            "arguments": {
                                "queries": [
                                    {"query": "SecurityAuth", "mode": "text"},
                                    {"query": "SecurityAuthControl", "mode": "text"},
                                    {"query": "AlphaToken", "mode": "text", "group_by_file": False, "context_lines": 1},
                                    {"query": "BetaToken", "mode": "text", "group_by_file": False},
                                ],
                            },
                        },
                    })
                self.assertEqual(resp.status_code, 200)
                res = resp.json()["result"]
                self.assertFalse(res["isError"], res)
                data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
                self.assertEqual(len(spawn_cmds), 1)
                self.assertTrue(all(r["ok"] for r in data["results"]), data)
                self.assertEqual(data["results"][0]["matches"][0]["path"], "AuthDemo.java")
                self.assertEqual(data["results"][1]["matches"][0]["path"], "AuthDemo.java")
                alpha_hit = data["results"][2]["matches"][0]
                self.assertEqual(alpha_hit["path"], "AuthDemo.java")
                self.assertEqual(alpha_hit["before"], ["public class SecurityAuthControl {"])
                self.assertEqual(alpha_hit["after"], ["}"])
                self.assertEqual(data["results"][3]["matches"][0]["path"], "AuthDemo.java")

        asyncio.run(exercise())

    def test_batch_search_respects_total_timeout_budget(self):
        origin = "https://batch-budget.example"
        owner = OwnerAuth(self.state / "owner.sqlite3", origin, "fixture")
        with owner.tx() as db:
            tok = owner.issue(db, "test-client")
        cid = owner.connection_id(digest(tok.refresh_token))
        app = build_app(self.state, 48795, origin, nonce="nonce-bb", plugins=[])

        with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
            reply = dispatch({
                "v": 1,
                "op": "policy.save",
                "projectId": "demo",
                "revision": 0,
                "policy": {
                    "connectionId": cid,
                    "read": "allow",
                    "write": "deny",
                    "delete": "deny",
                    "command": "deny",
                    "push": "deny",
                    "power": "deny",
                    "tasks": {},
                    "plugins": {},
                },
            }, self.state)
        self.assertTrue(reply["ok"], reply)

        from gemini_bridge import project_tree

        called: list[str] = []

        def _slow_search(*args, **kwargs):
            q = args[4] if len(args) > 4 else kwargs.get("query")
            called.append(q)
            time.sleep(0.35)
            return {"matches": [], "next_offset": None}

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                with (
                    patch.object(project_tree, "BATCH_CONCURRENCY", 2),
                    patch.object(project_tree, "BATCH_TOTAL_TIMEOUT", 0.7),
                    patch("gemini_bridge.project_tree.search", side_effect=_slow_search),
                ):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "batch_search",
                            "arguments": {
                                "queries": [
                                    {"query": "Q1", "mode": "text"},
                                    {"query": "Q2", "mode": "text"},
                                    {"query": "Q3", "mode": "text"},
                                ],
                            },
                        },
                    })
                self.assertEqual(resp.status_code, 200)
                res = resp.json()["result"]
                self.assertFalse(res["isError"], res)
                data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
                self.assertEqual(len(called), 2)
                self.assertTrue(data["results"][0]["ok"])
                self.assertTrue(data["results"][1]["ok"])
                self.assertFalse(data["results"][2]["ok"])
                self.assertIn("Batch search timed out", data["results"][2]["error"])

        asyncio.run(exercise())

    def test_rg_text_mode_skips_binary_and_minified_exts_unless_explicit(self):
        if not find_rg():
            self.skipTest("ripgrep binary not available")

        (self.proj / "photo.png").write_text("MarkerExtToken\n", encoding="utf-8")
        (self.proj / "bundle.min.js").write_text("MarkerExtToken\n", encoding="utf-8")
        (self.proj / "App.java").write_text("MarkerExtToken\n", encoding="utf-8")

        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

        text_default = search(projects, None, None, "text", "MarkerExtToken", ".", "*", False, False, 0, 20)
        self.assertEqual([m["path"] for m in text_default["matches"]], ["App.java"])

        text_min_glob = search(projects, None, None, "text", "MarkerExtToken", ".", "*.min.js", False, False, 0, 20)
        self.assertEqual([m["path"] for m in text_min_glob["matches"]], ["bundle.min.js"])

        text_ignored = search(projects, None, None, "text", "MarkerExtToken", ".", "*", False, True, 0, 20)
        self.assertEqual({m["path"] for m in text_ignored["matches"]}, {"App.java", "bundle.min.js", "photo.png"})

        name_default = search(projects, None, None, "name", "photo", ".", "*", False, False, 0, 20)
        self.assertEqual([m["path"] for m in name_default["matches"]], ["photo.png"])

    def test_batch_search_merges_name_queries_and_uses_single_rg_threads(self):
        if not find_rg():
            self.skipTest("ripgrep binary not available")

        from gemini_bridge import project_tree

        (self.proj / "StudentServiceImpl.java").write_text("class S {}\n", encoding="utf-8")
        (self.proj / "SysBaseApiImpl.java").write_text("class B {}\n", encoding="utf-8")
        (self.proj / "FileController.java").write_text("class F {}\n", encoding="utf-8")

        origin = "https://batch-name-merge.example"
        owner = OwnerAuth(self.state / "owner.sqlite3", origin, "fixture")
        with owner.tx() as db:
            tok = owner.issue(db, "test-client")
        cid = owner.connection_id(digest(tok.refresh_token))
        app = build_app(self.state, 48796, origin, nonce="nonce-bnm", plugins=[])

        with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
            reply = dispatch({
                "v": 1,
                "op": "policy.save",
                "projectId": "demo",
                "revision": 0,
                "policy": {
                    "connectionId": cid,
                    "read": "allow",
                    "write": "deny",
                    "delete": "deny",
                    "command": "deny",
                    "push": "deny",
                    "power": "deny",
                    "tasks": {},
                    "plugins": {},
                },
            }, self.state)
        self.assertTrue(reply["ok"], reply)

        orig_popen = subprocess.Popen
        rg_cmds: list[list[str]] = []

        def _counting_popen(cmd, *args, **kwargs):
            if cmd and os.path.basename(str(cmd[0])).casefold().startswith("rg"):
                rg_cmds.append(list(cmd))
            return orig_popen(cmd, *args, **kwargs)

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=origin,
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                with patch("gemini_bridge.project_tree.subprocess.Popen", side_effect=_counting_popen):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "batch_search",
                            "arguments": {
                                "queries": [
                                    {"query": "StudentServiceImpl", "mode": "name"},
                                    {"query": "SysBaseApiImpl", "mode": "name"},
                                    {"query": "FileController", "mode": "name"},
                                ],
                            },
                        },
                    })
                self.assertEqual(resp.status_code, 200)
                res = resp.json()["result"]
                self.assertFalse(res["isError"], res)
                data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
                self.assertEqual(len(rg_cmds), 1)
                idx = rg_cmds[0].index("--threads")
                self.assertEqual(rg_cmds[0][idx + 1], str(project_tree.BATCH_SINGLE_RG_THREADS))
                self.assertEqual([r["matches"][0]["path"] for r in data["results"]], [
                    "StudentServiceImpl.java",
                    "SysBaseApiImpl.java",
                    "FileController.java",
                ])

        asyncio.run(exercise())

    def test_batch_search_preserves_partial_matches_on_timeout(self):
        from gemini_bridge import project_tree

        (self.proj / "PartialHit.java").write_text("FOUND_PARTIAL\n", encoding="utf-8")
        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

        match_line = (json.dumps({
            "type": "match",
            "data": {
                "path": {"text": "PartialHit.java"},
                "lines": {"text": "FOUND_PARTIAL\n"},
                "line_number": 1,
                "submatches": [{"match": {"text": "FOUND_PARTIAL"}, "start": 0, "end": 13}],
            },
        }) + "\n").encode("utf-8")

        class _SlowPipe:
            def __init__(self):
                self._read = False
                self.closed = False

            def __iter__(self):
                yield match_line
                deadline = time.monotonic() + 0.6
                while not self.closed and time.monotonic() < deadline:
                    time.sleep(0.02)

            def close(self):
                self.closed = True

        class _SlowRgProc:
            def __init__(self, *args, **kwargs):
                self.stdout = _SlowPipe()
                self.stderr = io.BytesIO(b"")
                self._rc = None

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                self._rc = 1
                return 1

            def terminate(self):
                self._rc = 1
                self.stdout.close()

            def kill(self):
                self.terminate()

        items = [
            (0, project_tree.SearchQuery(query="FOUND_PARTIAL", mode="text")),
            (1, project_tree.SearchQuery(query="NEVER_FOUND", mode="text")),
        ]
        with patch("gemini_bridge.project_tree.subprocess.Popen", side_effect=_SlowRgProc):
            res = project_tree._batch_search_text_with_rg(
                "rg",
                projects,
                self.proj,
                self.proj,
                items,
                "*",
                False,
                False,
                timeout_seconds=0.12,
                rg_threads=4,
            )

        self.assertTrue(res[0]["ok"])
        self.assertTrue(res[0].get("partial"))
        self.assertEqual([m["path"] for m in res[0]["matches"]], ["PartialHit.java"])
        self.assertFalse(res[1]["ok"])
        self.assertIn("timed out", res[1]["error"])


if __name__ == "__main__":
    unittest.main()
