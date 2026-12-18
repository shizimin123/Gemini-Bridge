import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from gemini_bridge.command_runtime import CommandJobs, Job, LOG_LIMIT
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.native_host import dispatch
from gemini_bridge.owner_auth import OwnerAuth, digest
from gemini_bridge.project_registry import (
    INSTRUCTION_FILE_MAX_BYTES,
    INSTRUCTION_TOTAL_MAX_BYTES,
    Projects,
)
from gemini_bridge.project_tree import find_rg, search
from gemini_bridge.service import build_app


class _DummyProc:
    def __init__(self, returncode: int | None):
        self.returncode = returncode


class MediumProjectUXTests(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[2]
        self._tmp_state = tempfile.TemporaryDirectory()
        self._tmp_proj = tempfile.TemporaryDirectory(dir=self.repo_root)
        self.addCleanup(self._tmp_state.cleanup)
        self.addCleanup(self._tmp_proj.cleanup)

        self.state = Path(self._tmp_state.name)
        self.ws_root = Path(self._tmp_proj.name)
        save_ui_lang_pref(self.state, "zh-CN")

    def _init_project_env(self, projects_map: dict, default_name: str, *, origin: str, port: int):
        (self.state / "projects.json").write_text(
            json.dumps({"default": default_name, "projects": projects_map}),
            encoding="utf-8",
        )
        owner = OwnerAuth(self.state / "owner.sqlite3", origin, "fixture")
        with owner.tx() as db:
            tok = owner.issue(db, "test-client")
        cid = owner.connection_id(digest(tok.refresh_token))
        self._last_cid = cid
        app = build_app(self.state, port, origin, nonce="nonce-ux", plugins=[])

        def allow_project(proj_name: str):
            with patch("gemini_bridge.native_host.health", return_value=(origin, {})):
                reply = dispatch({
                    "v": 1,
                    "op": "policy.save",
                    "projectId": proj_name,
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

        for name in projects_map:
            allow_project(name)
        return tok, app

    def test_file_access_scope_runtime_instructions_multiproject_and_subrepos(self):
        git_bin = shutil.which("git")
        alpha = self.ws_root / "alpha"
        beta = self.ws_root / "beta"
        alpha.mkdir()
        beta.mkdir()

        # alpha: multi-repo parent dir with AGENTS.md + ignored CLAUDE.md/GEMINI.md + subrepo
        (alpha / "AGENTS.md").write_text("# Alpha Rules\nUse Maven with JDK 8.\n", encoding="utf-8")
        (alpha / "CLAUDE.md").write_text("Should not auto load CLAUDE\n", encoding="utf-8")
        (alpha / "GEMINI.md").write_text("Should not auto load GEMINI\n", encoding="utf-8")
        subrepo = alpha / "sub-service"
        subrepo.mkdir()
        if git_bin:
            subprocess.run([git_bin, "init", "-q", str(subrepo)], check=True)
            subprocess.run([git_bin, "-C", str(subrepo), "checkout", "-q", "-b", "feature-x"], check=True)

        # beta: single-repo project with AGENT.md > 16 KiB + configured extra > 24 KiB total
        if git_bin:
            subprocess.run([git_bin, "init", "-q", str(beta)], check=True)
        big_text = "A" * (INSTRUCTION_FILE_MAX_BYTES + 500)
        (beta / "AGENT.md").write_text(big_text, encoding="utf-8")
        (beta / "docs").mkdir()
        (beta / "docs" / "extra.md").write_text("E" * 12000, encoding="utf-8")

        # gamma: single file > 16 KiB alone triggers INSTRUCTION_FILE_MAX_BYTES (16384)
        gamma = self.ws_root / "gamma"
        gamma.mkdir()
        (gamma / "AGENTS.md").write_text("G" * (INSTRUCTION_FILE_MAX_BYTES + 500), encoding="utf-8")

        tok, app = self._init_project_env(
            {
                "alpha": {"root": str(alpha), "tasks": {}, "instructions": []},
                "beta": {"root": str(beta), "tasks": {}, "instructions": ["docs/extra.md"]},
                "gamma": {"root": str(gamma), "tasks": {}, "instructions": []},
            },
            "alpha",
            origin="https://ux-scope.example",
            port=48794,
        )

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://ux-scope.example",
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                async def scope_for(proj_name: str) -> dict:
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "file_access_scope", "arguments": {"project": proj_name}},
                    })
                    self.assertEqual(resp.status_code, 200)
                    res = resp.json()["result"]
                    self.assertFalse(res["isError"], res)
                    return res.get("structuredContent") or json.loads(res["content"][0]["text"])

                alpha_data = await scope_for("alpha")
                self.assertIn("runtime", alpha_data)
                self.assertTrue(alpha_data["runtime"]["platform"])
                self.assertTrue(alpha_data["runtime"]["shell"])
                self.assertTrue(alpha_data["runtime"]["shell_hint"])

                alpha_inst = alpha_data["instruction_contents"]
                self.assertEqual([item["path"] for item in alpha_inst], ["AGENTS.md"])
                self.assertIn("Alpha Rules", alpha_inst[0]["text"])
                self.assertFalse(alpha_inst[0]["truncated"])
                if git_bin:
                    self.assertEqual(alpha_data["subrepos"], [{"path": "sub-service", "branch": "feature-x"}])

                beta_data = await scope_for("beta")
                self.assertEqual(beta_data["subrepos"], [])
                beta_inst = {item["path"]: item for item in beta_data["instruction_contents"]}
                self.assertNotIn("AGENTS.md", beta_inst)
                self.assertIn("docs/extra.md", beta_inst)
                self.assertIn("AGENT.md", beta_inst)
                self.assertTrue(beta_inst["AGENT.md"]["truncated"])
                self.assertEqual(len(beta_inst["AGENT.md"]["text"].encode("utf-8")), INSTRUCTION_TOTAL_MAX_BYTES - 12000)
                total_bytes = sum(len(item["text"].encode("utf-8")) for item in beta_data["instruction_contents"])
                self.assertLessEqual(total_bytes, INSTRUCTION_TOTAL_MAX_BYTES)

                gamma_data = await scope_for("gamma")
                gamma_inst = gamma_data["instruction_contents"]
                self.assertEqual([item["path"] for item in gamma_inst], ["AGENTS.md"])
                self.assertTrue(gamma_inst[0]["truncated"])
                self.assertEqual(len(gamma_inst[0]["text"].encode("utf-8")), INSTRUCTION_FILE_MAX_BYTES)

        asyncio.run(exercise())

    def test_symlink_agents_md_is_ignored(self):
        proj = self.ws_root / "symproj"
        outside = self.ws_root / "outside_secret.md"
        proj.mkdir()
        outside.write_text("SECRET_OUTSIDE", encoding="utf-8")
        (self.state / "projects.json").write_text(
            json.dumps({"default": "sym", "projects": {"sym": {"root": str(proj), "tasks": {}, "instructions": []}}}),
            encoding="utf-8",
        )
        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

        link_path = proj / "AGENTS.md"
        created_real_symlink = False
        try:
            os.symlink(outside, link_path)
            created_real_symlink = True
        except OSError:
            link_path.write_text("NORMAL", encoding="utf-8")

        if created_real_symlink:
            desc = projects.describe()
            self.assertEqual(desc["instruction_contents"], [])
        else:
            orig = Projects._is_ordinary_non_symlink
            with patch.object(Projects, "_is_ordinary_non_symlink", side_effect=lambda p, **kw: False if p.name == "AGENTS.md" else orig(p, **kw)):
                desc = projects.describe()
                self.assertEqual(desc["instruction_contents"], [])

    def test_single_file_under_and_context_lines_parity(self):
        proj = self.ws_root / "searchproj"
        proj.mkdir()
        (proj / ".git").mkdir()
        (proj / ".git" / "config").write_text("WarningToken\n", encoding="utf-8")
        sample = proj / "Service.java"
        sample.write_text(
            "\n".join([
                "WarningToken line1",
                "line2",
                "line3",
                "WarningToken line4",
                "line5",
                "WarningToken line6",
            ]) + "\n",
            encoding="utf-8",
        )
        (proj / "other.py").write_text("pass\n", encoding="utf-8")
        (self.state / "projects.json").write_text(
            json.dumps({"default": "sp", "projects": {"sp": {"root": str(proj), "tasks": {}, "instructions": []}}}),
            encoding="utf-8",
        )
        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

        # Single-file text + glob + group_by_file + name + .git rejection
        text_res = search(projects, None, None, "text", "WarningToken", "Service.java", "*", False, False, 0, 10, context_lines=1)
        self.assertEqual([m["line"] for m in text_res["matches"]], [1, 4, 6])
        self.assertEqual(text_res["matches"][0]["before"], [])
        self.assertEqual(text_res["matches"][0]["after"], ["line2"])
        self.assertEqual(text_res["matches"][1]["before"], ["line3"])
        self.assertEqual(text_res["matches"][1]["after"], ["line5"])
        self.assertEqual(text_res["matches"][2]["before"], ["line5"])
        self.assertEqual(text_res["matches"][2]["after"], [])

        no_ctx = search(projects, None, None, "text", "WarningToken", "Service.java", "*", False, False, 0, 10, context_lines=0)
        self.assertNotIn("before", no_ctx["matches"][0])
        self.assertNotIn("after", no_ctx["matches"][0])

        grouped = search(projects, None, None, "text", "WarningToken", "Service.java", "*", False, False, 0, 10, group_by_file=True, context_lines=2)
        self.assertEqual(grouped["matches"][0]["match_count"], 3)
        self.assertNotIn("before", grouped["matches"][0])

        mismatch_glob = search(projects, None, None, "text", "WarningToken", "Service.java", "*.py", False, False, 0, 10)
        self.assertEqual(mismatch_glob["matches"], [])

        name_single = search(projects, None, None, "name", "Service", "Service.java", "*", False, False, 0, 10)
        self.assertEqual(name_single["matches"], [{"path": "Service.java"}])

        with self.assertRaises(PermissionError):
            search(projects, None, None, "text", "WarningToken", ".git/config", "*", False, False, 0, 10)

        # Context lines parity between rg (if available) and Python fallback on directory search
        rg_path = find_rg() or (
            str(Path.home() / ".cache/opencode/bin/rg.exe")
            if (Path.home() / ".cache/opencode/bin/rg.exe").is_file()
            else None
        )
        with patch.dict(os.environ, {"GEMINI_BRIDGE_RG_BIN": "off"}):
            py_dir = search(projects, None, None, "text", "WarningToken", ".", "*.java", False, False, 0, 10, context_lines=2)
        self.assertEqual(py_dir["matches"][1]["before"], ["line2", "line3"])
        self.assertEqual(py_dir["matches"][1]["after"], ["line5", "WarningToken line6"])
        if rg_path:
            with patch.dict(os.environ, {"GEMINI_BRIDGE_RG_BIN": rg_path}):
                rg_dir = search(projects, None, None, "text", "WarningToken", ".", "*.java", False, False, 0, 10, context_lines=2)
            self.assertEqual(rg_dir["matches"], py_dir["matches"])

    def test_command_status_highlights_head_errors_and_filter_pattern(self):
        proj = self.ws_root / "cmdproj"
        proj.mkdir()

        def make_job(job_id: str, exit_code: int, stdout_bytes: bytes, stderr_bytes: bytes = b"") -> Job:
            job = Job(job_id, "cid-1", "demo", proj, _DummyProc(exit_code), stdout=bytearray(stdout_bytes), stderr=bytearray(stderr_bytes))
            job.done.set()
            return job

        # Short failure should NOT invent redundant error_highlights when tail_bytes covers everything
        short_job = make_job("j-short", 1, b"[ERROR] Failed on line 3\n")
        short_res = short_job.result(tail_bytes=8000)
        self.assertIsNone(short_res.error_highlights)

        # Long (> 8 KB) failure should retain up to 256 KB buffer and auto-extract root-cause highlights
        early_head = b"[INFO] BUILD START HEADER\n"
        early_error = (
            b"[INFO] Compiling module A\n"
            b"[ERROR] src/main/java/Demo.java:[42,9] cannot find symbol\n"
            b"Caused by: java.lang.IllegalStateException: boom\n"
            b"src/app.ts(10,3): error TS2322: Type 'string' is not assignable to type 'number'.\n"
        )
        middle_noise = (b"[INFO] Running routine check ok\n" * 3500)  # > 100 KB, well inside 256 KB
        tail_noise = b"[INFO] Reactor Summary: skipped trailing noise\n" * 300
        full_stdout = (early_head + early_error + middle_noise + tail_noise)[-LOG_LIMIT:]

        long_job = make_job("j-long", 1, full_stdout, b"Traceback (most recent call last):\n  File 'a.py', line 1\nAssertionError: bad\n")
        self.assertGreater(len(long_job.stdout), 64_000)

        default_res = long_job.result(tail_bytes=8000)
        self.assertIsNotNone(default_res.error_highlights)
        self.assertIn("cannot find symbol", default_res.error_highlights)
        self.assertIn("AssertionError", default_res.error_highlights)
        self.assertLessEqual(len(default_res.error_highlights), 2100)

        head_res = long_job.result(tail_bytes=300, mode="head")
        self.assertTrue(head_res.stdout_tail.startswith("[INFO] BUILD START HEADER"))

        errors_res = long_job.result(tail_bytes=4000, mode="errors")
        self.assertIsNotNone(errors_res.error_highlights)
        self.assertIn("error TS2322", errors_res.error_highlights)

        filter_res = long_job.result(tail_bytes=4000, filter_pattern="TS2322")
        self.assertIsNotNone(filter_res.filtered_output)
        self.assertIn("error TS2322", filter_res.filtered_output)

        regex_res = long_job.result(tail_bytes=4000, filter_pattern=r"symbol|AssertionError", filter_regex=True)
        self.assertIn("cannot find symbol", regex_res.filtered_output)
        self.assertIn("AssertionError", regex_res.filtered_output)

        no_match_res = long_job.result(tail_bytes=4000, filter_pattern="NO_SUCH_TOKEN_XYZ")
        self.assertEqual(no_match_res.filtered_output, "")

        with self.assertRaisesRegex(ValueError, "nested quantifiers"):
            long_job.result(tail_bytes=4000, filter_pattern="(a+)+", filter_regex=True)

        # Verify MCP command_status tool exposes the new arguments cleanly
        captured_jobs: list[CommandJobs] = []
        orig_cmd_init = CommandJobs.__init__

        def _capture_jobs(inst, *args, **kwargs):
            orig_cmd_init(inst, *args, **kwargs)
            captured_jobs.append(inst)

        with patch.object(CommandJobs, "__init__", _capture_jobs):
            tok, app = self._init_project_env(
                {"cmdproj": {"root": str(proj), "tasks": {}, "instructions": []}},
                "cmdproj",
                origin="https://ux-cmd.example",
                port=48795,
            )

        # Inject our synthetic completed job into the live CommandJobs registry via Job lookup test
        jobs = CommandJobs()
        jobs.jobs[long_job.id] = long_job
        self.assertEqual(jobs.lookup(long_job.id, "cid-1").result(tail_bytes=4000, filter_pattern="TS2322").filtered_output, filter_res.filtered_output)

        # Verify MCP tool schemas & batch_search with single-file under + context_lines end-to-end
        (proj / "App.java").write_text("line1\nTargetCall();\nline3\n", encoding="utf-8")

        async def exercise_mcp():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://ux-cmd.example",
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                list_resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
                self.assertEqual(list_resp.status_code, 200)
                tools = {t["name"]: t for t in list_resp.json()["result"]["tools"]}
                cmd_props = tools["command_status"]["inputSchema"]["properties"]
                self.assertTrue({"mode", "filter_pattern", "filter_regex", "wait_seconds"} <= set(cmd_props))
                self.assertEqual(tools["run_command"]["inputSchema"]["properties"]["command"]["maxLength"], 16000)
                search_props = tools["search_files"]["inputSchema"]["properties"]
                self.assertIn("context_lines", search_props)

                live_jobs = captured_jobs[0]
                loop = asyncio.get_running_loop()
                fast_job = Job("wait-fast", self._last_cid, "cmdproj", proj, _DummyProc(0), stdout=bytearray(b"EARLY_DONE\n"))
                slow_job = Job("wait-slow", self._last_cid, "cmdproj", proj, _DummyProc(None), stdout=bytearray(b"STILL_GOING\n"))
                live_jobs.jobs[fast_job.id] = fast_job
                live_jobs.jobs[slow_job.id] = slow_job
                loop.call_later(0.15, fast_job.done.set)

                t0 = time.monotonic()
                fast_resp = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "command_status", "arguments": {"job_id": "wait-fast", "wait_seconds": 5}},
                })
                wait_elapsed = time.monotonic() - t0
                self.assertEqual(fast_resp.status_code, 200)
                fast_res = fast_resp.json()["result"]
                self.assertFalse(fast_res["isError"], fast_res)
                fast_data = fast_res.get("structuredContent") or json.loads(fast_res["content"][0]["text"])
                self.assertEqual(fast_data["state"], "succeeded")
                self.assertIn("EARLY_DONE", fast_data["stdout_tail"])
                self.assertLess(wait_elapsed, 2.0)

                slow_resp = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "command_status", "arguments": {"job_id": "wait-slow", "wait_seconds": 0.08}},
                })
                self.assertEqual(slow_resp.status_code, 200)
                slow_res = slow_resp.json()["result"]
                self.assertFalse(slow_res["isError"], slow_res)
                slow_data = slow_res.get("structuredContent") or json.loads(slow_res["content"][0]["text"])
                self.assertEqual(slow_data["state"], "running")

                batch_resp = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "batch_search",
                        "arguments": {
                            "queries": [
                                {"pattern": "TargetCall", "mode": "text", "under": "App.java", "group_by_file": False, "context_lines": 20},
                            ],
                        },
                    },
                })
                self.assertEqual(batch_resp.status_code, 200)
                res = batch_resp.json()["result"]
                self.assertFalse(res["isError"], res)
                data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
                hit = data["results"][0]["matches"][0]
                self.assertEqual(hit["before"], ["line1"])
                self.assertEqual(hit["after"], ["line3"])

                # search_files supports context_lines=20 and rejects >20
                ctx20 = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "search_files",
                        "arguments": {"query": "TargetCall", "mode": "text", "under": "App.java", "context_lines": 20},
                    },
                })
                self.assertEqual(ctx20.status_code, 200)
                self.assertFalse(ctx20.json()["result"]["isError"])

                ctx21 = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "search_files",
                        "arguments": {"query": "TargetCall", "mode": "text", "under": "App.java", "context_lines": 21},
                    },
                })
                self.assertTrue(ctx21.json()["result"]["isError"])

        asyncio.run(exercise_mcp())

    def test_discover_subrepos_reads_head_without_git_subprocess(self):
        parent = self.ws_root / "multirepo-fast"
        parent.mkdir()
        svc_a = parent / "svc-a"
        svc_b = parent / "svc-b"
        (svc_a / ".git").mkdir(parents=True)
        (svc_a / ".git" / "HEAD").write_text("ref: refs/heads/feat/demo\n", encoding="utf-8")
        (svc_b / ".git").mkdir(parents=True)
        (svc_b / ".git" / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")

        (self.state / "projects.json").write_text(
            json.dumps({"default": "mr", "projects": {"mr": {"root": str(parent), "tasks": {}, "instructions": []}}}),
            encoding="utf-8",
        )
        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)
        with patch("gemini_bridge.project_registry.git", side_effect=AssertionError("must not invoke git subprocess")):
            desc = projects.describe()
        self.assertEqual(
            desc["subrepos"],
            [
                {"path": "svc-a", "branch": "feat/demo"},
                {"path": "svc-b", "branch": "(detached)"},
            ],
        )

    def test_git_read_supports_log_filters_and_redundant_branches_flag(self):
        git_bin = shutil.which("git")
        if not git_bin:
            self.skipTest("git binary not installed")

        repo = self.ws_root / "gitfilter"
        repo.mkdir()
        subprocess.run([git_bin, "init", "-q", str(repo)], check=True)
        subprocess.run([git_bin, "-C", str(repo), "config", "user.name", "Tester"], check=True)
        subprocess.run([git_bin, "-C", str(repo), "config", "user.email", "tester@example.invalid"], check=True)
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run([git_bin, "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run([git_bin, "-C", str(repo), "commit", "-q", "-m", "feat: 防欺凌告警"], check=True)
        (repo / "b.txt").write_text("two\n", encoding="utf-8")
        subprocess.run([git_bin, "-C", str(repo), "add", "b.txt"], check=True)
        subprocess.run([git_bin, "-C", str(repo), "commit", "-q", "-m", "chore: normal update"], check=True)

        tok, app = self._init_project_env(
            {"gf": {"root": str(repo), "tasks": {}, "instructions": []}},
            "gf",
            origin="https://ux-git.example",
            port=48796,
        )

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://ux-git.example",
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                async def call_git_read(action: str, args: list[str]):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "git_read", "arguments": {"repo_path": ".", "action": action, "args": args}},
                    })
                    self.assertEqual(resp.status_code, 200)
                    return resp.json()["result"]

                grep_res = await call_git_read("log", ["--all", "--oneline", "--grep=防欺凌", "-n", "10"])
                self.assertFalse(grep_res["isError"], grep_res)
                grep_data = grep_res.get("structuredContent") or json.loads(grep_res["content"][0]["text"])
                self.assertEqual(grep_data["exit_code"], 0)
                self.assertIn("防欺凌", grep_data["stdout"])
                self.assertNotIn("normal update", grep_data["stdout"])

                author_res = await call_git_read("log", ["--author=Tester", "--no-merges", "--max-count=5"])
                self.assertFalse(author_res["isError"], author_res)
                author_data = author_res.get("structuredContent") or json.loads(author_res["content"][0]["text"])
                self.assertEqual(author_data["exit_code"], 0)

                branch_res = await call_git_read("branches", ["-a"])
                self.assertFalse(branch_res["isError"], branch_res)
                branch_data = branch_res.get("structuredContent") or json.loads(branch_res["content"][0]["text"])
                self.assertEqual(branch_data["exit_code"], 0)

                for ok_action, ok_args in (
                    ("log", ["--format=%H%n%s", "-n", "1"]),
                    ("log", ["--oneline", "HEAD~1..HEAD"]),
                    ("diff", ["--stat", "HEAD~1...HEAD"]),
                    ("rev-parse", ["--short=10", "HEAD"]),
                    ("grep", ["-n", "two"]),
                    ("grep", ["-c", "one"]),
                    ("grep", ["-n", "-e", "two"]),
                ):
                    ok_res = await call_git_read(ok_action, ok_args)
                    self.assertFalse(ok_res["isError"], (ok_action, ok_args, ok_res))
                    ok_data = ok_res.get("structuredContent") or json.loads(ok_res["content"][0]["text"])
                    self.assertEqual(ok_data["exit_code"], 0, (ok_action, ok_args, ok_data))

                for bad_action, bad_args in (
                    ("branches", ["-D", "main"]),
                    ("log", ["--exec=calc"]),
                    ("log", ["--grep", "--exec=calc"]),
                    ("diff", [".."]),
                    ("diff", ["a..b..c"]),
                    ("rev-parse", ["--short=3", "HEAD"]),
                    ("grep", ["-f", "a.txt", "one"]),
                    ("grep", ["--no-index", "one", "a.txt"]),
                ):
                    denied = await call_git_read(bad_action, bad_args)
                    self.assertTrue(denied["isError"], (bad_action, bad_args, denied))

        asyncio.run(exercise())

    def test_denied_project_action_mentions_project_and_missing_permission(self):
        proj = self.ws_root / "szxy-denied"
        proj.mkdir()
        (proj / "readme.txt").write_text("hello\n", encoding="utf-8")
        (self.state / "projects.json").write_text(
            json.dumps({"default": "szxy", "projects": {"szxy": {"root": str(proj), "tasks": {}, "instructions": []}}}),
            encoding="utf-8",
        )
        owner = OwnerAuth(self.state / "owner.sqlite3", "https://ux-deny.example", "fixture")
        with owner.tx() as db:
            tok = owner.issue(db, "test-client")
        cid = owner.connection_id(digest(tok.refresh_token))
        app = build_app(self.state, 48797, "https://ux-deny.example", nonce="nonce-deny", plugins=[])

        with patch("gemini_bridge.native_host.health", return_value=("https://ux-deny.example", {})):
            reply = dispatch({
                "v": 1,
                "op": "policy.save",
                "projectId": "szxy",
                "revision": 0,
                "policy": {
                    "connectionId": cid,
                    "read": "deny",
                    "write": "deny",
                    "delete": "deny",
                    "command": "allow",
                    "push": "deny",
                    "power": "deny",
                    "tasks": {},
                    "plugins": {},
                },
            }, self.state)
        self.assertTrue(reply["ok"], reply)

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://ux-deny.example",
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                for tool_name, arguments in (
                    ("file_access_scope", {}),
                    ("read_lines", {"path": "readme.txt"}),
                ):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    })
                    self.assertEqual(resp.status_code, 200)
                    res = resp.json()["result"]
                    self.assertTrue(res["isError"], res)
                    err_text = res["content"][0]["text"]
                    self.assertIn("szxy", err_text)
                    self.assertIn("读取 (read)", err_text)

        asyncio.run(exercise())

    def test_batch_search_passes_bounded_rg_threads_and_timeout(self):
        from gemini_bridge import project_tree

        proj = self.ws_root / "rg-threads-proj"
        proj.mkdir()
        (proj / "Sample.java").write_text("class Sample {}\n", encoding="utf-8")
        (self.state / "projects.json").write_text(
            json.dumps({"default": "rgp", "projects": {"rgp": {"root": str(proj), "tasks": {}, "instructions": []}}}),
            encoding="utf-8",
        )
        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

        recorded_cmds: list[list[str]] = []

        class _ImmediateRgProc:
            def __init__(self, cmd, *args, **kwargs):
                recorded_cmds.append(list(cmd))
                self.stdout = io.BytesIO(b"")
                self.stderr = None

            def poll(self):
                return 1

            def wait(self, timeout=None):
                return 1

            def terminate(self):
                pass

            def kill(self):
                pass

        with (
            patch("gemini_bridge.project_tree.find_rg", return_value="rg"),
            patch("gemini_bridge.project_tree.subprocess.Popen", side_effect=_ImmediateRgProc),
        ):
            project_tree.search(projects, None, None, "text", "Sample", ".", "*", False, False, 0, 10, rg_threads=4)
        self.assertEqual(len(recorded_cmds), 1)
        idx = recorded_cmds[0].index("--threads")
        self.assertEqual(recorded_cmds[0][idx + 1], "4")

        tok, app = self._init_project_env(
            {"rgp": {"root": str(proj), "tasks": {}, "instructions": []}},
            "rgp",
            origin="https://ux-rgthreads.example",
            port=48798,
        )
        seen_calls: list[dict] = []

        def spy_search(*args, **kwargs):
            seen_calls.append({"timeout_seconds": kwargs.get("timeout_seconds"), "rg_threads": kwargs.get("rg_threads")})
            return {"matches": [], "next_offset": None}

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://ux-rgthreads.example",
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                with patch("gemini_bridge.project_tree.search", side_effect=spy_search):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "batch_search", "arguments": {"queries": [{"query": "Sample"}]}},
                    })
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(resp.json()["result"]["isError"])

        asyncio.run(exercise())
        self.assertEqual(seen_calls, [{
            "timeout_seconds": project_tree.BATCH_QUERY_TIMEOUT,
            "rg_threads": project_tree.BATCH_RG_THREADS,
        }])

    def test_git_status_sb_allowed_and_commit_amend_rejected_with_detail(self):
        from gemini_bridge.permission_scope import scoped_git

        git_bin = shutil.which("git")
        if not git_bin:
            self.skipTest("git binary not installed")

        repo = self.ws_root / "git-detail"
        repo.mkdir()
        subprocess.run([git_bin, "init", "-q", str(repo)], check=True)
        subprocess.run([git_bin, "-C", str(repo), "config", "user.name", "Tester"], check=True)
        subprocess.run([git_bin, "-C", str(repo), "config", "user.email", "tester@example.invalid"], check=True)
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run([git_bin, "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run([git_bin, "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

        (self.state / "projects.json").write_text(
            json.dumps({"default": "gd", "projects": {"gd": {"root": str(repo), "tasks": {}, "instructions": []}}}),
            encoding="utf-8",
        )
        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)

        # Scheme B: commit --amend remains denied and explains the exact restriction.
        with self.assertRaises(PermissionError) as amend_ctx:
            scoped_git(
                {"repo_path": ".", "subcommand": "commit", "args": ["--amend", "-m", "msg"]},
                repo,
                projects,
                directory=self.state,
            )
        amend_msg = str(amend_ctx.exception)
        self.assertIn("commit", amend_msg)
        self.assertIn("--amend", amend_msg)
        self.assertIn("['-m', '<message>']", amend_msg)

        # Illegal inspection arg error mentions the exact rejected arg.
        with self.assertRaises(PermissionError) as inspect_ctx:
            scoped_git(
                {"repo_path": ".", "action": "branches", "args": ["-D", "main"]},
                repo,
                projects,
                directory=self.state,
            )
        self.assertIn("-D", str(inspect_ctx.exception))

        tok, app = self._init_project_env(
            {"gd": {"root": str(repo), "tasks": {}, "instructions": []}},
            "gd",
            origin="https://ux-git-sb.example",
            port=48799,
        )

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://ux-git-sb.example",
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                for action, args in (
                    ("status", ["-sb"]),
                    ("status", ["-b", "-s"]),
                    ("status", ["-bs"]),
                    ("status", ["-uno"]),
                    ("status", ["--untracked-files=no"]),
                    ("status", ["--porcelain=v2"]),
                    ("diff", ["-w"]),
                ):
                    resp = await client.post("/mcp", json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "git_read", "arguments": {"repo_path": ".", "action": action, "args": args}},
                    })
                    self.assertEqual(resp.status_code, 200)
                    res = resp.json()["result"]
                    self.assertFalse(res["isError"], (action, args, res))
                    data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
                    self.assertEqual(data["exit_code"], 0)

                bad_resp = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "git_read", "arguments": {"repo_path": ".", "action": "log", "args": ["--exec=calc"]}},
                })
                bad_res = bad_resp.json()["result"]
                self.assertTrue(bad_res["isError"])
                self.assertIn("--exec=calc", bad_res["content"][0]["text"])

        asyncio.run(exercise())

    def test_create_directory_parents_recursive_and_safety(self):
        from gemini_bridge.files import add_file_tools
        from gemini_bridge.permission_engine import ProtectedMCP

        proj = self.ws_root / "mkdir-proj"
        proj.mkdir()
        (self.state / "projects.json").write_text(
            json.dumps({"default": "mp", "projects": {"mp": {"root": str(proj), "tasks": {}, "instructions": []}}}),
            encoding="utf-8",
        )
        projects = Projects(self.state / "projects.json", None if os.name == "nt" else Path("/"), self.state)
        mcp = ProtectedMCP("mkdir-test")
        add_file_tools(mcp, None if os.name == "nt" else Path("/"), self.state, projects=projects)
        fn = mcp._tool_manager.get_tool("create_directory").fn

        # parents=False keeps single-level behavior
        with self.assertRaises(FileNotFoundError):
            fn("nested/a/b")

        created = fn("nested/a/b", parents=True)
        self.assertEqual(Path(created), (proj / "nested" / "a" / "b").resolve())
        self.assertTrue((proj / "nested" / "a" / "b").is_dir())

        # parents=True is idempotent on existing directory; parents=False still raises FileExistsError
        self.assertEqual(fn("nested/a/b", parents=True), created)
        with self.assertRaises(FileExistsError):
            fn("nested/a/b", parents=False)

        # Rejects existing regular file even when parents=True
        (proj / "plain.txt").write_text("x", encoding="utf-8")
        with self.assertRaises((PermissionError, FileExistsError, OSError)):
            fn("plain.txt", parents=True)
        with self.assertRaises((PermissionError, NotADirectoryError, OSError)):
            fn("plain.txt/sub", parents=True)

    def test_read_lines_and_read_project_files_default_to_200_lines(self):
        proj = self.ws_root / "default-lines-proj"
        proj.mkdir()
        (proj / "long_doc.txt").write_text(
            "".join(f"line {i}\n" for i in range(1, 251)),
            encoding="utf-8",
        )
        tok, app = self._init_project_env(
            {"dlp": {"root": str(proj), "tasks": {}, "instructions": []}},
            "dlp",
            origin="https://ux-lines200.example",
            port=48800,
        )

        async def exercise():
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://ux-lines200.example",
                headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {tok.access_token}"},
            ) as client:
                r1 = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "read_lines", "arguments": {"path": "long_doc.txt"}},
                })
                self.assertEqual(r1.status_code, 200)
                d1 = r1.json()["result"].get("structuredContent") or json.loads(r1.json()["result"]["content"][0]["text"])
                self.assertEqual(d1["next_line"], 201)
                self.assertEqual(d1["total_lines"], 250)

                r2 = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "read_project_files", "arguments": {"files": [{"path": "long_doc.txt"}]}},
                })
                self.assertEqual(r2.status_code, 200)
                d2 = r2.json()["result"].get("structuredContent") or json.loads(r2.json()["result"]["content"][0]["text"])
                self.assertEqual(d2["results"][0]["next_line"], 201)
                self.assertEqual(d2["results"][0]["total_lines"], 250)

                # end_line support on read_lines and read_project_files
                r3 = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "read_lines", "arguments": {"path": "long_doc.txt", "start_line": 10, "end_line": 25}},
                })
                self.assertEqual(r3.status_code, 200)
                self.assertFalse(r3.json()["result"]["isError"])
                d3 = r3.json()["result"].get("structuredContent") or json.loads(r3.json()["result"]["content"][0]["text"])
                self.assertEqual(d3["start_line"], 10)
                self.assertEqual(d3["next_line"], 26)

                r4 = await client.post("/mcp", json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "read_project_files",
                        "arguments": {
                            "files": [
                                {"path": "long_doc.txt", "start_line": 10, "end_line": 25},
                                {"path": "long_doc.txt", "start_line": 30, "end_line": 20},
                            ],
                        },
                    },
                })
                self.assertEqual(r4.status_code, 200)
                self.assertFalse(r4.json()["result"]["isError"])
                d4 = r4.json()["result"].get("structuredContent") or json.loads(r4.json()["result"]["content"][0]["text"])
                self.assertTrue(d4["results"][0]["ok"])
                self.assertEqual(d4["results"][0]["next_line"], 26)
                self.assertFalse(d4["results"][1]["ok"])
                self.assertIn("end_line", d4["results"][1]["error"])

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
