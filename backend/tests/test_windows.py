"""Portable Windows policy cases and Windows-only tests of native OS primitives."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from gemini_bridge.command_policy import windows_prefix
from gemini_bridge.install_host import HOST, WINDOWS_BROWSERS, install_windows
from gemini_bridge.platform_files import validate_windows_path


class WindowsPolicies(unittest.TestCase):
    def test_paths(self):
        for path in (r"C:\项目\a.txt", r"D:\space here\readme.md", r"E:\界面", r"图片\图.png"):
            validate_windows_path(path)
        for path in (r"C:relative", r"\rooted", r"\\server\share", r"\\?\D:\file",
                     r"D:\a:stream", r"dir\NUL.txt", "com¹.png", "LPT9", "conout$",
                     r"demo\..\outside", "trailing.", "bad "):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                validate_windows_path(path)

    def test_powershell_prefix(self):
        self.assertEqual(windows_prefix(r'npm run test "D:\测试 项目"'), "npm")
        for command in ("pwsh -Command echo", "Remove-Item log", "rd x", "DISKPART.EXE",
                        "cmd /c dir", "iex test", "npm run a; npm run b", "npm `n task",
                        "npm $(test)", "npm --% arg", "npm 'unterminated", "npm > out"):
            with self.subTest(command=command):
                self.assertIsNone(windows_prefix(command))

    def test_native_manifests(self):
        registry = MagicMock()
        with tempfile.TemporaryDirectory() as base, patch.dict(sys.modules, winreg=registry):
            folder = Path(base)
            install_windows(folder, ["a" * 32])
            self.assertEqual(registry.CreateKeyEx.call_count, len(WINDOWS_BROWSERS))
            for vendor, family in WINDOWS_BROWSERS.items():
                self.assertIn(rf"Software\{vendor}\NativeMessagingHosts\{HOST}",
                              [call.args[1] for call in registry.CreateKeyEx.call_args_list])
                data = json.loads((folder / f"{family}-host.json").read_bytes())
                self.assertTrue(Path(data["path"]).is_file())
                self.assertIn("allowed_extensions" if family == "firefox" else "allowed_origins", data)

    def test_trash_signature_ignores_windows_ctime_drift(self):
        from types import SimpleNamespace
        from gemini_bridge import project_trash

        fstat_like = SimpleNamespace(st_dev=1, st_ino=2, st_size=10, st_mtime_ns=200, st_ctime_ns=200)
        lstat_like = SimpleNamespace(st_dev=1, st_ino=2, st_size=10, st_mtime_ns=200, st_ctime_ns=100)
        mutated = SimpleNamespace(st_dev=1, st_ino=2, st_size=10, st_mtime_ns=201, st_ctime_ns=201)
        with patch.object(project_trash.os, "name", "nt"):
            self.assertEqual(project_trash.signature(fstat_like), project_trash.signature(lstat_like))
            self.assertNotEqual(project_trash.signature(fstat_like), project_trash.signature(mutated))
        with patch.object(project_trash.os, "name", "posix"):
            self.assertNotEqual(project_trash.signature(fstat_like), project_trash.signature(lstat_like))

    def test_resolve_powershell_prefers_non_store_install(self):
        from gemini_bridge.windows_jobs import _resolve_powershell

        preferred = os.path.join(r"C:\Program Files", "PowerShell", "7", "pwsh.exe")
        with patch.dict(os.environ, {"PROGRAMFILES": r"C:\Program Files"}, clear=True), \
             patch("gemini_bridge.windows_jobs.os.path.isfile", side_effect=lambda p: p == preferred), \
             patch("gemini_bridge.windows_jobs.shutil.which", return_value=r"C:\WindowsApps\pwsh.exe") as which:
            self.assertEqual(_resolve_powershell(), preferred)
            which.assert_not_called()

        with patch.dict(os.environ, {"PROGRAMFILES": r"C:\Program Files"}, clear=True), \
             patch("gemini_bridge.windows_jobs.os.path.isfile", return_value=False), \
             patch("gemini_bridge.windows_jobs.shutil.which", side_effect=[r"C:\WindowsApps\pwsh.exe"]):
            self.assertEqual(_resolve_powershell(), r"C:\WindowsApps\pwsh.exe")

        with patch.dict(os.environ, {"PROGRAMFILES": r"C:\Program Files"}, clear=True), \
             patch("gemini_bridge.windows_jobs.os.path.isfile", return_value=False), \
             patch("gemini_bridge.windows_jobs.shutil.which", side_effect=[None, r"C:\Windows\System32\powershell.exe"]):
            self.assertEqual(_resolve_powershell(), r"C:\Windows\System32\powershell.exe")

    def test_decode_output_winerror_786_and_describe_tails(self):
        from types import SimpleNamespace
        from gemini_bridge.command_runtime import _decode_output, _format_spawn_error
        from gemini_bridge.permission_engine import Permissions

        utf8_bytes = "正常输出 UTF-8\n".encode("utf-8")
        self.assertEqual(_decode_output(utf8_bytes), "正常输出 UTF-8\n")

        gbk_mixed = utf8_bytes + "管理员用策略规则限制了访问。\n".encode("gbk")
        with patch("gemini_bridge.command_runtime.os.name", "nt"):
            decoded = _decode_output(gbk_mixed)
        if os.name == "nt":
            self.assertIn("管理员用策略规则限制了访问", decoded)
            self.assertIn("正常输出 UTF-8", decoded)

        err786 = OSError("blocked")
        err786.winerror = 786
        with patch("gemini_bridge.command_runtime.os.name", "nt"):
            formatted = _format_spawn_error(err786)
        self.assertIsInstance(formatted, PermissionError)
        self.assertIn("WinError 786", str(formatted))

        status, log = Permissions.describe(SimpleNamespace(
            isError=False,
            structuredContent={"state": "failed", "exit_code": 1, "stderr_tail": "err-tail", "stdout_tail": "out-tail"},
        ))
        self.assertEqual(status, "failed")
        self.assertEqual(log, "err-tail")

        status2, log2 = Permissions.describe(SimpleNamespace(
            isError=False,
            structuredContent={"state": "succeeded", "exit_code": 0, "stderr_tail": "", "stdout_tail": "only-stdout"},
        ))
        self.assertEqual(status2, "succeeded")
        self.assertEqual(log2, "only-stdout")

    def test_short_job_id_and_lookup_hints_isolated_by_cid(self):
        from types import SimpleNamespace
        from gemini_bridge.command_runtime import _JOB_ID_ALPHABET, CommandJobs, Job

        async def exercise():
            jobs = CommandJobs()
            seen = set()
            for _ in range(100):
                jid = jobs._new_job_id()
                self.assertEqual(len(jid), 4)
                self.assertTrue(set(jid) <= set(_JOB_ID_ALPHABET))
                self.assertFalse(set(jid) & set("01ilo"))
                seen.add(jid)
            self.assertGreater(len(seen), 90)

            dummy_proc = SimpleNamespace(returncode=0)
            jobs.jobs["ab2c"] = Job("ab2c", "cid-a", "proj", Path("."), dummy_proc)
            with patch(
                "gemini_bridge.command_runtime.secrets.choice",
                side_effect=["a", "b", "2", "c", "k", "7", "m", "9"],
            ):
                self.assertEqual(jobs._new_job_id(), "k7m9")

            self.assertIs(jobs.lookup("  ab2c  ", "cid-a"), jobs.jobs["ab2c"])

            for i in range(6):
                jid = f"fa2{i + 2}"
                j = Job(jid, "cid-a", "proj", Path("."), dummy_proc)
                j.done.set()
                jobs.jobs[jid] = j
            jobs.jobs["rb9k"] = Job("rb9k", "cid-b", "proj", Path("."), dummy_proc)

            with self.assertRaises(PermissionError) as ctx_miss:
                jobs.lookup("zzzz", "cid-a")
            msg = str(ctx_miss.exception)
            self.assertIn("Running job_id(s): ab2c", msg)
            self.assertIn("recent finished: fa27, fa26, fa25, fa24, fa23", msg)
            self.assertNotIn("fa22", msg)
            self.assertNotIn("rb9k", msg)

            with self.assertRaises(PermissionError) as ctx_cross:
                jobs.lookup("rb9k", "cid-a")
            self.assertNotIn("rb9k", str(ctx_cross.exception))

            with self.assertRaises(PermissionError) as ctx_empty:
                jobs.lookup("zzzz", "cid-none")
            self.assertEqual(str(ctx_empty.exception), "Unknown command job for this connection.")

        asyncio.run(exercise())

    def test_http_wait_caps_prevent_proxy_timeout(self):
        from types import SimpleNamespace
        from gemini_bridge import command_runtime
        from gemini_bridge.permission_engine import ProtectedMCP

        self.assertEqual(command_runtime.MAX_FOREGROUND_WAIT_SECONDS, 45.0)
        self.assertEqual(command_runtime.MAX_STATUS_WAIT_SECONDS, 45.0)

        class DummyStream:
            def __init__(self, evt):
                self._evt = evt

            async def read(self, _n=8192):
                await self._evt.wait()
                return b""

        class SlowProc:
            def __init__(self, evt):
                self.pid = 4321
                self.returncode = None
                self.stdout = DummyStream(evt)
                self.stderr = DummyStream(evt)

        async def exercise():
            evt = asyncio.Event()
            proc = SlowProc(evt)
            jobs = command_runtime.CommandJobs()
            mcp = ProtectedMCP("cap-test")
            mcp.permissions = None
            ctx = SimpleNamespace(
                mcp=mcp,
                current_call=lambda: ("cid-cap", SimpleNamespace(targets=[str(Path("."))], project="proj"), None),
                register_tools=lambda *_a: None,
                shutdown=[],
            )

            async def fake_create_sub(*_a, **_kw):
                return proc

            async def fake_signal_tree(_pid, _sig):
                proc.returncode = -15
                evt.set()

            with (
                patch.object(command_runtime, "CommandJobs", return_value=jobs),
                patch.object(command_runtime, "MAX_FOREGROUND_WAIT_SECONDS", 0.15),
                patch.object(command_runtime, "MAX_STATUS_WAIT_SECONDS", 0.15),
            ):
                command_runtime.register_commands(ctx)
                run_fn = mcp._tool_manager.get_tool("run_command").fn
                status_fn = mcp._tool_manager.get_tool("command_status").fn
                with (
                    patch.object(command_runtime.os, "name", "posix"),
                    patch.object(command_runtime.signal, "SIGKILL", 9, create=True),
                    patch.object(command_runtime.asyncio, "create_subprocess_exec", side_effect=fake_create_sub),
                    patch.object(command_runtime, "signal_tree", side_effect=fake_signal_tree),
                ):
                    t0 = time.monotonic()
                    res = await run_fn("sleep 30", ".", 180, False)
                    self.assertEqual(res.state, "running")
                    self.assertLess(time.monotonic() - t0, 1.5)
                    live = jobs.lookup(res.job_id, "cid-cap")
                    self.assertFalse(live.done.is_set())

                    t1 = time.monotonic()
                    st = await status_fn(res.job_id, wait_seconds=60)
                    self.assertEqual(st.state, "running")
                    self.assertLess(time.monotonic() - t1, 1.5)
                    self.assertFalse(live.done.is_set())

                    await jobs.stop(live)

        asyncio.run(exercise())

    def test_shell_pool_sentinel_drain_and_retry_logic(self):
        from gemini_bridge.windows_shell_pool import (
            WindowsShellPool,
            _make_sentinels,
            drain_until_sentinel,
            pool_target_size,
        )

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_BRIDGE_WINDOWS_SHELL_POOL_SIZE", None)
            self.assertEqual(pool_target_size(), 3)
        with patch.dict(os.environ, {"GEMINI_BRIDGE_WINDOWS_SHELL_POOL_SIZE": "0"}):
            self.assertEqual(pool_target_size(), 0)
        with patch.dict(os.environ, {"GEMINI_BRIDGE_WINDOWS_SHELL_POOL_SIZE": "99"}):
            self.assertEqual(pool_target_size(), 8)
        with patch.dict(os.environ, {"GEMINI_BRIDGE_WINDOWS_SHELL_POOL_SIZE": "bad"}):
            self.assertEqual(pool_target_size(), 3)

        class ChunkReader:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            async def read(self, _size=8192):
                if not self._chunks:
                    return b""
                return self._chunks.pop(0)

        async def exercise():
            done_out, exit_out, done_err = _make_sentinels("abc123def456")

            # 分片跨哨兵边界 + 无尾换行输出
            buf = bytearray()
            status, rc = await drain_until_sentinel(
                ChunkReader([b"no-nl", b"\n__GB_", b"DONE_abc123", b"def456_5__\n", b"extra"]),
                buf,
                done_out,
                exit_re=exit_out,
                log_limit=100,
            )
            self.assertEqual((status, rc), ("done", 5))
            self.assertEqual(bytes(buf), b"no-nl")

            # 退出哨兵识别
            ebuf = bytearray()
            estatus, erc = await drain_until_sentinel(
                ChunkReader([b"bye\r\n\n__GB_EXIT_", b"abc123def456__\n"]),
                ebuf,
                done_out,
                exit_re=exit_out,
                log_limit=100,
            )
            self.assertEqual((estatus, erc), ("exit", None))
            self.assertEqual(bytes(ebuf), b"bye\r\n")

            # LOG_LIMIT 截断
            lbuf = bytearray()
            lstatus, lrc = await drain_until_sentinel(
                ChunkReader([b"0123456789abcdef", b"\n__GB_DONE_abc123def456__\n"]),
                lbuf,
                done_err,
                log_limit=6,
            )
            self.assertEqual((lstatus, lrc), ("done", None))
            self.assertEqual(bytes(lbuf), b"abcdef")

        asyncio.run(exercise())

        # _spawn_worker_with_retry 在前 2 次 WinError 786 后第 3 次成功
        pool = WindowsShellPool()
        attempts = []

        class FakeWorker:
            def __init__(self, binary):
                self.binary = binary
                self.proc = None
                self.destroyed = False

            def start(self):
                attempts.append(self.binary)
                if len(attempts) < 3:
                    err = OSError("blocked")
                    err.winerror = 786
                    raise err

            def destroy(self):
                self.destroyed = True

        with (
            patch("gemini_bridge.windows_shell_pool._PooledShellWorker", FakeWorker),
            patch("gemini_bridge.windows_shell_pool.time.sleep") as sleep_mock,
        ):
            worker = pool._spawn_worker_with_retry("powershell.exe")
        self.assertEqual(len(attempts), 3)
        self.assertFalse(worker.destroyed)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_shell_pool_in_use_accounting_and_prewarm_cancel_no_leak(self):
        import threading
        from types import SimpleNamespace
        from gemini_bridge.windows_shell_pool import WindowsShellPool

        async def exercise():
            # 1. _in_use=2, idle=0, target=3 时只应补齐 1 个 worker，不超生 3 个
            pool = WindowsShellPool()
            pool._in_use = 2
            created: list[object] = []

            class FastFakeWorker:
                def __init__(self, binary):
                    self.binary = binary
                    self.proc = SimpleNamespace(pid=1000 + len(created))
                    self.destroyed = False
                    self.last_used = 0.0
                    created.append(self)

                def start(self):
                    pass

                def is_reusable(self, _now=None):
                    return not self.destroyed

                def destroy(self):
                    self.destroyed = True

            with patch("gemini_bridge.windows_shell_pool._PooledShellWorker", FastFakeWorker):
                ready = await pool.prewarm("powershell.exe", count=3)
            self.assertEqual(ready, 1)
            self.assertEqual(len(created), 1)
            await pool.close()
            self.assertTrue(all(w.destroyed for w in created))

            # 2. prewarm 中途被取消时，已启动与线程内刚完成的 worker 都必须 destroy（0 泄漏）
            pool2 = WindowsShellPool()
            gate = threading.Event()
            first_ready = threading.Event()
            created2: list[object] = []
            c_lock = threading.Lock()

            class GatedFakeWorker:
                def __init__(self, binary):
                    self.binary = binary
                    with c_lock:
                        self.idx = len(created2)
                        self.proc = SimpleNamespace(pid=2000 + self.idx)
                        created2.append(self)
                    self.destroyed = False
                    self.last_used = 0.0

                def start(self):
                    if self.idx == 0:
                        first_ready.set()
                    else:
                        gate.wait(timeout=2.0)

                def is_reusable(self, _now=None):
                    return not self.destroyed

                def destroy(self):
                    self.destroyed = True

            with patch("gemini_bridge.windows_shell_pool._PooledShellWorker", GatedFakeWorker):
                task = asyncio.create_task(pool2.prewarm("powershell.exe", count=2))
                await asyncio.to_thread(first_ready.wait, 2.0)
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                gate.set()
                await asyncio.sleep(0.1)
                await pool2.close()
            self.assertEqual(len(created2), 2)
            self.assertTrue(all(w.destroyed for w in created2))

        asyncio.run(exercise())


@unittest.skipUnless(os.name == "nt", "requires Windows")
class WindowsRuntime(unittest.TestCase):
    def test_frame_through_windows_pipes(self):
        payload = json.dumps({"v": 1, "op": "unknown"}).encode().ljust(266)
        with tempfile.TemporaryDirectory() as state:
            output = subprocess.check_output([sys.executable, "-I", "-m", "gemini_bridge.native_host"],
                input=struct.pack("=I", len(payload)) + payload,
                env=dict(os.environ, GEMINI_BRIDGE_STATE_DIR=state))
        self.assertEqual(struct.unpack("=I", output[:4])[0], len(output) - 4)
        self.assertFalse(json.loads(output[4:])["ok"])

    def test_powershell_output_and_exit_code(self):
        from gemini_bridge.command_runtime import CommandJobs

        async def run(cwd):
            jobs = CommandJobs()
            try:
                result = await jobs.run("Write-Output '本机命令'; exit 7", cwd, "connection", "project", 15, False)
                self.assertEqual(result.exit_code, 7)
                self.assertIn("本机命令", result.stdout_tail)
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_powershell_survives_windowed_interpreter(self):
        from gemini_bridge.command_runtime import CommandJobs
        from gemini_bridge.windows_jobs import supervisor_python

        console = Path(sys.executable)
        windowed = console.with_name(console.stem + "w" + console.suffix)
        if not windowed.is_file():
            self.skipTest("requires a pythonw.exe next to the test interpreter")
        with patch.object(sys, "executable", str(windowed)):
            self.assertEqual(Path(supervisor_python()), console)

        async def run(cwd):
            jobs = CommandJobs()
            try:
                with patch.object(sys, "executable", str(windowed)):
                    result = await jobs.run("Write-Output '无窗口解释器'", cwd, "connection", "project", 30, False)
                self.assertEqual(result.exit_code, 0, result.stderr_tail)
                self.assertIn("无窗口解释器", result.stdout_tail)
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_powershell_runs_external_win32_executable(self):
        from gemini_bridge.command_runtime import CommandJobs

        if shutil.which("git"):
            command = "git --version"
            expected = "git version"
        else:
            command = "cmd.exe /c echo win32-ok"
            expected = "win32-ok"

        async def run(cwd):
            jobs = CommandJobs()
            try:
                result = await jobs.run(command, cwd, "connection", "project", 25, False)
                self.assertEqual(result.exit_code, 0, (result.state, result.stderr_tail))
                self.assertEqual(result.state, "succeeded", result.stderr_tail)
                self.assertIn(expected, result.stdout_tail)
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    @unittest.skipUnless(shutil.which("pwsh"), "requires PowerShell 7")
    def test_owner_stop_terminates_real_pwsh7_and_child(self):
        import win32api
        import win32con
        import win32event
        import win32job
        from contextlib import ExitStack
        from gemini_bridge.command_runtime import CommandJobs

        async def run(cwd):
            jobs = CommandJobs()
            (cwd / "child.py").write_text(
                "import os, time; from pathlib import Path; Path('child.pid').write_text(str(os.getpid())); "
                "time.sleep(3); Path('child-late').touch()", encoding="utf-8")
            python = sys.executable.replace("'", "''")
            script = ("if ($PSVersionTable.PSVersion.Major -lt 7) { exit 124 }; "
                      "[IO.File]::WriteAllText((Join-Path $pwd 'shell.pid'), [string]$PID); "
                      f"& '{python}' child.py; Set-Content shell-late late")
            result = await jobs.run(script, cwd, "owner", "project", 1, True)
            job = jobs.lookup(result.job_id, "owner")
            try:
                async with asyncio.timeout(20):
                    while not (cwd / "child.pid").is_file():
                        self.assertFalse(job.done.is_set(), job.result().stderr_tail)
                        await asyncio.sleep(.03)
                with ExitStack() as handles:
                    processes = []
                    for label in ("shell", "child"):
                        pid = int((cwd / (label + ".pid")).read_text())
                        process = win32api.OpenProcess(win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION,
                                                       False, pid)
                        handles.callback(process.Close)
                        self.assertTrue(win32job.IsProcessInJob(process, job.windows_job.job), label)
                        processes.append(process)
                    self.assertEqual((await jobs.stop(job, "interrupted")).state, "interrupted")
                    for process in processes:
                        self.assertEqual(win32event.WaitForSingleObject(process, 0), win32event.WAIT_OBJECT_0)
                await asyncio.sleep(3.1)
                self.assertFalse(list(cwd.glob("*-late")))
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_job_closes_child_and_grandchild(self):
        from gemini_bridge.windows_jobs import contained
        with tempfile.TemporaryDirectory() as folder:
            started = Path(folder, "started")
            late = Path(folder, "late")
            child = "from pathlib import Path; import time; Path('started').touch(); time.sleep(1); Path('late').touch()"
            parent = "import subprocess,sys; subprocess.run([sys.executable,'-c',sys.argv[1]])"
            job, argv = contained([sys.executable, "-c", parent, child])
            with subprocess.Popen(argv, cwd=folder) as proc:
                try:
                    deadline = time.monotonic() + 12
                    while not started.exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(started.exists())
                finally:
                    job.Close()
                proc.wait(5)
            time.sleep(1.1)
            self.assertFalse(late.exists())

    def test_junction(self):
        from gemini_bridge.platform_files import open_read
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            outside = base / "outside"
            outside.mkdir()
            (outside / "file").write_bytes(b"keep")
            junction = base / "junction"
            subprocess.run([os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                           check=True, capture_output=True)
            try:
                with self.assertRaises(PermissionError):
                    open_read(junction / "file")
            finally:
                junction.rmdir()

    def test_atomic_publish(self):
        from gemini_bridge.platform_files import windows_move
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            protected = base / "original.txt"
            protected.write_bytes(b"keep")
            source = base / "stage"
            source.write_bytes(b"new")
            with self.assertRaises(FileExistsError):
                windows_move(source, protected, False)
            self.assertEqual(protected.read_bytes(), b"keep")
            windows_move(source, protected, True)
            self.assertEqual(protected.read_bytes(), b"new")

    def test_delete_file_preview_and_trash_modified_file(self):
        from gemini_bridge.project_registry import Projects
        from gemini_bridge.project_trash import ProjectTrash

        trashed = []
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            project_dir = base / "repo"
            state_dir = base / "state"
            project_dir.mkdir()
            state_dir.mkdir()
            target = project_dir / "edited.txt"
            target.write_text("v1", encoding="utf-8")
            time.sleep(0.05)
            target.write_text("v2-modified", encoding="utf-8")

            config = state_dir / "projects.json"
            config.write_text(json.dumps({
                "default": "demo",
                "projects": {"demo": {"root": str(project_dir), "instructions": [], "tasks": {}}},
            }), encoding="utf-8")
            with (
                patch.object(Path, "home", return_value=base / "fake-home"),
                patch.dict(os.environ, {"LOCALAPPDATA": str(base / "local"), "APPDATA": str(base / "roaming")}),
            ):
                projects = Projects(config, base, state_dir)
                trash = ProjectTrash(projects, trash=lambda p, parent: trashed.append((p, parent)))

                preview = trash.run("edited.txt", "preview", None, None, None)
                self.assertEqual(preview["state"], "awaiting_confirmation")
                result = trash.run("edited.txt", "trash", preview["confirmation_token"], None, None)
                self.assertEqual(result["state"], "trashed")
                self.assertEqual(trashed, [(target.resolve(), None)])

                preview2 = trash.run("edited.txt", "preview", None, None, None)
                target.write_text("v3-changed-after-preview", encoding="utf-8")
                with self.assertRaises(ValueError):
                    trash.run("edited.txt", "trash", preview2["confirmation_token"], None, None)

    def test_powershell_job_skips_join_shell_for_legacy_powershell_and_keeps_for_pwsh(self):
        from gemini_bridge.windows_jobs import powershell_job

        with patch("gemini_bridge.windows_jobs._resolve_powershell", return_value=r"C:\Windows\System32\powershell.exe"):
            handle, wrapped = powershell_job("Write-Output 'ok'")
            try:
                self.assertTrue(handle.direct)
                self.assertEqual(wrapped[0], r"C:\Windows\System32\powershell.exe")
                self.assertNotIn("gemini_bridge.windows_jobs", wrapped)
                self.assertNotIn("gemini_bridge.windows_shell", wrapped)
                self.assertNotIn("--join-shell", wrapped[-1])
                self.assertNotIn("FromBase64String", wrapped[-1])
                self.assertIsNone(handle.temp_path)
            finally:
                handle.close()

            curly_handle, curly_wrapped = powershell_job("Write-Output 'a\u2019b'")
            try:
                self.assertIsNotNone(curly_handle.temp_path)
                self.assertNotIn("FromBase64String", curly_wrapped[-1])
            finally:
                curly_handle.close()

        with patch("gemini_bridge.windows_jobs._resolve_powershell", return_value=r"C:\Program Files\PowerShell\7\pwsh.exe"):
            handle, wrapped = powershell_job("Write-Output 'ok'")
            try:
                self.assertFalse(handle.direct)
                self.assertIn("gemini_bridge.windows_shell", wrapped)
                self.assertIn("--join-shell", wrapped[-1])
                self.assertIsNone(handle.temp_path)
            finally:
                handle.close()

    def test_direct_process_background_early_exit_and_tree_stop(self):
        import win32api
        import win32con
        import win32event
        import win32job
        from contextlib import ExitStack
        from gemini_bridge.command_runtime import CommandJobs

        async def run(cwd):
            jobs = CommandJobs()
            try:
                t0 = time.monotonic()
                with patch.dict(os.environ, {"GEMINI_BRIDGE_WINDOWS_SHELL": "cmd"}):
                    fast_fail = await jobs.run("echo boom 1>&2 & exit /b 9", cwd, "owner", "project", 15, True)
                self.assertEqual(fast_fail.state, "failed")
                self.assertEqual(fast_fail.exit_code, 9)
                self.assertIn("boom", fast_fail.stderr_tail)
                self.assertLess(time.monotonic() - t0, 5.0)

                (cwd / "child.py").write_text(
                    "import os, time; from pathlib import Path; Path('child.pid').write_text(str(os.getpid())); "
                    "time.sleep(4); Path('child-late').touch()", encoding="utf-8")
                python = sys.executable.replace("'", "''")
                script = (
                    "[IO.File]::WriteAllText((Join-Path $pwd 'shell.pid'), [string]$PID); "
                    f"& '{python}' child.py; Set-Content shell-late late"
                )
                result = await jobs.run(script, cwd, "owner", "project", 1, True)
                job = jobs.lookup(result.job_id, "owner")
                async with asyncio.timeout(20):
                    while not (cwd / "child.pid").is_file():
                        self.assertFalse(job.done.is_set(), job.result().stderr_tail)
                        await asyncio.sleep(.03)
                with ExitStack() as handles:
                    processes = []
                    for label in ("shell", "child"):
                        pid = int((cwd / (label + ".pid")).read_text())
                        process = win32api.OpenProcess(
                            win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION, False, pid
                        )
                        handles.callback(process.Close)
                        self.assertTrue(win32job.IsProcessInJob(process, job.windows_job.job), label)
                        processes.append(process)
                    self.assertEqual((await jobs.stop(job, "interrupted")).state, "interrupted")
                    for process in processes:
                        self.assertEqual(win32event.WaitForSingleObject(process, 0), win32event.WAIT_OBJECT_0)
                await asyncio.sleep(3.1)
                self.assertFalse(list(cwd.glob("*-late")))
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_windows_cmd_shell_option(self):
        from gemini_bridge.command_runtime import CommandJobs
        from gemini_bridge.windows_jobs import powershell_job

        async def run(cwd):
            jobs = CommandJobs()
            try:
                with patch.dict(os.environ, {"GEMINI_BRIDGE_WINDOWS_SHELL": "cmd"}):
                    handle, argv = powershell_job("echo cmd-ok")
                    try:
                        self.assertTrue(handle.direct)
                        self.assertTrue(os.path.basename(argv[0]).casefold().startswith("cmd"))
                    finally:
                        handle.close()

                    res = await jobs.run("echo cmd-ok", cwd, "owner", "project", 15, False)
                    self.assertEqual(res.exit_code, 0, res.stderr_tail)
                    self.assertIn("cmd-ok", res.stdout_tail)

                    # 多行脚本自动回落 PowerShell 执行
                    ml_handle, ml_argv = powershell_job("Write-Output 'ps-one'\nWrite-Output 'ps-two'")
                    try:
                        self.assertIn("powershell", os.path.basename(ml_argv[0]).casefold())
                    finally:
                        ml_handle.close()
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_powershell_long_command_runs_and_cleans_temp_file(self):
        from gemini_bridge.command_runtime import CommandJobs
        from gemini_bridge.windows_jobs import INLINE_COMMAND_MAX_CHARS

        long_cmd = ("# " + ("a" * (INLINE_COMMAND_MAX_CHARS + 1500)) + "\n") + "Write-Output 'LONG_CMD_OK'; exit 3"

        async def run(cwd):
            cmd_tmp = cwd / "cmdtmp"
            cmd_tmp.mkdir()
            jobs = CommandJobs()
            try:
                with patch.object(tempfile, "tempdir", str(cmd_tmp)):
                    result = await jobs.run(long_cmd, cwd, "connection", "project", 20, False)
                self.assertEqual(result.exit_code, 3, result.stderr_tail)
                self.assertIn("LONG_CMD_OK", result.stdout_tail)
                self.assertEqual(list(cmd_tmp.glob("gb-cmd-*")), [])
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_pooled_shell_reuses_worker_isolates_env_and_handles_exit_and_eof(self):
        from gemini_bridge.command_runtime import CommandJobs

        async def run(cwd):
            jobs = CommandJobs()
            try:
                # 1. 连续多条命令复用同一 $PID，覆盖 UTF-8、无尾换行、非零外部退出码 + stderr、非终止报错和 throw
                r1 = await jobs.run("Write-Output \"PID=$PID CN=本机命令\"", cwd, "conn-a", "project", 20, False)
                self.assertEqual(r1.exit_code, 0, r1.stderr_tail)
                self.assertIn("CN=本机命令", r1.stdout_tail)
                pid1 = next(line.split()[0].split("=")[1] for line in r1.stdout_tail.splitlines() if line.startswith("PID="))

                r2 = await jobs.run("[Console]::Write(\"no-nl-$PID\")", cwd, "conn-a", "project", 20, False)
                self.assertEqual(r2.exit_code, 0, r2.stderr_tail)
                self.assertEqual(r2.stdout_tail, f"no-nl-{pid1}")

                r3 = await jobs.run("cmd.exe /c \"echo ext-out & echo ext-err 1>&2 & exit /b 5\"", cwd, "conn-a", "project", 20, False)
                self.assertEqual(r3.exit_code, 5)
                self.assertIn("ext-out", r3.stdout_tail)
                self.assertIn("ext-err", r3.stderr_tail)

                missing = cwd / "definitely_missing_gb_xyz_999"
                r4 = await jobs.run(f"Get-Item '{missing}'", cwd, "conn-a", "project", 20, False)
                self.assertEqual(r4.exit_code, 1)
                self.assertTrue(r4.stderr_tail.strip())

                r5 = await jobs.run("throw 'pool-boom'", cwd, "conn-a", "project", 20, False)
                self.assertEqual(r5.exit_code, 1)
                self.assertIn("pool-boom", r5.stderr_tail)

                # 2. 验证环境变量隔离（reply_env 与用户命令写入的 $env:LEAK）与子进程 stdin EOF
                def prep(_cid, cmd):
                    return cmd, {"GB_REPLY_TOKEN": "secret-123"}

                r6 = await jobs.run(
                    "Write-Output \"PID=$PID TOK=$env:GB_REPLY_TOKEN\"; $env:GB_LEAK='bad'",
                    cwd, "conn-a", "project", 20, False, prepare_command=prep,
                )
                self.assertEqual(r6.exit_code, 0, r6.stderr_tail)
                self.assertIn(f"PID={pid1} TOK=secret-123", r6.stdout_tail)

                py = sys.executable.replace("'", "''")
                r7 = await jobs.run(
                    f"Write-Output \"PID=$PID TOK=$env:GB_REPLY_TOKEN LEAK=$env:GB_LEAK\"; & '{py}' -c \"import sys; print('STDIN=' + str(len(sys.stdin.read())))\"",
                    cwd, "conn-b", "project", 20, False,
                )
                self.assertEqual(r7.exit_code, 0, r7.stderr_tail)
                self.assertIn(f"PID={pid1} TOK= LEAK=", r7.stdout_tail)
                self.assertIn("STDIN=0", r7.stdout_tail)

                # 3. 显式 exit 7 精确透传退出码，后续命令自动新建 worker
                r8 = await jobs.run("Write-Output 'bye'; exit 7", cwd, "conn-a", "project", 20, False)
                self.assertEqual(r8.exit_code, 7)
                self.assertIn("bye", r8.stdout_tail)

                r9 = await jobs.run("Write-Output \"PID=$PID\"", cwd, "conn-a", "project", 20, False)
                self.assertEqual(r9.exit_code, 0, r9.stderr_tail)
                pid2 = r9.stdout_tail.strip().split("=")[1]
                self.assertNotEqual(pid2, pid1)
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_pooled_shell_concurrent_and_disable_toggle(self):
        from gemini_bridge.command_runtime import CommandJobs

        async def run(cwd):
            jobs = CommandJobs()
            try:
                r1, r2 = await asyncio.gather(
                    jobs.run("Start-Sleep -Milliseconds 400; Write-Output $PID", cwd, "owner", "project", 20, False),
                    jobs.run("Start-Sleep -Milliseconds 400; Write-Output $PID", cwd, "owner", "project", 20, False),
                )
                self.assertEqual(r1.exit_code, 0, r1.stderr_tail)
                self.assertEqual(r2.exit_code, 0, r2.stderr_tail)
                self.assertNotEqual(r1.stdout_tail.strip(), r2.stdout_tail.strip())

                with patch.dict(os.environ, {"GEMINI_BRIDGE_WINDOWS_SHELL_POOL": "0"}):
                    d1 = await jobs.run("Write-Output $PID", cwd, "owner", "project", 20, False)
                    d2 = await jobs.run("Write-Output $PID", cwd, "owner", "project", 20, False)
                self.assertEqual(d1.exit_code, 0, d1.stderr_tail)
                self.assertEqual(d2.exit_code, 0, d2.stderr_tail)
                self.assertNotEqual(d1.stdout_tail.strip(), d2.stdout_tail.strip())
            finally:
                await jobs.shutdown()

        with tempfile.TemporaryDirectory() as folder:
            asyncio.run(run(Path(folder)))

    def test_pooled_shell_prewarm_three_workers_logs_and_replenishes(self):
        import logging
        from gemini_bridge.call_log import CALL_LOGGER_NAME
        from gemini_bridge.command_runtime import CommandJobs

        messages: list[str] = []

        class MemoryHandler(logging.Handler):
            def emit(self, record):
                messages.append(record.getMessage())

        logger = logging.getLogger(CALL_LOGGER_NAME)
        old_level = logger.level
        old_handlers = list(logger.handlers)
        handler = MemoryHandler()
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        async def run(cwd):
            jobs = CommandJobs()
            try:
                task = jobs.start_background_prewarm()
                self.assertIsNotNone(task)
                ready = await task
                self.assertEqual(ready, 3)
                prewarmed_pids = {w.proc.pid for w in jobs._windows_pool._idle if w.proc is not None}
                self.assertEqual(len(prewarmed_pids), 3)
                self.assertTrue(any("[SHELL-POOL]" in m and "ready=3/3" in m for m in messages), messages)

                # 并发运行 3 条命令，直接命中预热的 3 个常驻进程
                results = await asyncio.gather(
                    jobs.run("Start-Sleep -Milliseconds 300; Write-Output $PID", cwd, "owner", "project", 20, False),
                    jobs.run("Start-Sleep -Milliseconds 300; Write-Output $PID", cwd, "owner", "project", 20, False),
                    jobs.run("Start-Sleep -Milliseconds 300; Write-Output $PID", cwd, "owner", "project", 20, False),
                )
                used_pids = {int(r.stdout_tail.strip()) for r in results}
                self.assertEqual(used_pids, prewarmed_pids)

                # 并发 3 条命令，其中 1 条 exit 7、另 2 条仍在运行，补齐后不应反杀另外 2 个健康进程
                mixed = await asyncio.gather(
                    jobs.run("Start-Sleep -Milliseconds 500; Write-Output $PID", cwd, "owner", "project", 20, False),
                    jobs.run("Start-Sleep -Milliseconds 500; Write-Output $PID", cwd, "owner", "project", 20, False),
                    jobs.run("exit 7", cwd, "owner", "project", 20, False),
                )
                self.assertEqual(mixed[2].exit_code, 7)
                healthy_pids = {int(mixed[0].stdout_tail.strip()), int(mixed[1].stdout_tail.strip())}
                self.assertEqual(len(healthy_pids), 2)
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if len(jobs._windows_pool._idle) == 3 and not jobs._windows_pool._prewarm_tasks:
                        break
                    await asyncio.sleep(0.05)
                final_pids = {w.proc.pid for w in jobs._windows_pool._idle if w.proc is not None}
                self.assertEqual(len(final_pids), 3)
                self.assertTrue(healthy_pids.issubset(final_pids), (healthy_pids, final_pids))

                # 目录失效时 Set-Location -ErrorAction Stop 必须报错且不得在 %TEMP% 中静默执行
                missing_cwd = cwd / "deleted_dir_gb_check"
                marker = cwd / "should_not_exist.txt"
                bad_res = await jobs.run(
                    f"Set-Content -LiteralPath '{marker}' -Value 'ran'",
                    missing_cwd, "owner", "project", 20, False,
                )
                self.assertEqual(bad_res.exit_code, 1)
                self.assertFalse(marker.exists())
                self.assertTrue(bad_res.stderr_tail.strip())
            finally:
                await jobs.shutdown()
                self.assertEqual(len(jobs._windows_pool._idle), 0)

        try:
            with tempfile.TemporaryDirectory() as folder:
                asyncio.run(run(Path(folder)))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
            for h in old_handlers:
                if h not in logger.handlers:
                    logger.addHandler(h)
