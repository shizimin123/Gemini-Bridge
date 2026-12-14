import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile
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


if __name__ == "__main__":
    unittest.main()
