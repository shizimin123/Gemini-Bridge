"""Regression tests for plugin pins, Win32 ctypes safety, tunnels, Desktop UI, runtimes, and macOS reveal."""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from gemini_bridge import cli as bridge_cli
from gemini_bridge import command_runtime
from gemini_bridge import desktop_ui
from gemini_bridge import local_runtime
from gemini_bridge import path_reveal
from gemini_bridge import power_tools
from gemini_bridge import project_tasks
from gemini_bridge import window_screenshot
from gemini_bridge.settings import read_json, write_json


REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_check_module():
    spec = importlib.util.spec_from_file_location("gemini_bridge_scripts_check", REPO_ROOT / "scripts" / "check.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PluginVersionPinTests(unittest.TestCase):
    def test_repo_plugin_pins_match_backend_version(self):
        check_mod = _load_check_module()
        check_mod.check_plugin_version_pins(REPO_ROOT)

    def test_check_rejects_stale_or_missing_plugin_pin(self):
        check_mod = _load_check_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "backend").mkdir()
            (root / "backend" / "pyproject.toml").write_text(
                '[project]\nname = "gemini-bridge"\nversion = "0.2.2"\n',
                encoding="utf-8",
            )
            plugin_dir = root / "plugins" / "demo"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "pyproject.toml").write_text(
                '[project]\nname = "gemini-bridge-demo"\ndependencies = ["gemini-bridge>=0.1,<0.2"]\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "incompatible with backend version"):
                check_mod.check_plugin_version_pins(root)

            (plugin_dir / "pyproject.toml").write_text(
                '[project]\nname = "gemini-bridge-demo"\ndependencies = ["Pillow>=11,<13"]\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "missing a gemini-bridge dependency pin"):
                check_mod.check_plugin_version_pins(root)

            (plugin_dir / "pyproject.toml").write_text(
                '[project]\nname = "gemini-bridge-demo"\ndependencies = ["gemini-bridge>=0.2,<0.3"]\n',
                encoding="utf-8",
            )
            check_mod.check_plugin_version_pins(root)


class Win32CtypesSafetyTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows-only ctypes signature checks")
    def test_dedicated_windll_instances_and_explicit_signatures(self):
        # Desktop SingleInstanceGuard kernel32
        d_k32 = desktop_ui._win32_kernel32()
        self.assertIsNot(d_k32, ctypes.windll.kernel32)
        self.assertEqual(d_k32.CreateMutexW.restype, wintypes.HANDLE)
        self.assertEqual(tuple(d_k32.CreateMutexW.argtypes), (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR))
        self.assertEqual(d_k32.CloseHandle.restype, wintypes.BOOL)
        self.assertEqual(tuple(d_k32.CloseHandle.argtypes), (wintypes.HANDLE,))

        # CLI kernel32 + ntdll
        c_k32 = bridge_cli._win32_kernel32()
        self.assertIsNot(c_k32, ctypes.windll.kernel32)
        self.assertEqual(c_k32.OpenProcess.restype, wintypes.HANDLE)
        self.assertEqual(tuple(c_k32.OpenProcess.argtypes), (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD))
        self.assertEqual(c_k32.QueryFullProcessImageNameW.restype, wintypes.BOOL)
        self.assertEqual(c_k32.TerminateProcess.restype, wintypes.BOOL)
        self.assertEqual(c_k32.WaitForSingleObject.restype, wintypes.DWORD)
        self.assertEqual(c_k32.CloseHandle.restype, wintypes.BOOL)
        c_nt = bridge_cli._win32_ntdll()
        self.assertEqual(c_nt.NtQueryInformationProcess.restype, ctypes.c_long)

        # Window screenshot kernel32/user32/dwmapi
        w_k32 = window_screenshot._win32_kernel32()
        self.assertIsNot(w_k32, ctypes.windll.kernel32)
        self.assertEqual(w_k32.OpenProcess.restype, wintypes.HANDLE)
        self.assertEqual(w_k32.CloseHandle.restype, wintypes.BOOL)
        w_u32 = window_screenshot._win32_user32()
        self.assertIsNot(w_u32, ctypes.windll.user32)
        self.assertEqual(w_u32.GetShellWindow.restype, wintypes.HWND)
        self.assertEqual(w_u32.PrintWindow.restype, wintypes.BOOL)
        w_dwm = window_screenshot._win32_dwmapi()
        self.assertIsNot(w_dwm, ctypes.windll.dwmapi)
        self.assertEqual(w_dwm.DwmGetWindowAttribute.restype, ctypes.c_long)


class TunnelReliabilityTests(unittest.TestCase):
    def test_quick_tunnel_oserror_falls_back_and_surfaces_both_errors(self):
        ssh_proc = MagicMock()
        ssh_proc.pid = 22222
        ssh_proc.poll.return_value = None
        ssh_proc.stdout.read1.side_effect = [
            b"https://demo-abc.lhr.life tunneled\n",
            b"",
        ]
        # 1) OSError launching cloudflared triggers localhost.run fallback cleanly.
        with (
            patch("gemini_bridge.cli._find_cloudflared", return_value="/broken/cloudflared"),
            patch("gemini_bridge.cli._find_ssh", return_value="/usr/bin/ssh"),
            patch("gemini_bridge.cli._attach_windows_kill_on_close_job", return_value=None),
            patch("gemini_bridge.cli.subprocess.Popen", side_effect=[OSError("bad binary"), ssh_proc]),
        ):
            origin, proc = bridge_cli.start_quick_tunnel_process(47645, provider="auto")
            self.assertEqual(origin, "https://demo-abc.lhr.life")
            self.assertIs(proc, ssh_proc)

        # 2) When both Cloudflare and localhost.run fail, both error messages are preserved.
        with (
            patch("gemini_bridge.cli._start_cloudflare_quick_tunnel_process", side_effect=OSError("cf exec failed")),
            patch("gemini_bridge.cli._find_ssh", return_value="/usr/bin/ssh"),
            patch("gemini_bridge.cli.start_ssh_tunnel_process", side_effect=ValueError("ssh handshake refused")),
        ):
            with self.assertRaises(ValueError) as ctx:
                bridge_cli.start_quick_tunnel_process(47645, provider="auto")
            msg = str(ctx.exception)
            self.assertIn("cf exec failed", msg)
            self.assertIn("ssh handshake refused", msg)

    def test_named_tunnel_joins_drain_before_reporting_early_exit(self):
        # Simulate output arriving slightly after proc.poll() reports non-None.
        class DelayedStdout:
            def __init__(self):
                self._calls = 0

            def read1(self, _size):
                self._calls += 1
                if self._calls == 1:
                    time.sleep(0.08)
                    return b"ERR invalid tunnel credentials token\n"
                return b""

        fake_proc = MagicMock()
        fake_proc.pid = 33333
        fake_proc.poll.return_value = 1
        fake_proc.returncode = 1
        fake_proc.stdout = DelayedStdout()

        with (
            patch("gemini_bridge.cli._find_cloudflared", return_value="/usr/bin/cloudflared"),
            patch("gemini_bridge.cli._find_external_cloudflared_pids", return_value=[]),
            patch("gemini_bridge.cli._attach_windows_kill_on_close_job", return_value=None),
            patch("gemini_bridge.cli.subprocess.Popen", return_value=fake_proc),
        ):
            with self.assertRaises(ValueError) as ctx:
                bridge_cli.start_named_tunnel_process("tok-123", "https://mcp.example.com", 47645)
            self.assertIn("invalid tunnel credentials token", str(ctx.exception))

    def test_find_cloudflared_checks_local_bin_on_posix(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            cf = fake_home / ".local" / "bin" / "cloudflared"
            cf.parent.mkdir(parents=True)
            cf.write_text("#!/bin/sh\n", encoding="utf-8")
            cf.chmod(0o755)
            with (
                patch("gemini_bridge.cli.shutil.which", return_value=None),
                patch("gemini_bridge.cli.os.name", "posix"),
                patch("gemini_bridge.cli.Path.home", return_value=fake_home),
                patch.dict(os.environ, {"GEMINI_BRIDGE_BIN_DIR": ""}, clear=False),
            ):
                self.assertEqual(bridge_cli._find_cloudflared(), str(cf))

    def test_is_managed_tunnel_pid_protects_unrelated_ssh_sessions(self):
        # POSIX branch: ssh without localhost.run in cmdline must NEVER match.
        with (
            patch("gemini_bridge.cli.os.name", "posix"),
            patch("gemini_bridge.cli.sys.platform", "darwin"),
            patch(
                "gemini_bridge.cli.subprocess.run",
                return_value=SimpleNamespace(returncode=0, stdout="/usr/bin/ssh\n"),
            ),
            patch("gemini_bridge.cli._process_cmdline", return_value="ssh alice@prod.internal"),
        ):
            self.assertFalse(bridge_cli._is_managed_tunnel_pid(99991, "ssh"))

        # POSIX branch: ssh with localhost.run AND matching start token matches.
        with (
            patch("gemini_bridge.cli.os.name", "posix"),
            patch("gemini_bridge.cli.sys.platform", "darwin"),
            patch(
                "gemini_bridge.cli.subprocess.run",
                return_value=SimpleNamespace(returncode=0, stdout="ssh\n"),
            ),
            patch("gemini_bridge.cli._process_cmdline", return_value="ssh -R 80:127.0.0.1:47645 nokey@localhost.run"),
            patch("gemini_bridge.cli._process_start_token", return_value="Mon Dec 14 10:00:00 2026"),
        ):
            self.assertTrue(
                bridge_cli._is_managed_tunnel_pid(99991, "ssh", expected_started_at="Mon Dec 14 10:00:00 2026")
            )
            self.assertFalse(
                bridge_cli._is_managed_tunnel_pid(99991, "ssh", expected_started_at="Mon Dec 14 09:00:00 2026")
            )

    @unittest.skipUnless(os.name == "nt", "Windows-only live process cmdline/start-token check")
    def test_win32_ssh_pid_verification_checks_cmdline_and_start_token(self):
        fake_k32 = MagicMock()
        fake_k32.OpenProcess.return_value = 1234
        fake_k32.CloseHandle.return_value = 1

        def fill_ssh_image(_handle, _flags, buf, _size_ref):
            buf.value = r"C:\Windows\System32\OpenSSH\ssh.exe"
            return 1

        fake_k32.QueryFullProcessImageNameW.side_effect = fill_ssh_image
        with (
            patch("gemini_bridge.cli._win32_kernel32", return_value=fake_k32),
            patch("gemini_bridge.cli._win32_process_cmdline_from_handle", return_value="ssh user@workstation"),
            patch("gemini_bridge.cli._win32_process_start_token_from_handle", return_value="134000000"),
        ):
            self.assertFalse(bridge_cli._is_managed_tunnel_pid(44444, "ssh"))

        with (
            patch("gemini_bridge.cli._win32_kernel32", return_value=fake_k32),
            patch(
                "gemini_bridge.cli._win32_process_cmdline_from_handle",
                return_value="ssh -R 80:127.0.0.1:47645 nokey@localhost.run",
            ),
            patch("gemini_bridge.cli._win32_process_start_token_from_handle", return_value="134000000"),
        ):
            self.assertTrue(bridge_cli._is_managed_tunnel_pid(44444, "ssh", expected_started_at="134000000"))
            self.assertFalse(bridge_cli._is_managed_tunnel_pid(44444, "ssh", expected_started_at="999999999"))


class DesktopControllerAndLifecycleTests(unittest.TestCase):
    def test_app_cli_wires_approval_wait_and_tunnel_provider(self):
        captured = {}

        class FakeGuard:
            def __init__(self, _d):
                pass

            def acquire(self):
                return True

            def release(self):
                pass

        class FakeController:
            def __init__(self, _d, cfg):
                captured["cfg"] = cfg

            def start(self, cfg):
                captured["started"] = cfg

            def stop(self):
                pass

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("gemini_bridge.cli.state_dir", return_value=Path(tmp)),
            patch("gemini_bridge.desktop_ui.SingleInstanceGuard", FakeGuard),
            patch("gemini_bridge.desktop_ui.ServiceController", FakeController),
            patch("gemini_bridge.desktop_ui.run_desktop_companion"),
        ):
            bridge_cli.main(["app", "--approval-wait", "12.5", "--tunnel-provider", "localhost.run"])

        self.assertEqual(captured["cfg"]["approvalWait"], 12.5)
        self.assertEqual(captured["cfg"]["tunnelProvider"], "localhost.run")

    def test_tunnel_warning_exposed_in_status_and_desktop_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            ctrl = desktop_ui.ServiceController(state)
            api = desktop_ui.DesktopBridgeApi(state, controller=ctrl)
            self.assertEqual(ctrl.status()["tunnelWarning"], "")
            self.assertEqual(api.get_desktop_info()["tunnelWarning"], "")

            proc = MagicMock()
            proc.poll.return_value = None
            proc._gb_tunnel_warning = "Detected other cloudflared process(es) (PID: 4242)."
            ctrl._tunnel_proc = proc
            self.assertEqual(ctrl.status()["tunnelWarning"], proc._gb_tunnel_warning)
            self.assertEqual(api.get_desktop_info()["tunnelWarning"], proc._gb_tunnel_warning)

            # Standalone managed_state path also surfaces tunnelWarning.
            standalone_api = desktop_ui.DesktopBridgeApi(
                state, managed_state={"tunnelWarning": "Standalone warning"}
            )
            self.assertEqual(standalone_api.get_desktop_info()["tunnelWarning"], "Standalone warning")

    def test_restart_reuses_ephemeral_port_and_tunnel_when_default_port_occupied(self):
        import socket as std_socket

        proc = MagicMock()
        proc.poll.return_value = None
        proc._gb_tunnel_warning = ""
        run_ports = []
        run_started = threading.Event()
        second_started = threading.Event()

        def fake_cli_run(directory, args, *, mode=None, on_ready=None, stop_event=None, external_tunnel=None):
            run_ports.append((args.port, external_tunnel[0] if external_tunnel else None))
            svc = SimpleNamespace(should_exit=False)
            if on_ready:
                on_ready(external_tunnel[0], svc, "/mcp", args.auth)
            if len(run_ports) == 1:
                run_started.set()
            else:
                second_started.set()
            while not stop_event.is_set() and not svc.should_exit:
                stop_event.wait(0.02)

        # Hold an ephemeral "default" port occupied so ServiceController must pick a different ephemeral port.
        blocker = std_socket.socket(std_socket.AF_INET, std_socket.SOCK_STREAM)
        opt = std_socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else std_socket.SO_REUSEADDR
        blocker.setsockopt(std_socket.SOL_SOCKET, opt, 1)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        blocked_default = blocker.getsockname()[1]

        try:
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.dict(os.environ, {"GEMINI_BRIDGE_PORT": "", "GEMINI_BRIDGE_TUNNEL_TOKEN": ""}, clear=False),
                patch("gemini_bridge.settings.port_number", side_effect=lambda p=None: blocked_default if p is None else p),
                patch(
                    "gemini_bridge.cli.start_quick_tunnel_process",
                    return_value=("https://reuse-me.trycloudflare.com", proc),
                ) as start_tunnel_mock,
                patch("gemini_bridge.cli.stop_tunnel_process") as stop_tunnel_mock,
                patch("gemini_bridge.cli.run", side_effect=fake_cli_run),
            ):
                ctrl = desktop_ui.ServiceController(Path(tmp), {"tunnelProvider": "cloudflare", "approvalWait": 7.0})
                try:
                    self.assertTrue(ctrl.start({"mode": "tunnel", "port": None})["ok"])
                    self.assertTrue(run_started.wait(3))
                    first_port = run_ports[0][0]
                    self.assertIsNotNone(first_port)
                    self.assertNotEqual(first_port, blocked_default)
                    self.assertEqual(start_tunnel_mock.call_count, 1)
                    self.assertEqual(start_tunnel_mock.call_args.kwargs.get("provider"), "cloudflare")

                    # Restart must probe first_port first and reuse the live tunnel (no second start_quick_tunnel_process).
                    self.assertTrue(ctrl.restart()["ok"])
                    self.assertTrue(second_started.wait(3))
                    self.assertEqual(len(run_ports), 2)
                    self.assertEqual(run_ports[1][0], first_port)
                    self.assertEqual(start_tunnel_mock.call_count, 1)
                    stopped_procs = [c.args[0] for c in stop_tunnel_mock.call_args_list if c.args and c.args[0] is not None]
                    self.assertEqual(stopped_procs, [])
                finally:
                    ctrl.stop()
        finally:
            blocker.close()

    def test_unexpected_tunnel_exit_transitions_controller_to_error_and_clears_proc(self):
        proc = MagicMock()
        poll_state = {"code": None}
        proc.poll.side_effect = lambda: poll_state["code"]
        proc._gb_tunnel_warning = ""
        entered_run = threading.Event()
        release_run = threading.Event()

        def fake_cli_run(directory, args, *, mode=None, on_ready=None, stop_event=None, external_tunnel=None):
            svc = SimpleNamespace(should_exit=False)
            if on_ready:
                on_ready(external_tunnel[0], svc, "/mcp", args.auth)
            entered_run.set()
            release_run.wait(3)

        stop_calls = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"GEMINI_BRIDGE_TUNNEL_TOKEN": ""}, clear=False),
            patch(
                "gemini_bridge.cli.start_quick_tunnel_process",
                return_value=("https://drop.trycloudflare.com", proc),
            ),
            patch("gemini_bridge.cli.stop_tunnel_process", side_effect=lambda p: stop_calls.append(p) if p else None),
            patch("gemini_bridge.cli.run", side_effect=fake_cli_run),
        ):
            ctrl = desktop_ui.ServiceController(Path(tmp))
            try:
                self.assertTrue(ctrl.start({"mode": "tunnel", "port": 47645})["ok"])
                self.assertTrue(entered_run.wait(3))
                # Simulate tunnel dying mid-session while user did NOT stop the service.
                poll_state["code"] = 2
                release_run.set()
                for _ in range(60):
                    if ctrl.status()["lifecycle"] == "error":
                        break
                    time.sleep(0.05)
                st = ctrl.status()
                self.assertEqual(st["lifecycle"], "error")
                self.assertIn("exit code 2", st["error"])
                self.assertIsNone(ctrl._tunnel_proc)
                self.assertIn(proc, stop_calls)
            finally:
                ctrl.stop()

    def test_cli_run_watch_thread_exits_when_run_finishes_with_live_external_tunnel(self):
        live_proc = MagicMock()
        live_proc.poll.return_value = None
        fake_svc = MagicMock()
        fake_svc.run.return_value = None

        import socket as std_socket

        with std_socket.socket(std_socket.AF_INET, std_socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]

        args = SimpleNamespace(
            command="tunnel",
            mode="tunnel",
            auth="oauth",
            origin=None,
            tunnel_token=None,
            port=free_port,
            no_plugins=True,
            plugin=None,
            enable_power=False,
            approval_wait=None,
            tunnel_provider=None,
        )
        before_threads = {t.ident for t in threading.enumerate()}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("gemini_bridge.service.server", return_value=fake_svc),
        ):
            bridge_cli.run(
                Path(tmp),
                args,
                mode="tunnel",
                external_tunnel=("https://keepalive.trycloudflare.com", live_proc),
            )
            time.sleep(0.05)
            after_threads = {t.ident for t in threading.enumerate()}
            self.assertEqual(after_threads - before_threads, set())


class RuntimeAndPluginCleanupTests(unittest.IsolatedAsyncioTestCase):
    def test_local_run_close_resilient_to_rmtree_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = local_runtime.LocalRun(Path(tmp))
            with patch("gemini_bridge.local_runtime.shutil.rmtree", side_effect=PermissionError("AV lock")):
                run.close()
            self.assertTrue(run._closed)
            # Subsequent close is a safe no-op.
            run.close()
            shutil.rmtree(run.dir, ignore_errors=True)

    def test_project_tasks_watch_always_writes_status_and_pops_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = Path(tmp)
            runs = project_tasks.TaskRuns(MagicMock(), bridge)
            tag = "bridge-20261213-abcdef123456"
            meta = {
                "job_id": tag,
                "project": "demo",
                "checkout": str(bridge),
                "task": "build",
                "state": "running",
                "started_at": time.time(),
                "timeout_seconds": 5,
                "artifacts": str(bridge / "out"),
            }
            fake_proc = MagicMock()
            fake_proc.wait.return_value = 0
            fake_proc.returncode = 0
            fake_proc.windows_job = None
            fake_runtime = MagicMock()
            fake_runtime.close.side_effect = PermissionError("dir locked")
            entry = {"proc": fake_proc, "runtime": fake_runtime, "meta": meta, "reason": None}
            runs.active[tag] = entry

            runs._watch(entry)
            self.assertNotIn(tag, runs.active)
            saved = json.loads((runs.base / f"{tag}.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "succeeded")
            self.assertEqual(saved["exit_code"], 0)

    async def test_command_runtime_windows_watch_has_bounded_timeouts_and_tracks_tasks(self):
        jobs = command_runtime.CommandJobs()

        class StalledStream:
            async def read(self, _n):
                await asyncio.sleep(30)
                return b""

        class WedgedWindowsJob:
            def __init__(self):
                self.terminated = False
                self.closed = False

            def terminate(self):
                self.terminated = True

            def active_processes(self):
                return 1  # Never drops to 0.

            def close(self):
                self.closed = True

        fake_proc = SimpleNamespace(returncode=0, stdout=StalledStream(), stderr=StalledStream())
        win_job = WedgedWindowsJob()
        job = command_runtime.Job("j1", "cid1", "proj", Path("."), fake_proc, windows_job=win_job)
        jobs.jobs[job.id] = job

        with (
            patch.object(command_runtime, "WINDOWS_TERMINATE_TIMEOUT", 0.08),
            patch.object(command_runtime, "WINDOWS_DRAIN_TIMEOUT", 0.08),
        ):
            task = asyncio.create_task(jobs.watch(job))
            jobs._watch_tasks.add(task)
            task.add_done_callback(jobs._watch_tasks.discard)
            await asyncio.wait_for(task, timeout=1.5)

        self.assertTrue(win_job.terminated)
        self.assertTrue(win_job.closed)
        self.assertTrue(job.done.is_set())
        self.assertEqual(len(jobs._watch_tasks), 0)

    async def test_power_tools_registers_ctx_shutdown_hook(self):
        class FakeBackend:
            def capabilities(self):
                return {"shutdown": {"allowed": True, "reason": None}, "suspend": {"allowed": True, "reason": None}}

            def submit(self, _action):
                pass

        class FakeMCP:
            def tool(self, **_kwargs):
                return lambda fn: fn

        ctx = SimpleNamespace(shutdown=[])
        queue = power_tools.PowerQueue(FakeBackend(), grace=60, clock=lambda: 100.0)
        power_tools.add_power_tools(FakeMCP(), queue=queue, ctx=ctx)
        self.assertEqual(len(ctx.shutdown), 1)
        queue.request("shutdown", owner="c1")
        self.assertEqual(queue.current["state"], "pending")

        await ctx.shutdown[0]()
        self.assertTrue(queue.closed)
        self.assertEqual(queue.current["state"], "cancelled")

    async def test_godot_tools_registers_ctx_shutdown_and_windows_spawn(self):
        godot_plugin_root = REPO_ROOT / "plugins" / "godot"
        if str(godot_plugin_root) not in sys.path:
            sys.path.insert(0, str(godot_plugin_root))
        from gemini_bridge_godot import godot_tools

        class FakeMCP:
            def tool(self, **_kwargs):
                return lambda fn: fn

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = SimpleNamespace(shutdown=[])
            runner = godot_tools.add_godot_tools(FakeMCP(), root, root / "state", root / "out", ctx=ctx)
            self.assertEqual(len(ctx.shutdown), 1)
            await ctx.shutdown[0]()

            # Verify Windows spawn uses windows_jobs.contained and does not pass POSIX start_new_session=True.
            fake_job = MagicMock()
            fake_proc = MagicMock()
            fake_proc.pid = 7777
            fake_proc.poll.return_value = 0
            fake_proc.wait.return_value = 0
            fake_proc.stdout.read1.return_value = b""
            fake_proc.stderr.read1.return_value = b""

            fake_win_jobs = SimpleNamespace(
                contained=lambda cmd: (fake_job, ["wrapped", *cmd]),
                environment=lambda: {"PATH": ""},
            )
            with (
                patch.object(godot_tools.os, "name", "nt"),
                patch.dict(sys.modules, {"gemini_bridge.windows_jobs": fake_win_jobs}),
                patch.object(godot_tools.subprocess, "Popen", return_value=fake_proc) as popen_mock,
            ):
                session = runner.spawn(root, ["godot", "--headless"], False, 5.0)
                session.cleaned.wait(2)
                kwargs = popen_mock.call_args.kwargs
                self.assertNotIn("start_new_session", kwargs)
                self.assertIn("creationflags", kwargs)


class MacOSPathRevealTests(unittest.TestCase):
    def test_darwin_availability_and_show_target(self):
        with (
            patch.object(path_reveal.sys, "platform", "darwin"),
            patch.object(path_reveal.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("open", "osascript") else None),
        ):
            self.assertTrue(path_reveal.desktop_available())
            self.assertTrue(path_reveal.picker_available())

        with (
            patch.object(path_reveal.sys, "platform", "darwin"),
            patch.object(path_reveal.shutil, "which", return_value=None),
        ):
            self.assertFalse(path_reveal.desktop_available())
            self.assertFalse(path_reveal.picker_available())

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            sample = folder / "demo.txt"
            sample.write_text("hi", encoding="utf-8")

            with (
                patch.object(path_reveal.sys, "platform", "darwin"),
                patch.object(path_reveal.shutil, "which", return_value="/usr/bin/open"),
                patch.object(
                    path_reveal.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=0),
                ) as run_mock,
            ):
                res_file = path_reveal.show_target({"path": str(sample), "kind": "file"})
                self.assertTrue(res_file["revealed"])
                self.assertEqual(run_mock.call_args.args[0], ["/usr/bin/open", "-R", str(sample)])

                res_dir = path_reveal.show_target({"path": str(folder), "kind": "directory"})
                self.assertTrue(res_dir["revealed"])
                self.assertEqual(run_mock.call_args.args[0], ["/usr/bin/open", str(folder)])

    def test_darwin_pick_directory_select_and_cancel(self):
        with (
            patch.object(path_reveal.sys, "platform", "darwin"),
            patch.object(path_reveal.shutil, "which", return_value="/usr/bin/osascript"),
            patch.object(
                path_reveal.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout="/Users/demo/project/\n", stderr=""),
            ) as run_mock,
        ):
            picked = path_reveal.pick_directory()
            self.assertFalse(picked["cancelled"])
            self.assertEqual(picked["path"], str(Path("/Users/demo/project")))
            self.assertEqual(run_mock.call_args.args[0][0], "/usr/bin/osascript")

        with (
            patch.object(path_reveal.sys, "platform", "darwin"),
            patch.object(path_reveal.shutil, "which", return_value="/usr/bin/osascript"),
            patch.object(
                path_reveal.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=1, stdout="", stderr="execution error: User canceled. (-128)\n"),
            ),
        ):
            cancelled = path_reveal.pick_directory()
            self.assertTrue(cancelled["cancelled"])
            self.assertIsNone(cancelled["path"])


class InstallScriptsTests(unittest.TestCase):
    def test_install_ps1_has_exe_self_check_and_cmd_fallback(self):
        text = (REPO_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("gemini-bridge.cmd", text)
        self.assertIn("--version", text)
        self.assertIn("-m gemini_bridge.cli", text)

    def test_bootstrap_sh_resolve_latest_tag_supports_wget(self):
        text = (REPO_ROOT / "scripts" / "bootstrap.sh").read_text(encoding="utf-8")
        fn_start = text.index("resolve_latest_tag()")
        fn_body = text[fn_start:text.index("\n}", fn_start) + 2]
        self.assertIn("command -v wget", fn_body)
        self.assertIn("--spider", fn_body)


if __name__ == "__main__":
    unittest.main()
