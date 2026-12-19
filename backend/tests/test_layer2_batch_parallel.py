"""Tests for Layer 2 parallel batch tools: run_commands, commands_status, edit+verify, batch_search(mode='git')."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError

from gemini_bridge import command_runtime, git_tools, project_edit, project_tree
from gemini_bridge.call_log import summarize_args, summarize_result
from gemini_bridge.control_store import KEYS, Problem
from gemini_bridge.i18n import save_ui_lang_pref
from gemini_bridge.permission_engine import Permissions, ProtectedMCP
from gemini_bridge.plugins import PluginContext
from gemini_bridge.project_registry import Projects, find_git


class _Owner:
    issuer = "https://layer2.example.invalid"

    def connections(self):
        return {"cid-a": "Client A", "cid-b": "Client B"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Layer2BatchParallelTests(unittest.IsolatedAsyncioTestCase):
    cid = "cid-a"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        if os.name == "nt":
            self.enterContext(patch.object(Path, "home", return_value=root / "_fake_home"))
            self.enterContext(patch.dict(os.environ, {
                "LOCALAPPDATA": str(root / "_local"),
                "APPDATA": str(root / "_roaming"),
            }))
        self.checkout = root / "demo"
        self.checkout.mkdir()
        self.state = root / "state"
        self.state.mkdir()
        save_ui_lang_pref(self.state, "zh-CN")
        config = self.state / "projects.json"
        config.write_text(json.dumps({
            "default": "demo",
            "projects": {"demo": {"root": str(self.checkout), "tasks": {}, "instructions": []}},
        }), encoding="utf-8")
        self.projects = Projects(config, root, self.state)
        self.mcp = ProtectedMCP("Layer2 fixture")
        project_edit.add_edit_tools(self.mcp, self.projects)
        project_tree.add_search(self.mcp, self.projects)
        git_tools.add_git_tools(self.mcp, root, self.state, self.projects)
        self.auth = _Owner()
        self.plugins = PluginContext(self.mcp, self.projects, self.state, self.auth)
        command_runtime.register_commands(self.plugins)
        self.engine = Permissions(
            self.mcp, self.projects, self.auth, self.state / "control.sqlite3", self.plugins
        )
        self.revisions = {"cid-a": 0, "cid-b": 0}
        self.addAsyncCleanup(self._shutdown_jobs)

    async def _shutdown_jobs(self):
        for fn in self.plugins.shutdown:
            await fn()

    def set_policy(self, *, cid="cid-a", read="allow", write="allow", command="allow", prefixes=None):
        policy = dict.fromkeys(KEYS, "deny")
        policy.update(
            connectionId=cid,
            read=read,
            write=write,
            command=command,
            commandAllowPrefixes=list(prefixes or []),
            tasks={},
            plugins={},
        )
        self.engine.store.save(
            "demo", policy, self.revisions[cid], self.projects.config["projects"], set(), commands=True
        )
        self.revisions[cid] += 1

    async def call(self, tool, *, cid=None, **args):
        target = cid or self.cid
        result = await self.engine.call(target, tool, args)
        if isinstance(result, dict):
            return result
        return result.structuredContent or json.loads(result.content[0].text)

    async def approve(self, aid):
        self.engine.store.decide(aid, "allow_once", instance=_Owner.issuer)
        with self.engine.store.tx() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
        await self.engine.run_approved(row)
        return await self.call("approval_status", id=aid)

    async def test_run_commands_parallel_and_compact_output(self):
        self.set_policy(command="allow")
        py = f'"{sys.executable}"'
        if os.name == "nt":
            py = f"& {py}"
        ok_cmd = f'{py} -c "import time; time.sleep(0.6); print(\'A\' * 2000)"'
        ok_cmd2 = f'{py} -c "import time; time.sleep(0.6); print(\'ok2\')"'
        fail_cmd = f'{py} -c "import sys; print(\'x\' * 200); sys.stderr.write(\'AssertionError: boom\\n\'); sys.exit(2)"'

        t0 = time.monotonic()
        res = await self.call(
            "run_commands",
            commands=[
                {"name": "sleep-a", "command": ok_cmd},
                {"name": "sleep-b", "command": ok_cmd2},
                {"name": "fail-c", "command": fail_cmd},
            ],
            concurrency=3,
            output_mode="compact",
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(res["summary"], {"total": 3, "succeeded": 2, "failed": 1, "running": 0, "not_run": 0})
        self.assertLess(elapsed, 12.0)
        by_name = {item["name"]: item for item in res["results"]}
        self.assertEqual(by_name["sleep-a"]["exit_code"], 0)
        self.assertLessEqual(len(by_name["sleep-a"]["stdout_tail"]), 800)
        self.assertEqual(by_name["fail-c"]["state"], "failed")
        self.assertEqual(by_name["fail-c"]["exit_code"], 2)
        self.assertIn("AssertionError: boom", by_name["fail-c"]["stderr_tail"])

    async def test_run_commands_background_and_commands_status_wait_modes(self):
        self.set_policy(command="allow")
        self.set_policy(cid="cid-b", command="allow")
        py = f'"{sys.executable}"'
        if os.name == "nt":
            py = f"& {py}"
        fast_cmd = f'{py} -c "import time; time.sleep(0.2); print(\'fast-done\')"'
        slow_cmd = f'{py} -c "import time; time.sleep(2.0); print(\'slow-done\')"'
        started = await self.call(
            "run_commands",
            commands=[
                {"name": "fast", "command": fast_cmd},
                {"name": "slow", "command": slow_cmd},
            ],
            background=True,
        )
        job_ids = [item["job_id"] for item in started["results"]]
        self.assertTrue(all(job_ids))

        # Connection isolation
        with self.assertRaises(PermissionError):
            await self.call("commands_status", cid="cid-b", job_ids=job_ids)

        # wait_mode='any' returns quickly once fast completes
        any_res = await self.call("commands_status", job_ids=job_ids, wait_seconds=10, wait_mode="any")
        self.assertGreaterEqual(any_res["summary"]["succeeded"], 1)

        # wait_mode='all' waits until both succeed
        all_res = await self.call("commands_status", job_ids=job_ids, wait_seconds=10, wait_mode="all")
        self.assertEqual(all_res["summary"]["succeeded"], 2)
        self.assertEqual(all_res["summary"]["running"], 0)

    async def test_run_commands_prefix_policy_and_allow_options(self):
        self.set_policy(command="ask", prefixes=["npm"])
        # All matching prefix -> allowed automatically
        scope_ok = self.engine.resolver.resolve(
            self.cid, "run_commands",
            {"commands": [{"command": "npm run lint"}, {"command": "npm test"}], "project": "demo", "worktree": None},
        )
        with self.engine.store.read_tx() as db:
            _, pol = self.engine.store.policy(db, self.cid, "demo")
        self.assertEqual(scope_ok.mode(pol), "allow")

        # Multi-cwd run_commands surfaces each command's cwd in approval card
        sub_a = self.checkout / "dir_a"
        sub_b = self.checkout / "dir_b"
        sub_a.mkdir()
        sub_b.mkdir()
        queued_cwd = await self.call(
            "run_commands",
            commands=[
                {"command": "pytest -q", "cwd": "dir_a"},
                {"command": "pytest -k smoke", "cwd": "dir_b"},
            ],
        )
        aid_cwd = queued_cwd["id"]
        item_cwd = next(it for it in self.engine.store.approvals()["items"] if it["id"] == aid_cwd)
        self.assertIn("[dir_a] pytest -q", item_cwd["command"])
        self.assertIn("[dir_b] pytest -k smoke", item_cwd["command"])
        self.engine.store.decide(aid_cwd, "deny", instance=_Owner.issuer)

        # Mixing unallowed command -> must ask, and single-prefix batch offers allow_similar
        queued_same = await self.call(
            "run_commands",
            commands=[{"command": "pytest -q tests/a.py"}, {"command": "pytest -q tests/b.py"}],
        )
        aid_same = queued_same["id"]
        items = {it["id"]: it for it in self.engine.store.approvals()["items"]}
        self.assertEqual([o["decision"] for o in items[aid_same]["allowOptions"]], ["allow_similar", "allow_all"])
        self.assertEqual(items[aid_same]["risk"], "normal")
        self.engine.store.decide(aid_same, "deny", instance=_Owner.issuer)

        # Mixing two prefixes -> allow_similar NOT offered
        queued_mixed = await self.call(
            "run_commands",
            commands=[{"command": "pytest -q"}, {"command": "node check.js"}],
        )
        aid_mixed = queued_mixed["id"]
        items = {it["id"]: it for it in self.engine.store.approvals()["items"]}
        self.assertEqual([o["decision"] for o in items[aid_mixed]["allowOptions"]], ["allow_all"])
        with self.assertRaises(Problem):
            self.engine.store.decide(aid_mixed, "allow_similar", instance=_Owner.issuer)
        self.engine.store.decide(aid_mixed, "deny", instance=_Owner.issuer)

        # High-risk / compound command -> risk='high' and no allow_similar
        queued_risky = await self.call(
            "run_commands",
            commands=[{"command": "npm test"}, {"command": "npm test && echo done"}],
        )
        aid_risky = queued_risky["id"]
        items = {it["id"]: it for it in self.engine.store.approvals()["items"]}
        self.assertEqual(items[aid_risky]["risk"], "high")
        self.assertEqual([o["decision"] for o in items[aid_risky]["allowOptions"]], ["allow_all"])
        self.engine.store.decide(aid_risky, "deny", instance=_Owner.issuer)

    async def test_patch_and_write_project_files_verify(self):
        a = self.checkout / "a.txt"
        a.write_bytes(b"old a\n")
        edits = [{
            "path": "a.txt",
            "expected_sha256": _sha("old a\n"),
            "edits": [{"old_text": "old a", "new_text": "new a"}],
        }]
        py = f'"{sys.executable}"'
        if os.name == "nt":
            py = f"& {py}"
        verify_ok = f'{py} -c "print(\'verified\')"'

        # dry_run skips verify even when command=deny
        self.set_policy(read="allow", write="allow", command="deny")
        dry = await self.call("patch_project_files", files=edits, dry_run=True, verify=verify_ok)
        self.assertFalse(dry["written"])
        self.assertEqual(dry["verify"], {"skipped": True, "reason": "dry_run"})

        # Non-dry-run with command=deny is rejected without modifying file
        with self.assertRaises(PermissionError):
            await self.call("patch_project_files", files=edits, verify=verify_ok)
        self.assertEqual(a.read_bytes(), b"old a\n")

        # write=ask + command=ask (unlisted verify) -> single-use approval only (allowOptions == [])
        self.set_policy(read="allow", write="ask", command="ask")
        pending = await self.call("patch_project_files", files=edits, verify=verify_ok)
        aid = pending["id"]
        item = next(it for it in self.engine.store.approvals()["items"] if it["id"] == aid)
        self.assertEqual(item["allowOptions"], [])
        self.assertEqual(item["command"], verify_ok)
        done = await self.approve(aid)
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(a.read_bytes(), b"new a\n")
        self.assertEqual(done["result"]["verify"]["exit_code"], 0)
        self.assertIn("verified", done["result"]["verify"]["stdout_tail"])

        # write=ask + command=allow -> allow_all upgrades write only, keeps command intact
        self.set_policy(read="allow", write="ask", command="allow")
        w_pending = await self.call(
            "write_project_files",
            files=[{"path": "b.txt", "content": "hello", "overwrite": True}],
            verify=verify_ok,
        )
        w_aid = w_pending["id"]
        w_item = next(it for it in self.engine.store.approvals()["items"] if it["id"] == w_aid)
        self.assertEqual([o["decision"] for o in w_item["allowOptions"]], ["allow_all"])
        self.engine.store.decide(w_aid, "allow_all", instance=_Owner.issuer)
        self.revisions[self.cid] += 1
        with self.engine.store.read_tx() as db:
            _, pol = self.engine.store.policy(db, self.cid, "demo")
        self.assertEqual(pol["write"], "allow")
        self.assertEqual(pol["command"], "allow")
        # verify_cwd is resolved to absolute path without exposing full file contents
        self.assertEqual(w_item["command"], verify_ok)
        self.assertEqual(w_item["cwd"], str(self.checkout))
        self.assertEqual(w_item["allowOptions"][0]["hint"], "仅将文件读写权限设为允许，命令行权限保持不变。")
        self.assertNotIn("files", w_item)

        # verify runner failure MUST keep committed file writes & return verify.state='failed'
        self.set_policy(read="allow", write="allow", command="allow")
        orig_jobs = self.mcp.command_jobs
        self.mcp.command_jobs = None
        try:
            kept = await self.call(
                "write_project_files",
                files=[{"path": "c.txt", "content": "persisted", "overwrite": True}],
                verify=verify_ok,
            )
        finally:
            self.mcp.command_jobs = orig_jobs
        self.assertEqual((self.checkout / "c.txt").read_text(encoding="utf-8"), "persisted")
        self.assertEqual(kept["verify"]["state"], "failed")
        self.assertIn("unavailable", kept["verify"]["stderr_tail"])

    async def test_batch_search_mixed_with_git_read(self):
        git_bin = find_git()
        if not git_bin:
            self.skipTest("git not available")
        subprocess.run([git_bin, "init", str(self.checkout)], check=True, capture_output=True)
        subprocess.run([git_bin, "-C", str(self.checkout), "config", "user.name", "Test"], check=True)
        subprocess.run([git_bin, "-C", str(self.checkout), "config", "user.email", "t@example.invalid"], check=True)
        (self.checkout / "hello.py").write_text("def greet():\n    return 'LAYER2_TOKEN'\n", encoding="utf-8")
        subprocess.run([git_bin, "-C", str(self.checkout), "add", "hello.py"], check=True)
        subprocess.run([git_bin, "-C", str(self.checkout), "commit", "-m", "initial commit"], check=True, capture_output=True)

        # read=deny blocks mixed batch_search
        self.set_policy(read="deny", write="deny", command="deny")
        with self.assertRaises(PermissionError):
            await self.call("batch_search", queries=[{"mode": "git", "query": "status --short"}])

        self.set_policy(read="allow", write="deny", command="deny")
        res = await self.call(
            "batch_search",
            queries=[
                {"mode": "text", "query": "LAYER2_TOKEN"},
                {"mode": "name", "query": "hello.py"},
                {"mode": "git", "query": "status --short"},
                {"mode": "git", "query": "log", "args": ["-n", "1", "--oneline"]},
                {"mode": "git", "query": "branches"},
            ],
        )
        self.assertEqual(len(res["results"]), 5)
        self.assertTrue(all(r["ok"] for r in res["results"]), res["results"])
        self.assertIn("initial commit", res["results"][3]["stdout"])

        # Disallowed mutating git subcommand or flag is rejected before execution
        for bad in (
            {"mode": "git", "query": "push"},
            {"mode": "git", "query": "commit -m nope"},
            {"mode": "git", "query": "log", "args": ["-c", "core.pager=cat"]},
            {"mode": "git", "query": "log -n 1", "args": ["--oneline"]},
            {"mode": "git", "query": "git  push", "args": ["origin"]},
        ):
            with self.subTest(bad=bad), self.assertRaises((PermissionError, ValueError, ToolError)):
                await self.call("batch_search", queries=[bad])

    async def test_windows_powershell_recovered_native_failure_returns_zero(self):
        if os.name != "nt":
            self.skipTest("Windows PowerShell only")
        self.set_policy(command="allow")
        res = await self.call(
            "run_commands",
            commands=[
                {"name": "recovered", "command": 'cmd /c "exit 2"; Write-Output "recovered"'},
                {"name": "still-failed", "command": 'cmd /c "exit 3"'},
            ],
        )
        by_name = {item["name"]: item for item in res["results"]}
        self.assertEqual(by_name["recovered"]["exit_code"], 0)
        self.assertEqual(by_name["recovered"]["state"], "succeeded")
        self.assertEqual(by_name["still-failed"]["exit_code"], 3)
        self.assertEqual(by_name["still-failed"]["state"], "failed")

    async def test_approvals_projection_skips_batch_file_payloads(self):
        self.set_policy(read="allow", write="ask", command="ask")
        large_body = "x" * 2048
        pending_no_verify = await self.call(
            "write_project_files",
            files=[{"path": "big.txt", "content": large_body, "overwrite": True}],
        )
        aid = pending_no_verify["id"]
        with self.engine.store.read_tx() as db:
            projected = db.execute(
                """SELECT CASE
                     WHEN action IN ('run_command','run_commands') THEN args
                     WHEN action IN ('patch_project_files','write_project_files')
                          AND json_extract(args,'$.verify') IS NOT NULL
                       THEN json_object('verify', json_extract(args,'$.verify'), 'verify_cwd', json_extract(args,'$.verify_cwd'), 'dry_run', json_extract(args,'$.dry_run'))
                   END AS args FROM approvals WHERE id=?""",
                (aid,),
            ).fetchone()["args"]
        self.assertIsNone(projected)
        self.engine.store.decide(aid, "deny", instance=_Owner.issuer)

    async def test_run_commands_structured_content_describe_approval_and_cancel_cleanup(self):
        class _FakeProc:
            def __init__(self, rc):
                self.returncode = rc

            def close(self):
                pass

        self.set_policy(command="allow")
        jobs_mgr = self.mcp.command_jobs
        counter = 0

        async def fake_spawn(cmd, cwd, cid, project, prepare_command=None, *, on_spawn=None):
            nonlocal counter
            counter += 1
            if "SPAWN_FAIL" in cmd:
                raise ValueError("spawn rejected")
            rc = 1 if "EXIT_FAIL" in cmd else 0
            job = command_runtime.Job(f"jk{counter:02d}", cid, project, cwd, _FakeProc(rc))
            job.stdout.extend(b"ok\n")
            job.done.set()
            jobs_mgr.jobs[job.id] = job
            if on_spawn:
                on_spawn(job)
            return job

        # 1) structuredContent populated & describe() detects failed/unspawned items accurately
        with patch.object(jobs_mgr, "spawn", side_effect=fake_spawn):
            raw_res = await self.engine.call(
                self.cid,
                "run_commands",
                {"commands": [{"command": "echo ok"}, {"command": "echo EXIT_FAIL"}]},
            )
            self.assertIsInstance(raw_res.structuredContent, dict)
            self.assertEqual(raw_res.structuredContent["summary"]["failed"], 1)
            self.assertEqual(self.engine.describe(raw_res)[0], "failed")

            # commands_status also emits structuredContent
            jid = raw_res.structuredContent["results"][0]["job_id"]
            st_raw = await self.engine.call(self.cid, "commands_status", {"job_ids": [jid]})
            self.assertIsInstance(st_raw.structuredContent, dict)
            self.assertEqual(st_raw.structuredContent["summary"]["succeeded"], 1)

            # 1 succeeded + 1 spawn failure -> lastToolCall MUST be 'failed' (not overwritten by aggregate_state)
            mixed = await self.engine.call(
                self.cid,
                "run_commands",
                {"commands": [{"command": "echo ok"}, {"command": "echo SPAWN_FAIL"}]},
            )
            self.assertEqual(mixed.structuredContent["summary"]["failed"], 1)
            with self.engine.store.read_tx() as db:
                last_call = db.execute("SELECT status FROM last_tool_calls").fetchone()
            self.assertEqual(last_call["status"], "failed")

        # 2) run_commands via approval returns structured dict in approval_status['result']
        self.set_policy(command="ask")
        pending = await self.call("run_commands", commands=[{"command": "echo approved"}])
        with patch.object(jobs_mgr, "spawn", side_effect=fake_spawn):
            done = await self.approve(pending["id"])
        self.assertEqual(done["status"], "succeeded")
        self.assertIsInstance(done["result"], dict)
        self.assertEqual(done["result"]["summary"]["succeeded"], 1)

        # 3) ensure_bound() exception cancels sibling tasks & stops all spawned jobs
        self.set_policy(command="allow")
        started_live: list[str] = []
        stopped_live: list[str] = []
        gate = asyncio.Event()

        async def slow_live_spawn(cmd, cwd, cid, project, prepare_command=None, *, on_spawn=None):
            if "SECOND" in cmd:
                await gate.wait()
            job = command_runtime.Job(f"live{len(started_live)}", cid, project, cwd, _FakeProc(None))
            started_live.append(job.id)
            jobs_mgr.jobs[job.id] = job
            if on_spawn:
                on_spawn(job)
            return job

        async def fake_stop(job, reason="cancelled"):
            stopped_live.append(job.id)
            job.done.set()

        orig_bind = self.engine.bind_job
        self.engine.bind_job = lambda s, st: (_ for _ in ()).throw(RuntimeError("bind error"))
        try:
            with patch.object(jobs_mgr, "spawn", side_effect=slow_live_spawn), patch.object(
                jobs_mgr, "stop", side_effect=fake_stop
            ):
                with self.assertRaisesRegex(ToolError, "bind error"):
                    await self.engine.call(
                        self.cid,
                        "run_commands",
                        {"commands": [{"command": "echo FIRST"}, {"command": "echo SECOND"}]},
                    )
        finally:
            self.engine.bind_job = orig_bind
        self.assertEqual(stopped_live, started_live)

        # 4) background=True with len(commands) > concurrency launches all immediately without waiting early_wait
        spawn_times: list[float] = []

        async def bg_spawn(cmd, cwd, cid, project, prepare_command=None, *, on_spawn=None):
            spawn_times.append(time.monotonic())
            job = command_runtime.Job(f"bg{len(spawn_times)}", cid, project, cwd, _FakeProc(None))
            jobs_mgr.jobs[job.id] = job
            if on_spawn:
                on_spawn(job)
            return job

        with patch.object(jobs_mgr, "spawn", side_effect=bg_spawn):
            bg_res = await self.engine.call(
                self.cid,
                "run_commands",
                {
                    "commands": [{"command": f"echo {i}"} for i in range(5)],
                    "background": True,
                    "concurrency": 2,
                    "timeout_seconds": 0.3,
                },
            )
        self.assertEqual(bg_res.structuredContent["summary"]["running"], 5)
        self.assertLess(max(spawn_times) - min(spawn_times), 0.15)
        for jid in [r["job_id"] for r in bg_res.structuredContent["results"]]:
            jobs_mgr.jobs[jid].done.set()

    async def test_batch_search_git_respects_ceiling_dir_outside_project(self):
        git_bin = find_git()
        if not git_bin:
            self.skipTest("git not available")
        # Outer parent is a git repo; registered project sub_proj is NOT a git repo.
        outer = self.checkout.parent / "outer_repo"
        outer.mkdir()
        subprocess.run([git_bin, "init", str(outer)], check=True, capture_output=True)
        subprocess.run([git_bin, "-C", str(outer), "config", "user.name", "Test"], check=True)
        subprocess.run([git_bin, "-C", str(outer), "config", "user.email", "t@example.invalid"], check=True)
        (outer / "secret.txt").write_text("OUTER_SECRET\n", encoding="utf-8")
        subprocess.run([git_bin, "-C", str(outer), "add", "secret.txt"], check=True)
        subprocess.run([git_bin, "-C", str(outer), "commit", "-m", "outer secret commit"], check=True, capture_output=True)
        sub_proj = outer / "sub_proj"
        sub_proj.mkdir()
        (sub_proj / "local.txt").write_text("ok\n", encoding="utf-8")

        cfg = self.state / "projects.json"
        cfg.write_text(json.dumps({
            "default": "sub",
            "projects": {"sub": {"root": str(sub_proj), "tasks": {}, "instructions": []}},
        }), encoding="utf-8")
        self.projects.config = json.loads(cfg.read_text(encoding="utf-8"))
        pol = dict.fromkeys(KEYS, "deny") | {
            "connectionId": self.cid, "read": "allow", "tasks": {}, "plugins": {},
        }
        self.engine.store.save("sub", pol, 0, self.projects.config["projects"], set(), commands=True)

        res = await self.call(
            "batch_search",
            project="sub",
            queries=[{"mode": "git", "query": "log -n 5 --oneline"}],
        )
        git_item = res["results"][0]
        self.assertNotEqual(git_item["exit_code"], 0)
        self.assertNotIn("outer secret commit", git_item["stdout"])

    def test_call_log_summaries_for_layer2_tools(self):
        self.assertIn("2 条命令", summarize_args("run_commands", {"commands": [{"name": "a", "command": "pytest"}, {"command": "node t.js"}]}))
        self.assertIn("verify: pytest", summarize_args("patch_project_files", {"files": [{"path": "a.py"}], "verify": "pytest"}))
        self.assertIn("jobs=a1b2", summarize_args("commands_status", {"job_ids": ["a1b2"], "wait_seconds": 10, "wait_mode": "any"}))
        status_cmd, summary_cmd = summarize_result(
            {"summary": {"total": 3, "succeeded": 2, "failed": 1, "running": 0, "not_run": 0}},
            tool_name="run_commands",
        )
        self.assertEqual(status_cmd, "failed")
        self.assertIn("成功 2/3", summary_cmd)
        status_ok, _ = summarize_result(
            {"summary": {"total": 2, "succeeded": 2, "failed": 0, "running": 0, "not_run": 0}},
            tool_name="run_commands",
        )
        self.assertEqual(status_ok, "succeeded")
        status_vfail, summary_vfail = summarize_result(
            {"written": True, "files": [{"changed": True}], "verify": {"state": "failed"}},
            tool_name="patch_project_files",
        )
        self.assertEqual(status_vfail, "failed")
        self.assertIn("verify=failed", summary_vfail)
        _, summary_bs = summarize_result(
            {"results": [{"ok": True, "mode": "git"}, {"ok": True, "mode": "text", "matches": [{"path": "a.py"}]}]},
            tool_name="batch_search",
        )
        self.assertIn("git 1 项", summary_bs)


if __name__ == "__main__":
    unittest.main()
