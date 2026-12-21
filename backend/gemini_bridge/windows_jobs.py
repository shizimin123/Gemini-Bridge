"""Contain a Windows command and all descendants in a kill-on-close job."""
import asyncio
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32job
import win32pipe
import win32process

from .windows_shell import (
    CREATE_SUSPENDED,
    EXTENDED_STARTUPINFO_PRESENT,
    HANDLE_LIST,
    ProcessInfo,
    StartupInfoEx,
    _configure_kernel32,
    check,
)

INLINE_COMMAND_MAX_CHARS = 3000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
_INLINE_UNSAFE_CHARS = frozenset("\r\u2018\u2019\u201a\u201b")


def environment():
    keys = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP",
            "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
            "PROGRAMFILES(X86)", "PSMODULEPATH", "HOMEDRIVE", "HOMEPATH")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    return env | {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def supervisor_python():
    """Return an interpreter PowerShell waits for when it runs the job guard.

    pythonw.exe is a GUI-subsystem binary: PowerShell starts it and returns
    without waiting, so $LASTEXITCODE stays empty and the guard gives up with
    exit code 125 before any user command runs. The desktop app launches this
    package through pythonw.exe, so prefer the console interpreter next to it.
    """
    executable = sys.executable
    stem, extension = os.path.splitext(executable)
    if extension.casefold() == ".exe" and stem.casefold().endswith("w"):
        console = stem[:-1] + extension
        if os.path.isfile(console):
            return console
    return executable


def _resolve_powershell():
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMW6432")):
        if base:
            candidate = os.path.join(base, "PowerShell", "7", "pwsh.exe")
            if os.path.isfile(candidate):
                return candidate
    return shutil.which("pwsh") or shutil.which("powershell.exe")


def powershell_job(command):
    name = "GeminiBridge-" + uuid.uuid4().hex
    shell_pref = os.environ.get("GEMINI_BRIDGE_WINDOWS_SHELL", "").strip().casefold()
    if shell_pref == "cmd" and "\n" not in command and "\r" not in command:
        cmd_bin = os.environ.get("COMSPEC") or shutil.which("cmd.exe")
        if cmd_bin:
            stopping = win32event.CreateEvent(None, True, False, name + "-stopping")
            try:
                job = create_kill_on_close_job(name)
                return PowerShellJob(job, stopping, direct=True), [cmd_bin, "/d", "/s", "/c", command]
            except BaseException:
                stopping.Close()
                raise

    binary = _resolve_powershell()
    if not binary:
        raise FileNotFoundError("PowerShell is required to run commands.")
    is_pwsh = os.path.basename(binary).casefold() == "pwsh.exe"
    stopping = win32event.CreateEvent(None, True, False, name + "-stopping")
    header = ""
    if is_pwsh:
        # Store execution aliases can start pwsh through a broker outside the
        # launcher's job. Enrol the interpreter identified by its own $PID first.
        python = supervisor_python().replace("'", "''")
        header = (
            f"& '{python}' -I -m gemini_bridge.windows_jobs --join-shell {name} $PID\n"
            "if (!$? -or $LASTEXITCODE -ne 0) { [Console]::Error.WriteLine('Cannot supervise PowerShell.'); exit 125 }\n"
        )

    temp_path = None
    if len(command) <= INLINE_COMMAND_MAX_CHARS and not any(ch in _INLINE_UNSAFE_CHARS for ch in command):
        # 用明文单引号字面量传参，避免 FromBase64String 混淆特征触发终端安全策略误报。
        escaped = command.replace("'", "''")
        load_source = f"$source = '{escaped}'\n"
    else:
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix="gb-cmd-",
                suffix=".txt",
                delete=False,
            ) as tmp:
                tmp.write(command)
                temp_path = tmp.name
        except BaseException:
            stopping.Close()
            raise
        escaped_tmp = temp_path.replace("'", "''")
        load_source = (
            f"$__gb_cmd = '{escaped_tmp}'\n"
            "try { $source = [System.IO.File]::ReadAllText($__gb_cmd, [Text.UTF8Encoding]::new($false)) }\n"
            "finally { Remove-Item -LiteralPath $__gb_cmd -Force -ErrorAction SilentlyContinue }\n"
        )

    script = (
        f"{header}"
        "[Console]::OutputEncoding = $OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        f"{load_source}"
        "$global:LASTEXITCODE = 0\n"
        "$global:__gb_ok = $true\n"
        ". ([ScriptBlock]::Create(\"$source`n`$global:__gb_ok = `$?\"))\n"
        "if (!$global:__gb_ok) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }\n"
        "if (!$?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }"
    )
    argv = [binary, "-NoProfile", "-NonInteractive", "-Command", script]
    try:
        job = create_kill_on_close_job(name)
        if is_pwsh:
            # A Store shell can start in a different job hierarchy from its launcher.
            # Assign the shell at creation and keep its descendants in that tree.
            return PowerShellJob(job, stopping, temp_path=temp_path), [
                sys.executable, "-I", "-m", "gemini_bridge.windows_shell", name, *argv,
            ]
        # 传统 powershell.exe 不经过 Store broker，由父进程以 CREATE_SUSPENDED 直启并挂入 Job，
        # 避免多余的 python -I 跳板进程引发 EDR 误报与启动延迟。
        return PowerShellJob(job, stopping, temp_path=temp_path, direct=True), argv
    except BaseException:
        stopping.Close()
        if temp_path is not None:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except OSError:
                pass
        raise


class PowerShellJob:
    def __init__(self, job, stopping, *, temp_path=None, direct=False):
        self.job = job
        self.stopping = stopping
        self.temp_path = temp_path
        self.direct = direct

    def terminate(self):
        # Close admission before termination, including during broker startup.
        win32event.SetEvent(self.stopping)
        win32job.TerminateJobObject(self.job, 1)

    def active_processes(self):
        info = win32job.QueryInformationJobObject(self.job, win32job.JobObjectBasicAccountingInformation)
        return info["ActiveProcesses"]

    def close(self):
        try:
            self.job.Close()
        finally:
            try:
                self.stopping.Close()
            finally:
                if self.temp_path is not None:
                    try:
                        Path(self.temp_path).unlink(missing_ok=True)
                    except OSError:
                        pass


def join_shell(name, pid):
    job = win32job.OpenJobObject(win32job.JOB_OBJECT_ASSIGN_PROCESS | win32job.JOB_OBJECT_QUERY, False, name)
    gate = win32event.OpenEvent(win32con.SYNCHRONIZE, False, name + "-stopping")
    process = win32api.OpenProcess(
        win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE | win32con.PROCESS_QUERY_INFORMATION, False, pid
    )
    try:
        if not win32job.IsProcessInJob(process, job):
            win32job.AssignProcessToJobObject(job, process)
        if not win32job.IsProcessInJob(process, job) or win32event.WaitForSingleObject(gate, 0) != win32event.WAIT_TIMEOUT:
            raise RuntimeError("PowerShell job is stopping or membership could not be verified.")
    finally:
        process.Close()
        gate.Close()
        job.Close()


def create_kill_on_close_job(name):
    job = win32job.CreateJobObject(None, name)
    info_class = win32job.JobObjectExtendedLimitInformation
    limits = win32job.QueryInformationJobObject(job, info_class)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, info_class, limits)
    return job


def contained(argv, name=None):
    name = name or "GeminiBridge-" + uuid.uuid4().hex
    job = create_kill_on_close_job(name)
    # This trusted child joins the job before it starts any user code. If the
    # parent closes its handle during startup, opening the job fails closed.
    return job, [sys.executable, "-I", "-m", "gemini_bridge.windows_jobs", name, *argv]


class _AsyncPipeReader:
    """将 Windows 匿名管道读端包装为异步可读流，供 CommandJobs.watch 使用。"""

    def __init__(self, fp):
        self._fp = fp
        self._closed = False

    async def read(self, size: int = 8192) -> bytes:
        if self._closed:
            return b""
        try:
            return await asyncio.to_thread(self._fp.read, size)
        except (OSError, ValueError):
            return b""

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                self._fp.close()
            except OSError:
                pass


class DirectWindowsProcess:
    """父进程直启并挂入 JobObject 的轻量进程包装，兼容 asyncio 子进程所需属性。"""

    def __init__(self, pid: int, h_process: int, stdout_fp, stderr_fp, stdin_fp=None):
        self.pid = pid
        self._h_process = h_process
        self._returncode: int | None = None
        self.stdin = stdin_fp
        self.stdout = _AsyncPipeReader(stdout_fp)
        self.stderr = _AsyncPipeReader(stderr_fp)

    @property
    def returncode(self) -> int | None:
        if self._returncode is None and self._h_process is not None:
            if win32event.WaitForSingleObject(self._h_process, 0) == win32event.WAIT_OBJECT_0:
                self._returncode = int(win32process.GetExitCodeProcess(self._h_process))
                win32api.CloseHandle(self._h_process)
                self._h_process = None
        return self._returncode

    def kill(self):
        if self.returncode is not None or self._h_process is None:
            raise ProcessLookupError("Process has already exited.")
        try:
            win32api.TerminateProcess(self._h_process, 1)
        except pywintypes.error as exc:
            raise ProcessLookupError("Process has already exited.") from exc

    def close(self):
        if self.stdin is not None:
            try:
                self.stdin.close()
            except OSError:
                pass
            self.stdin = None
        if self._h_process is not None:
            try:
                win32api.CloseHandle(self._h_process)
            except pywintypes.error:
                pass
            self._h_process = None
        self.stdout.close()
        self.stderr.close()


def spawn_direct_process(argv, *, cwd, env, handle, stdin_pipe: bool = False) -> DirectWindowsProcess:
    """以挂起方式直启子进程，隔离继承句柄并在恢复运行前绑定到 JobObject。"""
    kernel = _configure_kernel32()
    cmdline = subprocess.list2cmdline(argv)
    # Windows Unicode 环境块要求按变量名大小写不敏感排序，并以双 NUL 结尾。
    env_items = sorted(env.items(), key=lambda kv: kv[0].upper())
    env_str = "\0".join(f"{k}={v}" for k, v in env_items) + "\0\0"
    env_buf = ctypes.create_unicode_buffer(env_str, len(env_str))

    with ExitStack() as cleanup:
        r_out, w_out = win32pipe.CreatePipe(None, 0)
        cleanup.callback(r_out.Close)
        cleanup.callback(w_out.Close)
        r_err, w_err = win32pipe.CreatePipe(None, 0)
        cleanup.callback(r_err.Close)
        cleanup.callback(w_err.Close)
        r_in = w_in = h_nul = None
        if stdin_pipe:
            r_in, w_in = win32pipe.CreatePipe(None, 0)
            cleanup.callback(r_in.Close)
            cleanup.callback(w_in.Close)
            for inh in (r_in, w_out, w_err):
                win32api.SetHandleInformation(inh, win32con.HANDLE_FLAG_INHERIT, win32con.HANDLE_FLAG_INHERIT)
            for non_inh in (w_in, r_out, r_err):
                win32api.SetHandleInformation(non_inh, win32con.HANDLE_FLAG_INHERIT, 0)
            streams = [int(r_in), int(w_out), int(w_err)]
        else:
            h_nul = win32file.CreateFile(
                "NUL",
                win32con.GENERIC_READ,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
                None,
                win32con.OPEN_EXISTING,
                0,
                None,
            )
            cleanup.callback(h_nul.Close)
            for inh in (h_nul, w_out, w_err):
                win32api.SetHandleInformation(inh, win32con.HANDLE_FLAG_INHERIT, win32con.HANDLE_FLAG_INHERIT)
            for non_inh in (r_out, r_err):
                win32api.SetHandleInformation(non_inh, win32con.HANDLE_FLAG_INHERIT, 0)
            streams = [int(h_nul), int(w_out), int(w_err)]
        handle_array = (wintypes.HANDLE * len(streams))(*streams)

        size = ctypes.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        attr_buf = ctypes.create_string_buffer(size.value)
        check(kernel.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(size)))
        cleanup.callback(kernel.DeleteProcThreadAttributeList, attr_buf)
        check(kernel.UpdateProcThreadAttribute(
            attr_buf,
            0,
            ctypes.c_size_t(HANDLE_LIST),
            ctypes.byref(handle_array),
            ctypes.c_size_t(ctypes.sizeof(handle_array)),
            None,
            None,
        ))

        startup = StartupInfoEx()
        startup.cb = ctypes.sizeof(startup)
        startup.dwFlags = subprocess.STARTF_USESTDHANDLES
        startup.hStdInput, startup.hStdOutput, startup.hStdError = streams
        startup.lpAttributeList = ctypes.addressof(attr_buf)
        process = ProcessInfo()
        cmd_buf = ctypes.create_unicode_buffer(cmdline)
        flags = (
            EXTENDED_STARTUPINFO_PRESENT
            | subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | CREATE_SUSPENDED
            | CREATE_UNICODE_ENVIRONMENT
        )
        check(kernel.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            True,
            flags,
            ctypes.addressof(env_buf),
            str(cwd),
            ctypes.byref(startup),
            ctypes.byref(process),
        ))

        # 子进程已继承写端/读端，父进程提前关闭自身副本，确保子进程退出时管道可到达 EOF。
        w_out.Close()
        w_err.Close()
        if stdin_pipe:
            r_in.Close()
        else:
            h_nul.Close()

        try:
            win32job.AssignProcessToJobObject(handle.job, int(process.hProcess))
            win32process.ResumeThread(int(process.hThread))
        except BaseException:
            try:
                win32api.TerminateProcess(int(process.hProcess), 1)
            except pywintypes.error:
                pass
            win32api.CloseHandle(process.hThread)
            win32api.CloseHandle(process.hProcess)
            raise

        win32api.CloseHandle(process.hThread)
        out_fp = os.fdopen(msvcrt.open_osfhandle(r_out.Detach(), os.O_RDONLY), "rb", buffering=0)
        try:
            err_fp = os.fdopen(msvcrt.open_osfhandle(r_err.Detach(), os.O_RDONLY), "rb", buffering=0)
        except BaseException:
            out_fp.close()
            raise
        in_fp = None
        if stdin_pipe:
            try:
                in_fp = os.fdopen(msvcrt.open_osfhandle(w_in.Detach(), os.O_WRONLY), "wb", buffering=0)
            except BaseException:
                out_fp.close()
                err_fp.close()
                raise
        return DirectWindowsProcess(int(process.dwProcessId), int(process.hProcess), out_fp, err_fp, stdin_fp=in_fp)


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1] == "--join-shell":
        join_shell(sys.argv[2], int(sys.argv[3]))
        sys.exit(0)
    handle = win32job.OpenJobObject(win32job.JOB_OBJECT_ASSIGN_PROCESS, False, sys.argv[1])
    win32job.AssignProcessToJobObject(handle, win32api.GetCurrentProcess())
    handle.Close()
    sys.exit(subprocess.call(sys.argv[2:], stdin=subprocess.DEVNULL))
