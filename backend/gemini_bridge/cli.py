"""Owner command line for local project registration and service startup."""
import argparse
import contextlib
import csv
import functools
import io
import json
import os
import re
import secrets
import queue
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .call_log import configure_call_logging
from .i18n import t
from .reply_cli import add_reply_arguments, submit_reply
from .settings import port_number, read_json, state_dir, state_lock, validate_origin, write_json

EMPTY = {"default": None, "projects": {}}
NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
TUNNEL_URL = re.compile(
    rb"https://(?!api\.trycloudflare\.com\b)[a-z0-9-]+\.trycloudflare\.com(?![/:a-zA-Z0-9._-])"
)
LHR_TUNNEL_URL = re.compile(
    rb"https://(?!admin\.)[a-z0-9-]+(?:\.app)?\.lhr\.life(?![/:a-zA-Z0-9._-])"
)


def config(directory):
    return read_json(directory / "projects.json", EMPTY)


def init(directory):
    path = directory / "projects.json"
    if not path.exists():
        write_json(path, EMPTY)
    print(directory)


def registered_tasks(path):
    entries = json.loads(path.read_text(encoding="utf-8")) if path else {}
    if not isinstance(entries, dict):
        raise ValueError("The task file must contain an object keyed by task name.")
    for name, task in entries.items():
        if not NAME.fullmatch(name) or not isinstance(task, dict) or set(task) - {"argv", "timeout", "artifacts"}:
            raise ValueError(f"Invalid task configuration for {name!r}.")
        argv = task.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
            raise ValueError(f"{name!r} requires a non-empty argv string array.")
        timeout = task.setdefault("timeout", 120)
        artifact_name = task.setdefault("artifacts", "outputs/{tag}")
        if not isinstance(artifact_name, str):
            raise ValueError(f"{name!r} requires a project-relative artifact path.")
        artifacts = Path(artifact_name)
        if type(timeout) is not int or not 1 <= timeout <= 3600 or artifacts.is_absolute() or ".." in artifacts.parts:
            raise ValueError(f"{name!r} requires a 1–3600 second timeout and a project-relative artifact path.")
    return entries


def edit_projects(directory, args):
    from .files import build_path_guard
    from .workspace_admin import revoke_workspace_access, workspace_root

    registry = config(directory)
    projects = registry["projects"]
    if args.command == "add":
        guard, protected = build_path_guard(None if os.name == "nt" else Path("/"), directory)
        if os.name == "nt":
            from .platform_files import validate_windows_path
            validate_windows_path(args.path)
        root = workspace_root(str(args.path.expanduser().absolute()), guard, protected, directory=directory)
        name = args.name or re.sub(r"[^a-zA-Z0-9_-]+", "-", root.name).strip("-") or "project"
        if not NAME.fullmatch(name):
            raise ValueError(t("workspace.id_format", directory=directory))
        if name in projects and not args.replace:
            raise ValueError(t("desktop.workspace_already_registered", directory=directory, name=name))
        reset_access = name not in projects
        for other, spec in projects.items():
            other_root = Path(spec["root"])
            if other != name and (root.is_relative_to(other_root) or other_root.is_relative_to(root)):
                raise ValueError(t("desktop.workspace_overlap", directory=directory, name=other))
        projects[name] = {
            "root": str(root), "instructions": [], "tasks": registered_tasks(args.tasks_file),
        }
        if args.default or registry["default"] is None:
            registry["default"] = name
    else:
        name = args.name
        if name not in projects:
            raise ValueError(t("workspace.not_found", directory=directory, project_id=name))
        reset_access = True
        del projects[name]
        if registry["default"] == name:
            registry["default"] = next(iter(projects), None)
    # Removed IDs, including ones left behind by older versions, must start fresh.
    control_path = directory / "control.sqlite3"
    if reset_access and control_path.is_file():
        from .control_store import Store
        try:
            store = Store(control_path)
            with store.tx() as db:
                revoke_workspace_access(store, db, name)
        except sqlite3.Error as exc:
            raise ValueError(t("desktop.workspace_revoke_failed", directory=directory, name=name, detail=exc)) from exc
    write_json(directory / "projects.json", registry)
    return name


def _find_cloudflared():
    found = shutil.which("cloudflared")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            Path(sys.executable).resolve().parents[1] / "bin" / "cloudflared.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "GeminiBridge" / "install" / "bin" / "cloudflared.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    else:
        candidates = []
        env_bin = (os.environ.get("GEMINI_BRIDGE_BIN_DIR") or "").strip()
        if env_bin:
            candidates.append(Path(env_bin).expanduser() / "cloudflared")
        candidates.append(Path.home() / ".local" / "bin" / "cloudflared")
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def _find_ssh():
    found = shutil.which("ssh")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "OpenSSH" / "ssh.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return None


def _resolve_tunnel_provider(explicit=None):
    raw = (explicit or os.environ.get("GEMINI_BRIDGE_TUNNEL_PROVIDER") or "auto").strip().casefold()
    aliases = {
        "auto": "auto",
        "cloudflare": "cloudflare",
        "cf": "cloudflare",
        "localhost.run": "localhost.run",
        "lhr": "localhost.run",
        "ssh": "localhost.run",
    }
    if raw not in aliases:
        raise ValueError(f"Unsupported tunnel provider: {raw!r} (expected auto, cloudflare, or localhost.run)")
    return aliases[raw]


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def quick_tunnel_protocol_args():
    """Transport flags for the Quick Tunnel, defaulting to TCP instead of QUIC.

    Quick Tunnels default to QUIC. Behind a TUN-mode proxy or a firewall that
    drops UDP to the Cloudflare edge, the tunnel keeps logging
    "failed to dial to edge with quic: timeout: no recent network activity" and
    never comes up, or dies minutes after connecting. TCP/443 (http2) survives
    those networks, so it is the default here. Set
    GEMINI_BRIDGE_TUNNEL_PROTOCOL=quic to opt back into QUIC, or =auto to let
    cloudflared decide.
    """
    protocol = (os.environ.get("GEMINI_BRIDGE_TUNNEL_PROTOCOL") or "http2").strip().casefold()
    if protocol in ("http2", "quic"):
        return ["--protocol", protocol]
    return []


def _attach_windows_kill_on_close_job(proc):
    """在 Windows 上将 cloudflared 子进程绑定到 KILL_ON_JOB_CLOSE 作业对象，防止父进程异常退出后残留孤儿隧道。"""
    if os.name != "nt":
        return None
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        import win32api
        import win32con
        import win32job
        from .windows_jobs import create_kill_on_close_job

        job = create_kill_on_close_job("")
        handle = None
        try:
            handle = win32api.OpenProcess(
                win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
                False,
                pid,
            )
            win32job.AssignProcessToJobObject(job, handle)
            proc._gb_windows_job = job
            return job
        except Exception:
            try:
                job.Close()
            except Exception:
                pass
            return None
        finally:
            if handle is not None:
                try:
                    handle.Close()
                except Exception:
                    pass
    except Exception:
        return None


@functools.lru_cache(maxsize=1)
def _win32_kernel32():
    import ctypes
    from ctypes import wintypes

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    dll.OpenProcess.restype = wintypes.HANDLE
    dll.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    )
    dll.QueryFullProcessImageNameW.restype = wintypes.BOOL
    dll.GetProcessTimes.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    )
    dll.GetProcessTimes.restype = wintypes.BOOL
    dll.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    dll.TerminateProcess.restype = wintypes.BOOL
    dll.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    dll.WaitForSingleObject.restype = wintypes.DWORD
    dll.CloseHandle.argtypes = (wintypes.HANDLE,)
    dll.CloseHandle.restype = wintypes.BOOL
    return dll


@functools.lru_cache(maxsize=1)
def _win32_ntdll():
    import ctypes
    from ctypes import wintypes

    dll = ctypes.WinDLL("ntdll", use_last_error=True)
    dll.NtQueryInformationProcess.argtypes = (
        wintypes.HANDLE,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    )
    dll.NtQueryInformationProcess.restype = ctypes.c_long
    return dll


def _win32_process_cmdline_from_handle(handle):
    import ctypes
    from ctypes import wintypes

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    PROCESS_COMMAND_LINE_INFORMATION = 60
    ntdll = _win32_ntdll()
    needed = wintypes.ULONG(0)
    ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(needed))
    size = max(int(needed.value), 512)
    for _ in range(2):
        buf = ctypes.create_string_buffer(size)
        needed = wintypes.ULONG(0)
        status = ntdll.NtQueryInformationProcess(
            handle, PROCESS_COMMAND_LINE_INFORMATION, buf, size, ctypes.byref(needed)
        )
        if status == 0:
            us = _UnicodeString.from_buffer(buf)
            if not us.Buffer or not us.Length:
                return ""
            return ctypes.wstring_at(us.Buffer, us.Length // 2)
        if needed.value > size:
            size = int(needed.value) + 64
            continue
        return None
    return None


def _win32_process_start_token_from_handle(handle):
    import ctypes
    from ctypes import wintypes

    kernel32 = _win32_kernel32()
    creation = wintypes.FILETIME()
    exit_t = wintypes.FILETIME()
    kernel_t = wintypes.FILETIME()
    user_t = wintypes.FILETIME()
    if not kernel32.GetProcessTimes(
        handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel_t), ctypes.byref(user_t)
    ):
        return None
    ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    return str(ticks) if ticks > 0 else None


def _process_start_token(pid):
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = _win32_kernel32()
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                return _win32_process_start_token_from_handle(handle)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                return None
            fields = stat_text[rparen + 2:].split()
            return fields[19] if len(fields) > 19 else None
        except OSError:
            return None
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=2)
        if out.returncode != 0:
            return None
        token = " ".join(out.stdout.strip().split())
        return token or None
    except Exception:
        return None


def _process_cmdline(pid):
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = _win32_kernel32()
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                return _win32_process_cmdline_from_handle(handle)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw:
                return ""
            return " ".join(part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part)
        except OSError:
            return None
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True, timeout=2)
        if out.returncode != 0:
            return None
        return out.stdout.strip()
    except Exception:
        return None


def _is_managed_tunnel_pid(pid, expected_process="cloudflared", *, expected_started_at=None):
    """校验指定 PID 仍存活且确为预期的托管隧道进程（cloudflared 或 ssh），防止 PID 复用误杀无关进程。"""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    expected = (expected_process or "cloudflared").strip().casefold()
    if expected not in ("cloudflared", "ssh"):
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = _win32_kernel32()
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                buf_len = wintypes.DWORD(1024)
                buf = ctypes.create_unicode_buffer(buf_len.value)
                if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                    return False
                if Path(buf.value).name.casefold() != f"{expected}.exe":
                    return False
                if expected_started_at is not None:
                    actual_started = _win32_process_start_token_from_handle(handle)
                    if not actual_started or actual_started != str(expected_started_at):
                        return False
                if expected == "ssh":
                    cmdline = _win32_process_cmdline_from_handle(handle)
                    if not cmdline or "localhost.run" not in cmdline.casefold():
                        return False
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    if sys.platform.startswith("linux"):
        try:
            comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
            if comm.casefold() != expected:
                return False
        except OSError:
            return False
    else:
        try:
            out = subprocess.run(
                ["ps", "-p", str(pid), "-o", "comm="],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if out.returncode != 0:
                return False
            if Path(out.stdout.strip()).name.casefold() != expected:
                return False
        except Exception:
            return False
    if expected_started_at is not None:
        actual_started = _process_start_token(pid)
        if not actual_started or actual_started != str(expected_started_at):
            return False
    if expected == "ssh":
        cmdline = _process_cmdline(pid)
        if not cmdline or "localhost.run" not in cmdline.casefold():
            return False
    return True


def _is_cloudflared_pid(pid):
    """校验指定 PID 仍存活且确为 cloudflared 进程，防止 PID 复用误杀无关进程。"""
    return _is_managed_tunnel_pid(pid, "cloudflared")


def _terminate_pid(pid, expected_process="cloudflared", *, expected_started_at=None):
    """安全终止已确认的旧版托管隧道进程。"""
    if not _is_managed_tunnel_pid(pid, expected_process, expected_started_at=expected_started_at):
        return False
    if os.name == "nt":
        try:
            PROCESS_TERMINATE = 0x0001
            SYNCHRONIZE = 0x00100000
            kernel32 = _win32_kernel32()
            handle = kernel32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
            if not handle:
                return False
            try:
                if kernel32.TerminateProcess(handle, 1):
                    kernel32.WaitForSingleObject(handle, 2000)
                    return True
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if not _is_managed_tunnel_pid(pid, expected_process, expected_started_at=expected_started_at):
            return True
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return True


def _tunnel_meta_path(directory):
    if directory is None:
        return None
    return Path(directory) / "tunnel.json"


def _cleanup_stale_managed_tunnel(directory):
    """清理上一次未正常退出遗留的托管隧道进程。"""
    meta_path = _tunnel_meta_path(directory)
    if meta_path is None or not meta_path.is_file():
        return False
    cleaned = False
    try:
        meta = read_json(meta_path, {})
        pid = meta.get("pid") if isinstance(meta, dict) else None
        process_name = meta.get("process", "cloudflared") if isinstance(meta, dict) else "cloudflared"
        start_token = meta.get("processStartToken") if isinstance(meta, dict) else None
        if isinstance(pid, int) and pid > 0:
            if process_name == "cloudflared" and start_token is None:
                cleaned = _terminate_pid(pid)
            elif start_token is None:
                cleaned = _terminate_pid(pid, process_name)
            else:
                cleaned = _terminate_pid(pid, process_name, expected_started_at=start_token)
    except Exception:
        cleaned = False
    finally:
        try:
            meta_path.unlink(missing_ok=True)
        except OSError:
            pass
    return cleaned


def _record_managed_tunnel(directory, proc, kind, *, process_name="cloudflared"):
    meta_path = _tunnel_meta_path(directory)
    pid = getattr(proc, "pid", None)
    if meta_path is None or not isinstance(pid, int) or pid <= 0:
        return
    try:
        if meta_path.parent.is_dir():
            payload = {"pid": pid, "kind": kind, "process": process_name, "createdAt": int(time.time())}
            start_token = _process_start_token(pid)
            if start_token:
                payload["processStartToken"] = start_token
            write_json(meta_path, payload)
            proc._gb_tunnel_meta_path = meta_path
    except OSError:
        pass


def _clear_managed_tunnel(proc):
    meta_path = getattr(proc, "_gb_tunnel_meta_path", None)
    if meta_path is None:
        return
    proc._gb_tunnel_meta_path = None
    try:
        if not meta_path.is_file():
            return
        meta = read_json(meta_path, {})
        pid = getattr(proc, "pid", None)
        if not isinstance(meta, dict) or meta.get("pid") == pid:
            meta_path.unlink(missing_ok=True)
    except Exception:
        pass


def _find_external_cloudflared_pids(exclude_pids=()):
    """检测系统中是否已有其他 cloudflared 进程在运行（例如旧版孤儿进程或误装的系统服务）。"""
    excluded = set(exclude_pids)
    pids = []
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq cloudflared.exe", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=_NO_WINDOW,
            )
            if out.returncode == 0 and out.stdout:
                for row in csv.reader(io.StringIO(out.stdout)):
                    if len(row) >= 2 and row[0].strip().casefold() == "cloudflared.exe":
                        raw_pid = row[1].strip()
                        if raw_pid.isdigit():
                            pid = int(raw_pid)
                            if pid not in excluded:
                                pids.append(pid)
        elif sys.platform.startswith("linux"):
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid in excluded:
                    continue
                try:
                    comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if comm.casefold() == "cloudflared":
                    pids.append(pid)
        else:
            out = subprocess.run(["pgrep", "-x", "cloudflared"], capture_output=True, text=True, timeout=2)
            if out.returncode == 0 and out.stdout:
                for line in out.stdout.splitlines():
                    raw_pid = line.strip()
                    if raw_pid.isdigit():
                        pid = int(raw_pid)
                        if pid not in excluded:
                            pids.append(pid)
    except Exception:
        return []
    return sorted(set(pids))


def stop_tunnel_process(proc):
    """优雅终止 cloudflared 子进程，并释放 Windows Job 句柄与 PID 记录。"""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    finally:
        job = getattr(proc, "_gb_windows_job", None)
        if job is not None:
            proc._gb_windows_job = None
            try:
                job.Close()
            except Exception:
                pass
        _clear_managed_tunnel(proc)


def start_ssh_tunnel_process(port, *, stop_event=None, directory=None):
    """静默启动免注册 localhost.run SSH HTTPS 隧道，返回 (origin_url, proc)。"""
    executable = _find_ssh()
    if executable is None:
        raise ValueError(t("desktop.missing_ssh", directory=directory))
    _cleanup_stale_managed_tunnel(directory)
    proc = subprocess.Popen(
        [
            executable,
            "-T",
            "-o", "BatchMode=yes",
            "-o", "PubkeyAuthentication=no",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "ExitOnForwardFailure=yes",
            "-R", f"80:127.0.0.1:{port}",
            "nokey@localhost.run",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    _attach_windows_kill_on_close_job(proc)
    _record_managed_tunnel(directory, proc, "localhost.run", process_name="ssh")
    try:
        result = queue.Queue(maxsize=1)

        def drain():
            tail = b""
            reported = False
            while chunk := proc.stdout.read1(4096):
                if not reported:
                    tail = (tail + chunk)[-16384:]
                    match = LHR_TUNNEL_URL.search(tail)
                    if match:
                        result.put((match.group().decode(), None))
                        reported = True
            if not reported:
                result.put((None, tail[-500:].decode(errors="replace")))

        threading.Thread(target=drain, daemon=True).start()
        deadline = time.monotonic() + 30
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError(t("desktop.ssh_tunnel_cancelled", directory=directory))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(t("desktop.ssh_tunnel_timeout", directory=directory))
            try:
                url, error = result.get(timeout=min(remaining, 0.1) if stop_event is not None else remaining)
                break
            except queue.Empty:
                continue
        if error is not None:
            raise ValueError(t("desktop.ssh_tunnel_no_url", directory=directory, detail=error.strip()))
        return url, proc
    except BaseException:
        stop_tunnel_process(proc)
        raise


def _start_cloudflare_quick_tunnel_process(port, *, stop_event=None, directory=None):
    """静默启动 Cloudflare Quick Tunnel，返回 (origin_url, proc)。"""
    executable = _find_cloudflared()
    if executable is None:
        raise ValueError(t("desktop.missing_cloudflared", directory=directory))
    _cleanup_stale_managed_tunnel(directory)
    proc = subprocess.Popen(
        [executable, "tunnel", "--no-autoupdate", "--config", os.devnull,
         "--url", f"http://127.0.0.1:{port}", *quick_tunnel_protocol_args()],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    _attach_windows_kill_on_close_job(proc)
    _record_managed_tunnel(directory, proc, "quick")
    try:
        result = queue.Queue(maxsize=1)

        def drain():
            tail = b""
            reported = False
            while chunk := proc.stdout.read1(4096):
                if not reported:
                    tail = (tail + chunk)[-16384:]
                    match = TUNNEL_URL.search(tail)
                    if match:
                        result.put((match.group().decode(), None))
                        reported = True
            if not reported:
                result.put((None, tail[-500:].decode(errors="replace")))

        threading.Thread(target=drain, daemon=True).start()
        deadline = time.monotonic() + 45
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError(t("desktop.quick_tunnel_cancelled", directory=directory))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(t("desktop.quick_tunnel_timeout", directory=directory))
            try:
                url, error = result.get(timeout=min(remaining, 0.1) if stop_event is not None else remaining)
                break
            except queue.Empty:
                continue
        if error is not None:
            if "429" in error or "Too Many Requests" in error:
                raise ValueError(t("desktop.quick_tunnel_rate_limit", directory=directory))
            raise ValueError(t("desktop.quick_tunnel_no_url", directory=directory, detail=error.strip()))
        return url, proc
    except BaseException:
        stop_tunnel_process(proc)
        raise


def start_quick_tunnel_process(port, *, stop_event=None, directory=None, provider=None):
    """静默启动临时 HTTPS 隧道（默认先试 Cloudflare，遇 429/EOF/缺失时自动降级到 localhost.run）。"""
    selected = _resolve_tunnel_provider(provider)
    if selected == "localhost.run":
        return start_ssh_tunnel_process(port, stop_event=stop_event, directory=directory)
    if selected == "cloudflare":
        return _start_cloudflare_quick_tunnel_process(port, stop_event=stop_event, directory=directory)
    try:
        return _start_cloudflare_quick_tunnel_process(port, stop_event=stop_event, directory=directory)
    except (ValueError, OSError) as cf_exc:
        if stop_event is not None and stop_event.is_set():
            raise
        if _find_ssh() is None:
            raise
        notice = t("desktop.quick_tunnel_fallback_lhr", directory=directory, reason=str(cf_exc))
        print(f"gemini-bridge: {notice}", file=sys.stderr, flush=True)
        try:
            return start_ssh_tunnel_process(port, stop_event=stop_event, directory=directory)
        except (ValueError, OSError) as ssh_exc:
            raise ValueError(f"{cf_exc} | localhost.run fallback failed: {ssh_exc}") from ssh_exc


def start_named_tunnel_process(token, origin, port, *, directory=None):
    """静默启动 Cloudflare Named Tunnel，返回 (validated_origin, proc)。"""
    cleaned_token = (token or "").strip()
    if not cleaned_token:
        raise ValueError(t("desktop.named_tunnel_missing_token", directory=directory))
    validated = validate_origin(origin, port)
    if not validated.startswith("https://"):
        raise ValueError(t("desktop.named_tunnel_missing_origin", directory=directory))
    executable = _find_cloudflared()
    if executable is None:
        raise ValueError(t("desktop.named_tunnel_missing_cloudflared", directory=directory))
    _cleanup_stale_managed_tunnel(directory)
    external_pids = _find_external_cloudflared_pids()
    warning = None
    if external_pids:
        warning = t(
            "desktop.named_tunnel_existing_cloudflared",
            directory=directory,
            pids=", ".join(str(p) for p in external_pids),
        )
        print(f"gemini-bridge: WARN: {warning}", file=sys.stderr, flush=True)
    env = os.environ.copy()
    env["TUNNEL_TOKEN"] = cleaned_token
    proc = subprocess.Popen(
        [executable, "tunnel", "--no-autoupdate", "run"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    _attach_windows_kill_on_close_job(proc)
    _record_managed_tunnel(directory, proc, "named")
    if warning:
        proc._gb_tunnel_warning = warning
    try:
        tail = bytearray()
        tail_lock = threading.Lock()

        def drain():
            while chunk := proc.stdout.read1(4096):
                with tail_lock:
                    tail.extend(chunk)
                    if len(tail) > 8192:
                        del tail[:-8192]

        drain_thread = threading.Thread(target=drain, daemon=True)
        drain_thread.start()
        deadline = threading.Event()
        for _ in range(15):
            if proc.poll() is not None:
                drain_thread.join(timeout=1.5)
                with tail_lock:
                    detail = tail[-500:].decode(errors="replace").strip()
                if not detail:
                    detail = t("desktop.named_tunnel_exit_code", directory=directory, code=proc.returncode)
                raise ValueError(t("desktop.named_tunnel_failed", directory=directory, detail=detail))
            deadline.wait(0.1)
        return validated, proc
    except BaseException:
        stop_tunnel_process(proc)
        raise


@contextlib.contextmanager
def quick_tunnel(port, *, directory=None, provider=None):
    url, proc = start_quick_tunnel_process(port, directory=directory, provider=provider)
    try:
        yield url, proc
    finally:
        stop_tunnel_process(proc)


@contextlib.contextmanager
def named_tunnel(token, origin, port, *, directory=None):
    """启动 Cloudflare Named Tunnel，配合固定 HTTPS 域名使用，避免重启换址。"""
    validated, proc = start_named_tunnel_process(token, origin, port, directory=directory)
    try:
        yield validated, proc
    finally:
        stop_tunnel_process(proc)


def _resolve_tunnel_context(mode, args, port, *, directory=None):
    origin_arg = getattr(args, "origin", None) or os.environ.get("GEMINI_BRIDGE_ORIGIN")
    token_arg = getattr(args, "tunnel_token", None) or os.environ.get("GEMINI_BRIDGE_TUNNEL_TOKEN")
    if mode == "tunnel":
        if token_arg:
            return named_tunnel(token_arg, origin_arg, port, directory=directory)
        return quick_tunnel(port, directory=directory, provider=getattr(args, "tunnel_provider", None))
    return contextlib.nullcontext((validate_origin(origin_arg, port), None))


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _configure_logging_from_args(args) -> tuple[Path | None, int, int]:
    verbose = bool(getattr(args, "verbose", False)) or _env_flag("GEMINI_BRIDGE_VERBOSE")
    raw_log = getattr(args, "log_file", None) or os.environ.get("GEMINI_BRIDGE_LOG_FILE") or None
    log_path = Path(raw_log).expanduser() if raw_log else None
    max_mb = max(1, int(getattr(args, "log_max_mb", None) or 10))
    backups = max(1, int(getattr(args, "log_backups", None) or 5))
    configure_call_logging(
        verbose=verbose,
        log_file=log_path,
        max_bytes=max_mb * 1024 * 1024,
        backup_count=backups,
    )
    return log_path, max_mb, backups


def run(directory, args, *, mode=None, on_ready=None, stop_event=None, external_tunnel=None):
    from .service import server

    run_mode = mode or args.command
    auth_mode = getattr(args, "auth", None) or "oauth"
    if auth_mode != "oauth":
        raise ValueError(f"Unsupported auth mode: {auth_mode!r}")
    log_path, log_max_mb, log_backups = _configure_logging_from_args(args)
    port = port_number(args.port)
    with state_lock(directory), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if not (directory / "projects.json").exists():
            init(directory)
        option = socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR
        listener.setsockopt(socket.SOL_SOCKET, option, 1)
        bind_deadline = time.monotonic() + 3.0
        explicit_port = args.port is not None or bool(os.environ.get("GEMINI_BRIDGE_PORT"))
        can_fallback = not explicit_port and external_tunnel is None
        while True:
            try:
                listener.bind(("127.0.0.1", port))
                break
            except OSError as exc:
                winerr = getattr(exc, "winerror", None)
                errno_val = getattr(exc, "errno", None)
                is_acces = winerr == 10013
                is_inuse = winerr == 10048 or errno_val == 98
                if not (is_acces or is_inuse):
                    raise
                if stop_event is not None and stop_event.is_set():
                    raise
                if is_acces or time.monotonic() >= bind_deadline:
                    if not can_fallback:
                        raise
                    listener.bind(("127.0.0.1", 0))
                    fallback_port = listener.getsockname()[1]
                    print(
                        f"Default port {port} unavailable ({exc}); falling back to 127.0.0.1:{fallback_port}",
                        file=sys.stderr,
                        flush=True,
                    )
                    port = fallback_port
                    break
                time.sleep(0.2)
        listener.listen(128)
        tunnel = (
            contextlib.nullcontext(external_tunnel)
            if external_tunnel is not None
            else _resolve_tunnel_context(run_mode, args, port, directory=directory)
        )
        with tunnel as (origin, cloudflared):
            nonce = secrets.token_urlsafe(24)
            mcp_path = "/mcp"
            service = server(
                directory, port, origin, power=args.enable_power,
                plugins=[] if args.no_plugins else args.plugin, nonce=nonce,
                auth_mode=auth_mode,
                approval_wait=getattr(args, "approval_wait", None),
            )
            runtime = directory / "runtime.json"
            write_json(runtime, {
                "port": port, "origin": origin, "nonce": nonce,
                "authMode": auth_mode, "mcpPath": mcp_path,
            })
            if on_ready is not None:
                on_ready(origin, service, mcp_path, auth_mode)
            run_finished = threading.Event()
            if cloudflared:
                def watch():
                    while not run_finished.is_set():
                        if cloudflared.poll() is not None:
                            service.should_exit = True
                            return
                        run_finished.wait(0.2)

                threading.Thread(target=watch, daemon=True).start()
            if stop_event is not None:
                def watch_stop():
                    stop_event.wait()
                    service.should_exit = True
                    if not run_finished.wait(timeout=2.0):
                        service.force_exit = True

                threading.Thread(target=watch_stop, daemon=True).start()
            try:
                print(f"MCP endpoint: {origin}{mcp_path}", flush=True)
                if log_path is not None:
                    print(f"Call log file: {log_path} (max {log_max_mb} MB x {log_backups} backups)", flush=True)
                service.run(sockets=[listener])
            finally:
                run_finished.set()
                runtime.unlink(missing_ok=True)


def run_app(directory, args):
    """一体化托管模式：由桌面伴侣界面统一控制 serve/tunnel 启动、停止与授权模式。"""
    from .desktop_ui import ServiceController, SingleInstanceGuard, load_desktop_prefs, run_desktop_companion

    guard = SingleInstanceGuard(directory)
    if not guard.acquire():
        guard.signal_existing()
        return
    _configure_logging_from_args(args)

    saved = load_desktop_prefs(directory)
    initial_config = {
        "mode": args.mode if args.mode is not None else saved["mode"],
        "authMode": "oauth",
        "origin": args.origin if args.origin is not None else saved["origin"],
        "tunnelToken": args.tunnel_token if args.tunnel_token is not None else saved["tunnelToken"],
        "port": args.port if args.port is not None else saved["port"],
        "noPlugins": bool(args.no_plugins),
        "plugins": list(args.plugin or []),
        "enablePower": bool(args.enable_power),
        "approvalWait": args.approval_wait,
        "tunnelProvider": args.tunnel_provider,
    }
    controller = ServiceController(directory, initial_config)
    if not args.no_autostart:
        controller.start(initial_config)
    try:
        run_desktop_companion(
            directory,
            controller=controller,
            use_tray=not args.no_tray,
            start_hidden=args.start_hidden,
            on_shutdown=controller.stop,
        )
    finally:
        controller.stop()
        guard.release()


def approve(directory, ticket):
    from .owner_auth import OwnerAuth

    runtime = read_json(directory / "runtime.json", {})
    if not runtime:
        raise ValueError("Start the service and open the connector approval page first.")
    auth = OwnerAuth(directory / "owner.sqlite3", runtime["origin"], "registered project permissions")
    if not auth.approve(ticket):
        raise ValueError("Invalid or expired owner approval code.")
    print("Approved. Return to the browser and select Continue.")


def _owner_control(directory):
    """Open the paired-connection auth and the shared control store for owner CLI commands."""
    from .control_store import Store
    from .owner_auth import OwnerAuth

    runtime = read_json(directory / "runtime.json", {})
    origin = runtime.get("origin") if isinstance(runtime, dict) else None
    if not origin:
        raise ValueError("Start the service first (serve/tunnel/app); runtime.json has no origin yet.")
    auth = OwnerAuth(directory / "owner.sqlite3", origin, "registered project permissions")
    return origin, auth, Store(directory / "control.sqlite3", note_instance=origin)


def list_connections(directory):
    _origin, auth, _store = _owner_control(directory)
    links = auth.connections()
    if not links:
        print("No paired connections yet. Add the connector in Gemini, then run: gemini-bridge approve <code>")
        return
    print(f"{len(links)} paired connection(s):")
    for cid in sorted(links):
        print(f"  {cid}  {links[cid]}")


def _pick_connections(auth, only):
    links = auth.connections()
    if not links:
        raise ValueError("No paired connections yet. Complete the Gemini pairing first (approve).")
    if only:
        if only not in links:
            raise ValueError(f"Unknown connection '{only}'. Run 'gemini-bridge connections'.")
        return {only: links[only]}
    return links


def apply_policy(directory, args):
    """Write one policy row per paired connection for the 'policy' and 'allow-all' commands."""
    from .control_store import Problem

    origin, auth, store = _owner_control(directory)
    registry = config(directory)["projects"]
    if args.project not in registry:
        known = ", ".join(sorted(registry)) or "(none)"
        raise ValueError(f"Unknown project '{args.project}'. Registered projects: {known}")
    spec = registry[args.project]
    links = _pick_connections(auth, getattr(args, "connection", None))
    store.sync_links(origin, links)
    try:
        catalog = store.catalog(origin)
        plugin_keys = {item["permissionKey"] for item in catalog.get("plugins", [])}
        commands = bool(catalog.get("capabilities", {}).get("command", True))
    except Problem:
        plugin_keys, commands = set(), True
    for cid, label in links.items():
        with store.tx() as db:
            revision, previous = store.policy(db, cid, args.project)
        if args.command == "allow-all":
            policy = {
                "connectionId": cid,
                "read": "allow",
                "write": "allow",
                "delete": "allow",
                "push": "allow",
                "power": "deny",
                "command": "allow",
                "commandAllowPrefixes": [],
                "tasks": {task: "allow" for task in spec.get("tasks", {})},
                "plugins": {},
            }
        else:
            policy = {
                "connectionId": cid,
                "read": args.read or previous.get("read", "ask"),
                "write": args.write or previous.get("write", "ask"),
                "delete": args.delete or previous.get("delete", "ask"),
                "push": args.push or previous.get("push", "ask"),
                "power": args.power or previous.get("power", "deny"),
                "tasks": {
                    task: args.tasks_mode or previous.get("tasks", {}).get(task, "deny")
                    for task in spec.get("tasks", {})
                },
                "plugins": previous.get("plugins", {}),
            }
            policy["command"] = args.command_mode or previous.get("command", "ask")
            policy["commandAllowPrefixes"] = (
                [part.strip() for part in (args.command_prefixes or "").split(",") if part.strip()]
                if args.command_mode
                else previous.get("commandAllowPrefixes", [])
            )
        try:
            saved = store.save(args.project, policy, revision, registry, plugin_keys, commands=commands)
        except Problem as exc:
            raise ValueError(f"{cid}: {exc}") from exc
        print(f"{cid}  {label}  revision {saved['revision']}")
    if args.command == "allow-all":
        print(f"Project '{args.project}' granted: read/write/delete/push/command/tasks = allow, power = deny.")


def terminate(_signal, _frame):
    # Uvicorn re-delivers handled signals after ASGI shutdown. Unwind the
    # outer lock, runtime metadata and tunnel cleanup on SIGTERM too.
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gemini-bridge")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    reply = commands.add_parser("reply", help="Send a local agent report to the dispatching chat")
    add_reply_arguments(reply)
    reply.add_argument("--state-dir", type=Path, help="State directory of the dispatching Bridge")
    commands.add_parser("init", help="Initialize local state")
    add = commands.add_parser("add", help="Register a trusted project directory")
    add.add_argument("path", type=Path)
    add.add_argument("--name")
    add.add_argument("--default", action="store_true")
    add.add_argument("--replace", action="store_true")
    add.add_argument("--tasks-file", type=Path)
    commands.add_parser("remove", help="Unregister a project").add_argument("name")
    commands.add_parser("projects", help="List registered projects")
    commands.add_parser("approve", help="Approve the OAuth link code shown in your browser").add_argument("code")
    commands.add_parser("connections", help="List paired Gemini connections")
    policy = commands.add_parser("policy", help="Set permission policy for a project")
    policy.add_argument("project")
    policy.add_argument("--connection", help="Apply to one connection id (default: every paired connection)")
    for _key in ("read", "write", "delete", "push", "power"):
        policy.add_argument(f"--{_key}", choices=("allow", "ask", "deny"), help=f"{_key} permission mode")
    policy.add_argument("--command-mode", dest="command_mode", choices=("allow", "ask", "deny"),
                        help="run_command permission mode")
    policy.add_argument("--command-prefixes", help="comma-separated auto-allowed command prefixes (use with --command-mode)")
    policy.add_argument("--tasks-mode", dest="tasks_mode", choices=("allow", "ask", "deny"),
                        help="mode applied to every registered task")
    allow = commands.add_parser("allow-all", help="Grant a project full allow (read/write/delete/push/command; power stays deny)")
    allow.add_argument("project")
    allow.add_argument("--connection", help="Apply to one connection id (default: every paired connection)")
    allow.add_argument("-y", "--yes", action="store_true", help="Skip the confirmation prompt")
    install = commands.add_parser("install-host", help="Register the user-level browser native host")
    install.add_argument("--chrome-id", action="append", default=[], help="Chromium extension ID; repeat for multiple IDs")
    desktop = commands.add_parser("desktop", help="Launch the standalone desktop approval companion")
    desktop.add_argument("--no-tray", action="store_true", help="Close directly instead of minimizing to system tray")
    desktop.add_argument("--start-hidden", action="store_true", help="Start minimized in system tray")
    for name in ("serve", "tunnel", "app"):
        help_text = {
            "serve": "Serve MCP locally",
            "tunnel": "Serve MCP with Cloudflare HTTPS tunnel (temporary or named)",
            "app": "Start MCP service, HTTPS tunnel, and standalone desktop companion together",
        }[name]
        serve = commands.add_parser(name, help=help_text)
        serve.add_argument("--port", type=int)
        selected = serve.add_mutually_exclusive_group()
        selected.add_argument("--no-plugins", action="store_true")
        selected.add_argument("--plugin", action="append", help="Enable only the named installed plugins")
        serve.add_argument("--enable-power", action="store_true", help="Enable the optional Linux logind tools")
        serve.add_argument("--origin", help="Public HTTPS origin for reverse proxy or Cloudflare Named Tunnel")
        serve.add_argument(
            "--auth",
            choices=("oauth",),
            default=None if name == "app" else "oauth",
            help="Authentication mode: standard OAuth 2.1",
        )
        serve.add_argument(
            "--approval-wait",
            type=float,
            default=None,
            help="Seconds to wait for quick local approval before returning pending (0-45; env GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS)",
        )
        serve.add_argument(
            "-v", "--verbose",
            action="store_true",
            help="Print redacted MCP tool calls, approvals, and key HTTP logs to stdout (env GEMINI_BRIDGE_VERBOSE=1)",
        )
        serve.add_argument(
            "--log-file",
            type=Path,
            default=None,
            help="Write rotating structured call logs to this file (env GEMINI_BRIDGE_LOG_FILE)",
        )
        serve.add_argument(
            "--log-max-mb",
            type=int,
            default=10,
            help="Max size in MB per rotated call log file (default 10)",
        )
        serve.add_argument(
            "--log-backups",
            type=int,
            default=5,
            help="Number of rotated call log backup files to keep (default 5)",
        )
        if name in ("tunnel", "app"):
            serve.add_argument("--tunnel-token", help="Cloudflare Named Tunnel token for a fixed HTTPS domain")
            serve.add_argument(
                "--tunnel-provider",
                choices=("auto", "cloudflare", "localhost.run"),
                default=None,
                help="Temporary tunnel provider: auto (Cloudflare with localhost.run SSH fallback), cloudflare, or localhost.run",
            )
        if name == "app":
            serve.add_argument("--mode", choices=("tunnel", "serve"), default=None,
                               help="Run with Cloudflare tunnel or local/reverse-proxy serve mode (defaults to saved preference)")
            serve.add_argument("--no-autostart", action="store_true",
                               help="Open the desktop companion without auto-starting the MCP service")
            serve.add_argument("--no-tray", action="store_true", help="Close directly instead of minimizing to system tray")
            serve.add_argument("--start-hidden", action="store_true", help="Start minimized in system tray")
    argv = list(sys.argv[1:] if argv is None else argv)
    # Older installations issued 32-character base64url codes, including leading hyphens.
    if len(argv) == 2 and argv[0] == "approve" and re.fullmatch(r"-[A-Za-z0-9_-]{31}", argv[1]):
        argv.insert(1, "--")
    args = parser.parse_args(argv)
    directory = state_dir()
    os.umask(0o077)
    try:
        if args.command == "reply":
            from .control_store import Store
            from .native_host import health

            directory = args.state_dir or directory
            instance, _ = health(directory)
            path = directory / "control.sqlite3"
            if not instance or not path.is_file():
                raise ValueError("Cannot reach the local Bridge mailbox in this state directory.")
            receipt = submit_reply(Store(path, note_instance=instance), args)
            print(json.dumps(receipt, ensure_ascii=False))
        elif args.command == "projects":
            print(json.dumps(config(directory), indent=2, ensure_ascii=False))
        elif args.command == "approve":
            approve(directory, args.code)
        elif args.command == "connections":
            list_connections(directory)
        elif args.command in ("policy", "allow-all"):
            if args.command == "allow-all" and not args.yes:
                try:
                    answer = input(
                        f"Allow EVERYTHING on project '{args.project}' for all paired connections?\n"
                        "This disables per-action approvals; power tools stay denied.\n"
                        "Type the project name to confirm: "
                    )
                except EOFError:
                    answer = ""
                if answer.strip() != args.project:
                    parser.exit(1, "Aborted.\n")
            apply_policy(directory, args)
        elif args.command == "install-host":
            from .install_host import install as register

            register(directory, args.chrome_id)
        elif args.command == "desktop":
            from .desktop_ui import run_desktop_companion

            run_desktop_companion(
                directory,
                use_tray=not args.no_tray,
                start_hidden=args.start_hidden,
            )
        elif args.command == "app":
            prior = signal.signal(signal.SIGTERM, terminate)
            try:
                run_app(directory, args)
            finally:
                signal.signal(signal.SIGTERM, prior)
        elif args.command in ("serve", "tunnel"):
            prior = signal.signal(signal.SIGTERM, terminate)
            try:
                run(directory, args)
            finally:
                signal.signal(signal.SIGTERM, prior)
        else:
            with state_lock(directory):
                if args.command == "init":
                    init(directory)
                else:
                    print(edit_projects(directory, args))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"gemini-bridge: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130)


if __name__ == "__main__":
    main()
