"""Reusable Windows PowerShell worker pool using a clean `-Command -` launch and a private Named Pipe."""
import asyncio
from collections import deque
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import uuid

POOL_DEFAULT_SIZE = 3
POOL_IDLE_TTL_SECONDS = 0.0
POOL_MAX_USES = 100
POOL_STARTUP_TIMEOUT_SECONDS = 10.0
POOL_PIPE_WRITE_TIMEOUT_SECONDS = 5.0
POOL_PIPE_BUFFER_SIZE = 131072
POOL_SPAWN_RETRY_DELAYS = (0.35, 0.7)

_SENTINEL_PREFIX = b"\n__GB_"
_ERROR_IO_PENDING = 997
_ERROR_PIPE_CONNECTED = 535
_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008


def _cancel_overlapped_io(pipe_handle, ov) -> None:
    """取消挂起的异步命名管道 I/O 并等待内核释放 OVERLAPPED 与缓冲引用。"""
    import pywintypes
    import win32file

    try:
        cancel_ex = getattr(win32file, "CancelIoEx", None)
        if cancel_ex is not None:
            cancel_ex(pipe_handle, ov)
        else:
            win32file.CancelIo(pipe_handle)
    except pywintypes.error:
        pass
    try:
        win32file.GetOverlappedResult(pipe_handle, ov, True)
    except pywintypes.error:
        pass


def pool_enabled() -> bool:
    raw = os.environ.get("GEMINI_BRIDGE_WINDOWS_SHELL_POOL", "").strip().casefold()
    return raw not in {"0", "false", "no", "off"}


def pool_target_size() -> int:
    """目标常驻预热数量，默认 3；可通过 GEMINI_BRIDGE_WINDOWS_SHELL_POOL_SIZE 调整（0..8）。"""
    raw = os.environ.get("GEMINI_BRIDGE_WINDOWS_SHELL_POOL_SIZE", "").strip()
    if not raw:
        return POOL_DEFAULT_SIZE
    try:
        value = int(raw)
    except ValueError:
        return POOL_DEFAULT_SIZE
    return max(0, min(8, value))


def pool_idle_limit() -> int:
    target = pool_target_size()
    return target if target > 0 else 2


def pool_idle_ttl() -> float:
    """空闲过期时间（秒），默认 0 表示常驻不过期。"""
    raw = os.environ.get("GEMINI_BRIDGE_WINDOWS_SHELL_POOL_IDLE_TTL", "").strip()
    if not raw:
        return POOL_IDLE_TTL_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return POOL_IDLE_TTL_SECONDS


def resolve_pool_binary() -> str | None:
    if os.name != "nt" or not pool_enabled():
        return None
    if os.environ.get("GEMINI_BRIDGE_WINDOWS_SHELL", "").strip().casefold() == "cmd":
        return None
    from . import windows_jobs

    binary = windows_jobs._resolve_powershell()
    if not binary or "windowsapps" in binary.casefold():
        return None
    return binary


def _build_bootstrap(pipe_short: str, ready_tok: str) -> bytes:
    """生成单行 ASCII 引导循环；不包外层 & {} 以保留命令内 `exit N` 直接退出语义。"""
    # PowerShell 5.1 `-Command -` 对多行脚本换行敏感，保持单行最稳妥。
    script = (
        "$ErrorActionPreference = 'Continue'; "
        "[Console]::OutputEncoding = $OutputEncoding = [Text.UTF8Encoding]::new($false); "
        "$__gb_init_cwd = (Get-Location).Path; "
        "$__gb_base = @{}; "
        "foreach ($__e in [Environment]::GetEnvironmentVariables().GetEnumerator()) { "
        "$__gb_base[[string]$__e.Key] = [string]$__e.Value }; "
        f"$__gb_c = [System.IO.Pipes.NamedPipeClientStream]::new('.', '{pipe_short}', [System.IO.Pipes.PipeDirection]::In); "
        "$__gb_c.Connect(5000); "
        "$__gb_r = [System.IO.StreamReader]::new($__gb_c, [Text.UTF8Encoding]::new($false)); "
        f"[Console]::Out.Write('{ready_tok}' + \"`n\"); [Console]::Out.Flush(); "
        "while ($null -ne ($__gb_line = $__gb_r.ReadLine())) { "
        "if (-not $__gb_line) { continue }; "
        "$__gb_req = $__gb_line | ConvertFrom-Json; "
        "$__gb_id = [string]$__gb_req.id; "
        "$__gb_rc = 0; $__gb_done = $false; "
        "try { "
        "Set-Location -LiteralPath ([string]$__gb_req.cwd) -ErrorAction Stop; "
        "if ($null -ne $__gb_req.env) { "
        "foreach ($__p in $__gb_req.env.PSObject.Properties) { "
        "[Environment]::SetEnvironmentVariable($__p.Name, [string]$__p.Value, 'Process') } }; "
        "$global:LASTEXITCODE = 0; $global:__gb_ok = $true; "
        "$__gb_sb = [ScriptBlock]::Create(([string]$__gb_req.cmd) + \"`n\" + '$global:__gb_ok = $?'); "
        "& $__gb_sb; "
        "$__gb_done = $true; "
        "if (-not $global:__gb_ok) { "
        "if ($global:LASTEXITCODE -and $global:LASTEXITCODE -ne 0) { $__gb_rc = [int]$global:LASTEXITCODE } "
        "else { $__gb_rc = 1 } } "
        "} catch { "
        "$__gb_done = $true; "
        "[Console]::Error.WriteLine($_.ToString()); "
        "if ($global:LASTEXITCODE -and $global:LASTEXITCODE -ne 0) { $__gb_rc = [int]$global:LASTEXITCODE } "
        "else { $__gb_rc = 1 } "
        "} finally { "
        "$__cur = [Environment]::GetEnvironmentVariables(); "
        "foreach ($__k in @($__cur.Keys)) { "
        "if (-not $__gb_base.ContainsKey($__k)) { [Environment]::SetEnvironmentVariable($__k, $null, 'Process') } "
        "elseif ($__cur[$__k] -cne $__gb_base[$__k]) { [Environment]::SetEnvironmentVariable($__k, $__gb_base[$__k], 'Process') } }; "
        "foreach ($__k in $__gb_base.Keys) { "
        "if (-not $__cur.Contains($__k)) { [Environment]::SetEnvironmentVariable($__k, $__gb_base[$__k], 'Process') } }; "
        "$ErrorActionPreference = 'Continue'; "
        "[Console]::OutputEncoding = $OutputEncoding = [Text.UTF8Encoding]::new($false); "
        "try { Set-Location -LiteralPath $__gb_init_cwd } catch {}; "
        "if ($__gb_done) { "
        "[Console]::Out.Write(\"`n__GB_DONE_\" + $__gb_id + '_' + $__gb_rc + \"__`n\"); [Console]::Out.Flush(); "
        "[Console]::Error.Write(\"`n__GB_DONE_\" + $__gb_id + \"__`n\"); [Console]::Error.Flush() "
        "} else { "
        "[Console]::Out.Write(\"`n__GB_EXIT_\" + $__gb_id + \"__`n\"); [Console]::Out.Flush(); "
        "[Console]::Error.Write(\"`n__GB_DONE_\" + $__gb_id + \"__`n\"); [Console]::Error.Flush() "
        "} "
        "} "
        "}\n"
    )
    return script.encode("ascii")


def _pending_keep_len(pending: bytearray, guard: int = 64) -> int:
    """计算需要暂留到下一轮匹配的末尾字节数，其余数据可立即刷入输出缓冲区。"""
    if not pending:
        return 0
    search_start = max(0, len(pending) - guard)
    idx = pending.rfind(_SENTINEL_PREFIX, search_start)
    if idx != -1:
        return len(pending) - idx
    max_pref = min(len(_SENTINEL_PREFIX) - 1, len(pending))
    for k in range(max_pref, 0, -1):
        if pending.endswith(_SENTINEL_PREFIX[:k]):
            return k
    return 0


def _append_limited(target: bytearray, data: bytes | bytearray, log_limit: int) -> None:
    if not data:
        return
    target.extend(data)
    if len(target) > log_limit:
        del target[:-log_limit]


async def drain_until_sentinel(
    reader,
    target_buf: bytearray,
    done_re: re.Pattern[bytes],
    *,
    exit_re: re.Pattern[bytes] | None = None,
    log_limit: int = 256_000,
) -> tuple[str, int | None]:
    """流式读取管道直到命中完成/退出哨兵或 EOF，返回 (status, exit_code)。"""
    pending = bytearray()
    while True:
        chunk = await reader.read(8192)
        if not chunk:
            if pending:
                _append_limited(target_buf, pending, log_limit)
            return ("eof", None)
        pending.extend(chunk)
        m_done = done_re.search(pending)
        if m_done is not None:
            _append_limited(target_buf, pending[: m_done.start()], log_limit)
            rc = int(m_done.group(1)) if m_done.lastindex else None
            return ("done", rc)
        if exit_re is not None:
            m_exit = exit_re.search(pending)
            if m_exit is not None:
                _append_limited(target_buf, pending[: m_exit.start()], log_limit)
                return ("exit", None)
        keep = _pending_keep_len(pending)
        flush_len = len(pending) - keep
        if flush_len > 0:
            _append_limited(target_buf, pending[:flush_len], log_limit)
            del pending[:flush_len]


def _make_sentinels(token: str) -> tuple[re.Pattern[bytes], re.Pattern[bytes], re.Pattern[bytes]]:
    tok = token.encode("ascii")
    done_out = re.compile(rb"\n__GB_DONE_" + tok + rb"_(-?\d+)__\n")
    exit_out = re.compile(rb"\n__GB_EXIT_" + tok + rb"__\n")
    done_err = re.compile(rb"\n__GB_DONE_" + tok + rb"__\n")
    return done_out, exit_out, done_err


class _PooledShellWorker:
    """单个常驻 PowerShell 进程及其独立 JobObject 与私有命名管道。"""

    def __init__(self, binary: str):
        self.binary = binary
        self.handle = None
        self.proc = None
        self.pipe_handle = None
        self.uses = 0
        self.last_used = time.monotonic()
        self.dead = False
        self._base_active_processes = 1
        self._destroyed = False
        self._state_lock = threading.Lock()

    def start(self) -> None:
        import pywintypes
        import win32event
        import win32file
        import win32pipe
        from . import windows_jobs

        name = "GeminiBridge-Shell-" + uuid.uuid4().hex
        pipe_name = r"\\.\pipe\\" + name
        ready_tok = "__GB_READY_" + uuid.uuid4().hex + "__"
        ready_bytes = ready_tok.encode("ascii")
        safe_cwd = Path(tempfile.gettempdir())

        job = None
        stopping = None
        pipe_handle = None
        ov = None
        ov_event = None
        connect_pending = False
        proc = None
        handle = None
        try:
            stopping = win32event.CreateEvent(None, True, False, name + "-stopping")
            job = windows_jobs.create_kill_on_close_job(name)
            handle = windows_jobs.PowerShellJob(job, stopping, direct=True)
            job = stopping = None

            pipe_mode = (
                win32pipe.PIPE_TYPE_BYTE
                | win32pipe.PIPE_WAIT
                | getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", _PIPE_REJECT_REMOTE_CLIENTS)
            )
            pipe_handle = win32pipe.CreateNamedPipe(
                pipe_name,
                win32pipe.PIPE_ACCESS_OUTBOUND | win32file.FILE_FLAG_OVERLAPPED,
                pipe_mode,
                1,
                POOL_PIPE_BUFFER_SIZE,
                POOL_PIPE_BUFFER_SIZE,
                0,
                None,
            )
            ov = pywintypes.OVERLAPPED()
            ov_event = win32event.CreateEvent(None, True, False, None)
            ov.hEvent = ov_event
            try:
                win32pipe.ConnectNamedPipe(pipe_handle, ov)
                connect_pending = True
            except pywintypes.error as exc:
                if exc.winerror == _ERROR_IO_PENDING:
                    connect_pending = True
                elif exc.winerror == _ERROR_PIPE_CONNECTED:
                    connect_pending = False
                else:
                    raise

            argv = [self.binary, "-NoLogo", "-NoProfile", "-Command", "-"]
            proc = windows_jobs.spawn_direct_process(
                argv, cwd=safe_cwd, env=windows_jobs.environment(), handle=handle, stdin_pipe=True
            )
            # 写入单行引导循环后立即关闭 stdin，确保后续命令里的子进程读取 stdin 时拿到 EOF。
            bootstrap = _build_bootstrap(name, ready_tok)
            proc.stdin.write(bootstrap)
            proc.stdin.flush()
            proc.stdin.close()
            proc.stdin = None

            deadline = time.monotonic() + POOL_STARTUP_TIMEOUT_SECONDS
            if connect_pending and ov_event is not None:
                while True:
                    wait_res = win32event.WaitForSingleObject(ov_event, 50)
                    if wait_res == win32event.WAIT_OBJECT_0:
                        connect_pending = False
                        break
                    if proc.returncode is not None:
                        raise RuntimeError(f"PowerShell worker exited during handshake (rc={proc.returncode}).")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for PowerShell worker pipe handshake.")

            self.handle = handle
            self.proc = proc
            self.pipe_handle = pipe_handle
            handle = proc = pipe_handle = None

            self._wait_ready(ready_bytes + b"\n", deadline)
            # Windows CREATE_NO_WINDOW 启动 powershell.exe 通常会伴随 conhost.exe 进入同一 Job，记录基线进程数。
            try:
                self._base_active_processes = max(1, int(self.handle.active_processes()))
            except Exception:
                self._base_active_processes = 1
            self.last_used = time.monotonic()
        except BaseException:
            if handle is not None:
                try:
                    handle.terminate()
                except Exception:
                    pass
            if pipe_handle is not None:
                if connect_pending and ov is not None:
                    _cancel_overlapped_io(pipe_handle, ov)
                try:
                    win32file.CloseHandle(pipe_handle)
                except Exception:
                    pass
            if proc is not None:
                try:
                    proc.close()
                except Exception:
                    pass
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            if job is not None:
                try:
                    job.Close()
                except Exception:
                    pass
            if stopping is not None:
                try:
                    stopping.Close()
                except Exception:
                    pass
            self.destroy()
            raise
        finally:
            if ov_event is not None:
                try:
                    ov_event.Close()
                except Exception:
                    pass

    def _wait_ready(self, ready_line: bytes, deadline: float) -> None:
        buf = bytearray()
        done_evt = threading.Event()
        err_box: list[BaseException] = []

        def read_until_ready() -> None:
            try:
                while ready_line not in buf:
                    chunk = self.proc.stdout._fp.read(1024)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > 16384:
                        del buf[:-16384]
            except BaseException as exc:
                err_box.append(exc)
            finally:
                done_evt.set()

        reader_thread = threading.Thread(target=read_until_ready, daemon=True)
        reader_thread.start()
        remaining = max(0.1, deadline - time.monotonic())
        if not done_evt.wait(timeout=remaining):
            self.terminate()
            done_evt.wait(timeout=1.0)
            raise TimeoutError("Timed out waiting for PowerShell worker ready signal.")
        if err_box:
            raise RuntimeError(f"PowerShell worker handshake read failed: {err_box[0]}") from err_box[0]
        if ready_line not in buf:
            err_tail = ""
            try:
                raw_err = self.proc.stderr._fp.read(2048)
                err_tail = raw_err.decode("utf-8", "replace").strip() if raw_err else ""
            except Exception:
                pass
            suffix = f": {err_tail}" if err_tail else ""
            raise RuntimeError(f"PowerShell worker exited before ready signal{suffix}")

    def send_command(
        self,
        token: str,
        command: str,
        cwd: Path,
        reply_env: dict[str, str] | None,
    ) -> None:
        import pywintypes
        import win32event
        import win32file

        if self.dead or self.pipe_handle is None or self.proc is None or self.proc.returncode is not None:
            raise BrokenPipeError("PowerShell worker is no longer running.")

        payload = (
            json.dumps(
                {"id": token, "cwd": str(cwd), "cmd": command, "env": reply_env or {}},
                ensure_ascii=True,
            )
            + "\n"
        ).encode("ascii")

        view = memoryview(payload)
        sent = 0
        deadline = time.monotonic() + POOL_PIPE_WRITE_TIMEOUT_SECONDS
        while sent < len(payload):
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            wov = pywintypes.OVERLAPPED()
            wov.hEvent = win32event.CreateEvent(None, True, False, None)
            try:
                try:
                    _, written = win32file.WriteFile(self.pipe_handle, view[sent:], wov)
                except pywintypes.error as exc:
                    if exc.winerror != _ERROR_IO_PENDING:
                        self.dead = True
                        raise BrokenPipeError(str(exc)) from exc
                    wait_res = win32event.WaitForSingleObject(wov.hEvent, remaining_ms)
                    if wait_res != win32event.WAIT_OBJECT_0:
                        self.terminate()
                        _cancel_overlapped_io(self.pipe_handle, wov)
                        raise TimeoutError("Timed out writing command to PowerShell worker pipe.")
                    written = win32file.GetOverlappedResult(self.pipe_handle, wov, True)
                if written <= 0:
                    self.dead = True
                    raise BrokenPipeError("Short write to PowerShell worker pipe.")
                sent += int(written)
            finally:
                try:
                    wov.hEvent.Close()
                except Exception:
                    pass

    def is_reusable(self, now: float | None = None) -> bool:
        if self.dead or self._destroyed or self.proc is None or self.handle is None or self.pipe_handle is None:
            return False
        if self.proc.returncode is not None:
            return False
        if self.uses >= POOL_MAX_USES:
            return False
        current = time.monotonic() if now is None else now
        ttl = pool_idle_ttl()
        if ttl > 0 and current - self.last_used >= ttl:
            return False
        try:
            # 仅在 Job 内没有超出基线（shell + 可选 conhost）的残留孙进程时才安全复用。
            return int(self.handle.active_processes()) <= self._base_active_processes
        except Exception:
            return False

    def terminate(self) -> None:
        self.dead = True
        if self.handle is not None:
            try:
                self.handle.terminate()
            except Exception:
                pass
        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.kill()
            except (ProcessLookupError, OSError):
                pass

    def destroy(self) -> None:
        with self._state_lock:
            if self._destroyed:
                return
            self._destroyed = True
            self.dead = True
            pipe_handle = self.pipe_handle
            self.pipe_handle = None
            proc = self.proc
            self.proc = None
            handle = self.handle
            self.handle = None

        if handle is not None:
            try:
                handle.terminate()
            except Exception:
                pass
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
        if pipe_handle is not None:
            try:
                import win32file

                win32file.CloseHandle(pipe_handle)
            except Exception:
                pass
        if proc is not None:
            try:
                proc.close()
            except Exception:
                pass
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


class PooledCommandExecution:
    """适配单个池化命令执行到 CommandJobs.Job.proc 接口。"""

    def __init__(self, worker: _PooledShellWorker, token: str):
        self.worker = worker
        self.token = token
        self.pid = worker.proc.pid
        self.returncode: int | None = None
        self.stopped = False
        self.done_out_re, self.exit_out_re, self.done_err_re = _make_sentinels(token)

    def kill(self) -> None:
        self.stopped = True
        self.worker.terminate()

    def close(self) -> None:
        # 共享 worker 的回收/销毁统一由 CommandJobs._watch_pooled 负责。
        pass


class WindowsShellPool:
    """轻量常驻 PowerShell 进程池：启动时后台预热，空闲复用热进程，回收后自动补齐。"""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._idle: deque[_PooledShellWorker] = deque()
        self._closed = False
        self._prewarm_enabled = False
        self._prewarm_binary: str | None = None
        self._prewarm_tasks: set[asyncio.Task] = set()
        self._spawning = 0
        self._in_use = 0

    def _log(self, message: str, *, level: int = logging.INFO) -> None:
        from .call_log import log_shell_pool

        log_shell_pool(message, level=level)

    def _spawn_worker_with_retry(
        self,
        binary: str,
        cancel_event: threading.Event | None = None,
    ) -> _PooledShellWorker:
        delays = (*POOL_SPAWN_RETRY_DELAYS, None)
        t0 = time.monotonic()
        for attempt, delay in enumerate(delays, start=1):
            if self._closed or (cancel_event is not None and cancel_event.is_set()):
                raise RuntimeError("Shell pool closed or cancelled.")
            worker = _PooledShellWorker(binary)
            try:
                worker.start()
                if self._closed or (cancel_event is not None and cancel_event.is_set()):
                    worker.destroy()
                    raise RuntimeError("Shell pool closed or cancelled.")
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                pid = worker.proc.pid if worker.proc is not None else None
                self._log(f"新建常驻 PowerShell pid={pid} elapsed={elapsed_ms}ms retry={attempt - 1}")
                return worker
            except OSError as exc:
                worker.destroy()
                if self._closed or (cancel_event is not None and cancel_event.is_set()):
                    raise RuntimeError("Shell pool closed or cancelled.") from exc
                if delay is not None and getattr(exc, "winerror", None) == 786:
                    self._log(
                        f"启动常驻 PowerShell 遇到 WinError 786，等待 {delay}s 后第 {attempt} 次重试",
                        level=logging.WARNING,
                    )
                    time.sleep(delay)
                    continue
                raise

    async def prewarm(self, binary: str | None = None, count: int | None = None) -> int:
        resolved = binary or resolve_pool_binary()
        target = pool_target_size() if count is None else max(0, count)
        if not resolved or target <= 0 or self._closed:
            return 0
        self._prewarm_enabled = True
        self._prewarm_binary = resolved
        stale: list[_PooledShellWorker] = []
        async with self._lock:
            now = time.monotonic()
            kept: deque[_PooledShellWorker] = deque()
            while self._idle:
                candidate = self._idle.popleft()
                if candidate.binary == resolved and candidate.is_reusable(now):
                    kept.append(candidate)
                else:
                    stale.append(candidate)
            self._idle = kept
            current_idle = len(self._idle)
            in_use = self._in_use
            need = max(0, target - current_idle - in_use - self._spawning)
            if need <= 0:
                return current_idle
            self._spawning += need
        for item in stale:
            item.destroy()

        self._log(
            f"后台预热 {need} 个常驻 PowerShell "
            f"(target={target}, idle={current_idle}, in_use={in_use}, binary={Path(resolved).name})"
        )
        cancel_evt = threading.Event()

        async def start_one() -> None:
            worker: _PooledShellWorker | None = None
            try:
                worker = await asyncio.to_thread(self._spawn_worker_with_retry, resolved, cancel_evt)
            except asyncio.CancelledError:
                cancel_evt.set()
                raise
            except Exception as exc:
                if not cancel_evt.is_set() and not self._closed:
                    self._log(f"后台预热常驻 PowerShell 失败: {exc}", level=logging.WARNING)
                return

            keep = False
            async with self._lock:
                if not self._closed and not cancel_evt.is_set() and len(self._idle) < target:
                    worker.last_used = time.monotonic()
                    self._idle.append(worker)
                    keep = True
            if not keep:
                worker.destroy()

        try:
            await asyncio.gather(*(start_one() for _ in range(need)))
        except asyncio.CancelledError:
            cancel_evt.set()
            raise
        finally:
            async with self._lock:
                self._spawning = max(0, self._spawning - need)
                ready_now = len(self._idle)
                pids = [w.proc.pid for w in self._idle if w.proc is not None]

        self._log(f"后台预热完成 ready={ready_now}/{target} in_use={self._in_use} pids={pids}")
        return ready_now

    def schedule_replenish(self) -> asyncio.Task | None:
        if self._closed or not self._prewarm_enabled or not self._prewarm_binary:
            return None
        if pool_target_size() <= 0:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        async def _run() -> None:
            try:
                await self.prewarm(self._prewarm_binary)
            except asyncio.CancelledError:
                pass

        task = loop.create_task(_run())
        self._prewarm_tasks.add(task)
        task.add_done_callback(self._prewarm_tasks.discard)
        return task

    def notify_worker_destroyed(self, pid: int | None, reason: str) -> None:
        self._in_use = max(0, self._in_use - 1)
        self._log(f"回收常驻 PowerShell pid={pid} reason={reason}")
        if self._prewarm_enabled and not self._closed:
            self.schedule_replenish()

    async def acquire_and_dispatch(
        self,
        binary: str,
        command: str,
        cwd: Path,
        reply_env: dict[str, str] | None,
    ) -> PooledCommandExecution:
        stale: list[_PooledShellWorker] = []
        worker: _PooledShellWorker | None = None
        remaining_idle = 0
        async with self._lock:
            now = time.monotonic()
            while self._idle:
                candidate = self._idle.pop()
                if candidate.binary == binary and candidate.is_reusable(now):
                    worker = candidate
                    self._in_use += 1
                    remaining_idle = len(self._idle)
                    break
                stale.append(candidate)
        for item in stale:
            item.destroy()

        token = uuid.uuid4().hex[:12]
        if worker is not None:
            pid = worker.proc.pid if worker.proc is not None else None
            try:
                await asyncio.to_thread(worker.send_command, token, command, cwd, reply_env)
                self._log(f"复用常驻 PowerShell pid={pid} uses={worker.uses} idle={remaining_idle}")
                return PooledCommandExecution(worker, token)
            except asyncio.CancelledError:
                async with self._lock:
                    self._in_use = max(0, self._in_use - 1)
                worker.destroy()
                raise
            except (BrokenPipeError, OSError, TimeoutError):
                async with self._lock:
                    self._in_use = max(0, self._in_use - 1)
                self._log(f"空闲 PowerShell pid={pid} 管道异常，重建新进程", level=logging.WARNING)
                worker.destroy()

        async with self._lock:
            self._spawning += 1
        fresh: _PooledShellWorker | None = None
        dispatched = False
        try:
            fresh = await asyncio.to_thread(self._spawn_worker_with_retry, binary)
            await asyncio.to_thread(fresh.send_command, token, command, cwd, reply_env)
            dispatched = True
        finally:
            async with self._lock:
                self._spawning = max(0, self._spawning - 1)
                if dispatched:
                    self._in_use += 1
            if not dispatched and fresh is not None:
                fresh.destroy()
        fresh_pid = fresh.proc.pid if fresh.proc is not None else None
        self._log(f"按需启动常驻 PowerShell pid={fresh_pid} (idle=0)")
        return PooledCommandExecution(fresh, token)

    async def release(self, worker: _PooledShellWorker) -> None:
        to_destroy: list[_PooledShellWorker] = []
        kept = False
        idle_count = 0
        need_replenish = False
        limit = pool_idle_limit()
        target = pool_target_size()
        pid = worker.proc.pid if worker.proc is not None else None
        async with self._lock:
            self._in_use = max(0, self._in_use - 1)
            now = time.monotonic()
            while self._idle and not self._idle[0].is_reusable(now):
                to_destroy.append(self._idle.popleft())
            if not self._closed and worker.is_reusable(now) and len(self._idle) < limit:
                worker.last_used = now
                self._idle.append(worker)
                kept = True
            else:
                to_destroy.append(worker)
            idle_count = len(self._idle)
            need_replenish = self._prewarm_enabled and (idle_count + self._in_use + self._spawning < target)
        for item in to_destroy:
            item.destroy()
        if kept:
            self._log(f"归还常驻 PowerShell pid={pid} uses={worker.uses} idle={idle_count}")
        elif not self._closed:
            self._log(f"释放并销毁多余/不可复用 PowerShell pid={pid} idle={idle_count}")
            if need_replenish:
                self.schedule_replenish()

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            tasks = list(self._prewarm_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        async with self._lock:
            items = list(self._idle)
            self._idle.clear()
            was_prewarmed = self._prewarm_enabled
        for item in items:
            item.destroy()
        if items or was_prewarmed:
            self._log(f"关闭常驻 PowerShell 池 closed={len(items)}")
