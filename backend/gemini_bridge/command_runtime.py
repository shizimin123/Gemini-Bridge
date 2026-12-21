"""Run owner-approved local development commands and track their process sessions."""
import asyncio
from collections import OrderedDict
import contextlib
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from typing import Annotated, Any, Literal
import uuid

import anyio
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .command_cancellation import CommandCancellation
from .command_policy import command_prefix
from .permission_scope import Scope
from .project_tree import _compile_search_pattern

ACTIONS = {"run_command", "run_commands", "command_status", "commands_status", "stop_command"}
MAX_ACTIVE = 8
MAX_HISTORY = 32
LOG_LIMIT = 256_000
WINDOWS_TERMINATE_TIMEOUT = 3.0
WINDOWS_DRAIN_TIMEOUT = 1.5
MAX_FOREGROUND_WAIT_SECONDS = 45.0
MAX_STATUS_WAIT_SECONDS = 45.0
_JOB_ID_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"

_ERROR_LINE_RE = re.compile(
    r"(?:"
    r"^\s*\[ERROR\]"
    r"|BUILD FAILURE"
    r"|COMPILATION ERROR"
    r"|CompilationFailureException"
    r"|Tests run:.*\b(?:Failures|Errors):\s*[1-9]\d*"
    r"|\bCaused by:"
    r"|\berror\s+TS\d+:"
    r"|:\d+(?::\d+)?:\s*(?:fatal\s+)?error:"
    r"|^Traceback \(most recent call last\):"
    r"|\b(?:AssertionError|SyntaxError|TypeError|NameError|ImportError|ModuleNotFoundError|AttributeError|KeyError|ValueError|RuntimeError|OSError):"
    r"|\berror\[[A-Z0-9]+\]:"
    r"|\bnpm ERR!"
    r"|^\s*(?:ERROR|FATAL|PANIC|FAIL|FAILED)\b[:\s]"
    r"|^\s*(?:error|fatal|panic):(?:\s|$)"
    r")",
    re.MULTILINE,
)


def _extract_matching_blocks(
    stdout_text: str,
    stderr_text: str,
    pattern: re.Pattern,
    *,
    context: int = 2,
    max_chars: int = 2000,
) -> str:
    streams = [(label, txt) for label, txt in (("stderr", stderr_text), ("stdout", stdout_text)) if txt]
    if not streams:
        return ""
    multi_stream = len(streams) > 1
    out_lines: list[str] = []
    used = 0
    truncated = False
    budget = max(64, max_chars - 36)

    def append_line(line: str) -> bool:
        nonlocal used, truncated
        addition = len(line) + (1 if out_lines else 0)
        if used + addition > budget:
            truncated = True
            return False
        out_lines.append(line)
        used += addition
        return True

    for label, text in streams:
        lines = text.splitlines()
        hit_indices = [idx for idx, line in enumerate(lines) if pattern.search(line)]
        if not hit_indices:
            continue
        intervals: list[list[int]] = []
        for idx in hit_indices:
            lo = max(0, idx - context)
            hi = min(len(lines), idx + context + 1)
            if intervals and lo <= intervals[-1][1]:
                intervals[-1][1] = max(intervals[-1][1], hi)
            else:
                intervals.append([lo, hi])
        if multi_stream and not append_line(f"[{label}]"):
            break
        for b_idx, (lo, hi) in enumerate(intervals):
            if b_idx > 0 and not append_line("..."):
                break
            for line_idx in range(lo, hi):
                snippet = lines[line_idx]
                if len(snippet) > 300:
                    snippet = snippet[:297] + "..."
                if not append_line(f"L{line_idx + 1}: {snippet}"):
                    break
            if truncated:
                break
        if truncated:
            break

    if not out_lines:
        return ""
    if truncated:
        out_lines.append("...(truncated matching output)...")
    return "\n".join(out_lines)


async def signal_tree(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    if sys.platform.startswith("linux") and (pkill := shutil.which("pkill")):
        command = await asyncio.create_subprocess_exec(
            pkill, "-" + sig.name[3:], "-s", str(pid),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await command.wait()


def _decode_output(data: bytes) -> str:
    """优先按 UTF-8 解码，Windows 混合/本地页输出回落 CP936/MBCS 避免中文系统报错乱码。"""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if os.name != "nt":
            return data.decode("utf-8", "replace")
        parts: list[str] = []
        for line in data.splitlines(keepends=True):
            try:
                parts.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                try:
                    parts.append(line.decode("mbcs"))
                except UnicodeDecodeError:
                    parts.append(line.decode("utf-8", "replace"))
        return "".join(parts)


def _format_spawn_error(exc: OSError) -> Exception | None:
    if os.name == "nt" and getattr(exc, "winerror", None) == 786:
        return PermissionError(
            "Windows endpoint security policy blocked starting the command shell "
            "(WinError 786: 管理员用策略规则限制了进程启动). "
            "This is not a command syntax error; please check local security software "
            "(e.g. Tianqing/EDR) process-creation rules or allowlist Gemini Bridge and PowerShell child execution."
        )
    return None


class CommandSpec(BaseModel, extra="forbid"):
    command: Annotated[str, Field(min_length=1, max_length=16000)]
    cwd: str = "."
    name: Annotated[str | None, Field(max_length=64)] = None


class CommandResult(BaseModel):
    job_id: str
    project: str
    cwd: str
    state: str
    exit_code: int | None
    stdout_tail: str
    stderr_tail: str
    elapsed_seconds: float
    error_highlights: str | None = None
    filtered_output: str | None = None


@dataclass
class Job:
    id: str
    cid: str
    project: str
    cwd: Path
    proc: asyncio.subprocess.Process
    started: float = field(default_factory=time.monotonic)
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    finished: float | None = None
    stop_reason: str | None = None
    windows_job: object | None = None
    pooled_execution: object | None = None

    def result(
        self,
        tail_bytes: int = 8000,
        *,
        mode: str = "tail",
        filter_pattern: str | None = None,
        filter_regex: bool = False,
    ):
        state = "running"
        exit_code = self.proc.returncode if self.done.is_set() else None
        if self.done.is_set():
            state = self.stop_reason or ("succeeded" if exit_code == 0 else "failed")
        compiled_filter = None
        if filter_pattern:
            compiled_filter = _compile_search_pattern(filter_pattern, regex=filter_regex, case_sensitive=False)

        if mode == "head":
            out = _decode_output(self.stdout[:tail_bytes])
            err = _decode_output(self.stderr[:tail_bytes])
        else:
            out = _decode_output(self.stdout[-tail_bytes:])
            err = _decode_output(self.stderr[-tail_bytes:])

        truncated_failure = (
            self.done.is_set()
            and exit_code not in (None, 0)
            and (len(self.stdout) > tail_bytes or len(self.stderr) > tail_bytes)
        )
        need_full = mode == "errors" or truncated_failure or compiled_filter is not None
        full_out = _decode_output(self.stdout) if need_full else ""
        full_err = _decode_output(self.stderr) if need_full else ""

        error_highlights = None
        if mode == "errors":
            error_highlights = _extract_matching_blocks(
                full_out, full_err, _ERROR_LINE_RE, context=2, max_chars=min(tail_bytes, 6000)
            ) or None
        elif truncated_failure:
            error_highlights = _extract_matching_blocks(
                full_out, full_err, _ERROR_LINE_RE, context=2, max_chars=2000
            ) or None

        filtered_output = None
        if compiled_filter is not None:
            filtered_output = _extract_matching_blocks(
                full_out, full_err, compiled_filter, context=2, max_chars=min(tail_bytes, 16000)
            )

        return CommandResult(
            job_id=self.id, project=self.project, cwd=str(self.cwd), state=state,
            exit_code=exit_code,
            stdout_tail=out, stderr_tail=err,
            elapsed_seconds=round((self.finished or time.monotonic()) - self.started, 3),
            error_highlights=error_highlights,
            filtered_output=filtered_output,
        )


class CommandJobs:
    def __init__(self):
        self.jobs = OrderedDict()
        self.starting = 0
        self._watch_tasks = set()
        self._windows_pool = None

    def start_background_prewarm(self) -> asyncio.Task | None:
        if os.name != "nt":
            return None
        from . import windows_shell_pool

        pool_binary = windows_shell_pool.resolve_pool_binary()
        if pool_binary is None or windows_shell_pool.pool_target_size() <= 0:
            return None
        if self._windows_pool is None:
            self._windows_pool = windows_shell_pool.WindowsShellPool()
        pool = self._windows_pool
        task = asyncio.create_task(pool.prewarm(pool_binary))
        pool._prewarm_tasks.add(task)
        task.add_done_callback(pool._prewarm_tasks.discard)
        return task

    def _new_job_id(self) -> str:
        # 4 位去歧义短 ID 避免长上下文抄错（权限靠 cid 隔离，内存仅保留小窗口）。
        for _ in range(32):
            candidate = "".join(secrets.choice(_JOB_ID_ALPHABET) for _ in range(4))
            if candidate not in self.jobs:
                return candidate
        return uuid.uuid4().hex[:6]

    def lookup(self, job_id, cid):
        job = self.jobs.get(job_id)
        if job is None and isinstance(job_id, str):
            job = self.jobs.get(job_id.strip())
        if job is None or job.cid != cid:
            running = [jid for jid, item in self.jobs.items() if item.cid == cid and not item.done.is_set()]
            recent = [jid for jid, item in reversed(self.jobs.items()) if item.cid == cid and item.done.is_set()][:5]
            parts = []
            if running:
                parts.append(f"Running job_id(s): {', '.join(running)}")
            if recent:
                parts.append(f"{'recent finished' if running else 'Recent finished job_id(s)'}: {', '.join(recent)}")
            hint = f" {'; '.join(parts)}." if parts else ""
            raise PermissionError(f"Unknown command job for this connection.{hint}")
        return job

    async def spawn(self, command, cwd, cid, project, prepare_command=None, *, on_spawn=None):
        active = self.starting + sum(not job.done.is_set() for job in self.jobs.values())
        if active >= MAX_ACTIVE:
            raise ValueError("Too many commands are running. Stop a job and retry.")
        await anyio.lowlevel.checkpoint_if_cancelled()
        self.starting += 1
        job = None
        try:
            env = {key: os.environ[key] for key in (
                "HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR",
            ) if key in os.environ}
            reply_env = {}
            if prepare_command:
                command, reply_env = prepare_command(cid, command)
            argv = ["/bin/sh", "-c", command]
            options = {"start_new_session": True}
            handle = None
            if os.name == "nt":
                from . import windows_shell_pool
                pool_binary = windows_shell_pool.resolve_pool_binary()
                if pool_binary is not None:
                    if self._windows_pool is None:
                        self._windows_pool = windows_shell_pool.WindowsShellPool()
                    with anyio.CancelScope(shield=True):
                        try:
                            execution = await self._windows_pool.acquire_and_dispatch(
                                pool_binary, command, cwd, reply_env
                            )
                        except OSError as exc:
                            formatted = _format_spawn_error(exc)
                            if formatted is not None:
                                raise formatted from exc
                            raise
                        job = Job(
                            self._new_job_id(), cid, project, cwd, execution,
                            windows_job=execution.worker.handle,
                            pooled_execution=execution,
                        )
                        self.jobs[job.id] = job
                        if on_spawn is not None:
                            on_spawn(job)
                        watch_task = asyncio.create_task(self.watch(job))
                        self._watch_tasks.add(watch_task)
                        watch_task.add_done_callback(self._watch_tasks.discard)
                        return job
                from . import windows_jobs
                handle, argv = windows_jobs.powershell_job(command)
                options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                env = windows_jobs.environment()
            env.update(reply_env)
            # Register the spawned process even if cancellation arrives during startup.
            with anyio.CancelScope(shield=True):
                try:
                    if handle is not None and getattr(handle, "direct", False):
                        from . import windows_jobs
                        proc = windows_jobs.spawn_direct_process(argv, cwd=cwd, env=env, handle=handle)
                    else:
                        proc = await asyncio.create_subprocess_exec(
                            *argv, cwd=cwd, env=env, **options,
                            stdin=asyncio.subprocess.DEVNULL,
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        )
                except OSError as exc:
                    if handle is not None:
                        handle.close()
                    formatted = _format_spawn_error(exc)
                    if formatted is not None:
                        raise formatted from exc
                    raise
                except BaseException:
                    if handle is not None:
                        handle.close()
                    raise
                job = Job(self._new_job_id(), cid, project, cwd, proc, windows_job=handle)
                self.jobs[job.id] = job
                if on_spawn is not None:
                    on_spawn(job)
                watch_task = asyncio.create_task(self.watch(job))
                self._watch_tasks.add(watch_task)
                watch_task.add_done_callback(self._watch_tasks.discard)
                return job
        finally:
            self.starting -= 1

    async def run(self, command, cwd, cid, project, timeout, background, bind_job=None, prepare_command=None):
        spawned: list[Job] = []
        try:
            job = await self.spawn(
                command, cwd, cid, project, prepare_command=prepare_command, on_spawn=spawned.append
            )
            if bind_job:
                try:
                    bind_job(lambda: self.stop(job, "interrupted"), lambda: job.result(1).state)
                except Exception:
                    await self.stop(job)
                    raise
            # 单次 HTTP 同步等待上限 45 秒，避免长命令触发云端/代理读超时假断连；超时未完保留后台运行。
            early_wait = 1.5 if os.name == "nt" else 0.8
            wait_for = min(timeout, MAX_FOREGROUND_WAIT_SECONDS) if not background else min(timeout, early_wait)
            with anyio.move_on_after(wait_for):
                await job.done.wait()
            await anyio.lowlevel.checkpoint_if_cancelled()
            return job.result()
        except asyncio.CancelledError:
            if spawned:
                with anyio.CancelScope(shield=True):
                    await self.stop(spawned[0])
            raise

    async def _watch_pooled(self, job):
        from .windows_shell_pool import drain_until_sentinel

        execution = job.pooled_execution
        worker = execution.worker
        reusable = False
        destroy_reason = "exited"
        drains = asyncio.gather(
            drain_until_sentinel(
                worker.proc.stdout,
                job.stdout,
                execution.done_out_re,
                exit_re=execution.exit_out_re,
                log_limit=LOG_LIMIT,
            ),
            drain_until_sentinel(
                worker.proc.stderr,
                job.stderr,
                execution.done_err_re,
                log_limit=LOG_LIMIT,
            ),
        )
        try:
            (out_status, out_rc), (err_status, _) = await drains
            if out_status == "done" and err_status == "done" and not execution.stopped:
                execution.returncode = 0 if out_rc is None else out_rc
                worker.uses += 1
                reusable = True
            else:
                if not execution.stopped:
                    deadline = time.monotonic() + WINDOWS_TERMINATE_TIMEOUT
                    while worker.proc is not None and worker.proc.returncode is None and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)
                    if worker.proc is not None and worker.proc.returncode is None:
                        worker.terminate()
                rc = worker.proc.returncode if worker.proc is not None else None
                execution.returncode = rc if rc is not None else 1
        except asyncio.CancelledError:
            if job.stop_reason is None:
                job.stop_reason = "failed"
            destroy_reason = "cancelled"
            reusable = False
            raise
        except Exception as exc:
            if job.stop_reason is None:
                job.stop_reason = "failed"
            job.stderr.extend(str(exc).encode("utf-8", "replace"))
            destroy_reason = "error"
            reusable = False
        finally:
            if not drains.done():
                worker.terminate()
                drains.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await drains
            if reusable and not execution.stopped and self._windows_pool is not None and worker.is_reusable():
                # 释放前先解绑 job.windows_job，避免已结束的作业继续持有活跃池 worker 句柄。
                job.windows_job = None
                await self._windows_pool.release(worker)
            else:
                destroyed_pid = execution.pid
                reason = "stopped" if execution.stopped else ("not_reusable" if reusable else destroy_reason)
                handle = worker.handle
                worker.terminate()
                deadline = time.monotonic() + WINDOWS_TERMINATE_TIMEOUT
                while time.monotonic() < deadline:
                    proc_exited = worker.proc is None or worker.proc.returncode is not None
                    job_empty = True
                    if handle is not None:
                        try:
                            job_empty = not handle.active_processes()
                        except Exception:
                            job_empty = True
                    if proc_exited and job_empty:
                        break
                    await asyncio.sleep(0.02)
                worker.destroy()
                if self._windows_pool is not None:
                    self._windows_pool.notify_worker_destroyed(destroyed_pid, reason)
            job.finished = time.monotonic()
            job.done.set()
            finished = [key for key, value in self.jobs.items() if value.done.is_set()]
            for key in finished[:-MAX_HISTORY]:
                self.jobs.pop(key, None)

    async def watch(self, job):
        if job.pooled_execution is not None:
            await self._watch_pooled(job)
            return

        async def capture(stream, buffer):
            while chunk := await stream.read(8192):
                buffer.extend(chunk)
                del buffer[:-LOG_LIMIT]

        drains = asyncio.gather(capture(job.proc.stdout, job.stdout), capture(job.proc.stderr, job.stderr))
        try:
            while job.proc.returncode is None:
                await asyncio.sleep(.05)
            if job.windows_job is not None:
                job.windows_job.terminate()
                deadline = time.monotonic() + WINDOWS_TERMINATE_TIMEOUT
                while job.windows_job.active_processes() and time.monotonic() < deadline:
                    await asyncio.sleep(.03)
                try:
                    await asyncio.wait_for(drains, WINDOWS_DRAIN_TIMEOUT)
                except TimeoutError:
                    drains.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await drains
                return
            await signal_tree(job.proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.shield(drains), .5)
            except TimeoutError:
                await signal_tree(job.proc.pid, signal.SIGKILL)
                try:
                    await asyncio.wait_for(drains, .5)
                except TimeoutError:
                    pass
            else:
                await signal_tree(job.proc.pid, signal.SIGKILL)
        except asyncio.CancelledError:
            if job.windows_job is not None:
                job.stop_reason = "failed"
            raise
        except Exception as exc:
            if job.windows_job is None:
                raise
            job.stop_reason = "failed"
            job.stderr.extend(str(exc).encode("utf-8", "replace"))
        finally:
            if not drains.done():
                if job.windows_job is not None:
                    with contextlib.suppress(Exception):
                        job.windows_job.terminate()
                drains.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await drains
            if job.windows_job is not None:
                job.windows_job.close()
            if hasattr(job.proc, "close"):
                job.proc.close()
            job.finished = time.monotonic()
            job.done.set()
            finished = [key for key, value in self.jobs.items() if value.done.is_set()]
            for key in finished[:-MAX_HISTORY]:
                self.jobs.pop(key, None)

    async def stop(self, job, reason="cancelled"):
        if not job.done.is_set():
            if job.pooled_execution is not None:
                if job.stop_reason is None:
                    job.stop_reason = reason
                job.pooled_execution.stopped = True
                job.pooled_execution.worker.terminate()
                await asyncio.wait_for(job.done.wait(), 5)
                return job.result()
            if job.proc.returncode is None and job.stop_reason is None:
                job.stop_reason = reason
            if job.windows_job is not None:
                if job.proc.returncode is None:
                    job.windows_job.terminate()
                    # The launched process may still be starting the shell.
                    if job.proc.returncode is None:
                        try:
                            job.proc.kill()
                        except ProcessLookupError:
                            pass
                await asyncio.wait_for(job.done.wait(), 5)
                return job.result()
            await signal_tree(job.proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(job.done.wait(), 1)
            except TimeoutError:
                await signal_tree(job.proc.pid, signal.SIGKILL)
                await asyncio.wait_for(job.done.wait(), 3)
        return job.result()

    async def shutdown(self):
        await asyncio.gather(*(self.stop(job) for job in list(self.jobs.values())
                               if not job.done.is_set()), return_exceptions=True)
        if self._windows_pool is not None:
            await self._windows_pool.close()


def _summarize_command_items(items: list[dict]) -> dict:
    return {
        "total": len(items),
        "succeeded": sum(1 for item in items if item["state"] == "succeeded"),
        "failed": sum(1 for item in items if item["state"] in ("failed", "cancelled", "timed_out", "interrupted")),
        "running": sum(1 for item in items if item["state"] == "running"),
        "not_run": sum(1 for item in items if item["state"] == "not_run"),
    }


def register_commands(ctx):
    jobs = CommandJobs()
    mcp = ctx.mcp
    mcp.command_jobs = jobs
    mcp.command_cancellation = CommandCancellation()

    def resolve(resolver, cid, action, arguments):
        if action == "commands_status":
            job_ids = arguments["job_ids"]
            first = jobs.lookup(job_ids[0], cid)
            for jid in job_ids[1:]:
                jobs.lookup(jid, cid)
            return Scope(first.project, (), [], f"{action} {','.join(job_ids)}")
        if action == "run_commands":
            commands = arguments["commands"]
            if not commands:
                raise ValueError("Provide at least one command.")
            project, _, checkout = resolver.projects.select(arguments["project"], arguments["worktree"])
            targets: list[str] = []
            prefixes: list[str | None] = []
            for item in commands:
                command = item["command"]
                if not command.strip() or "\0" in command:
                    raise ValueError("Provide non-empty shell commands without NUL characters.")
                cwd = resolver.projects.path(checkout, item.get("cwd", "."))
                if not cwd.is_dir() or resolver.owner(cwd) != project:
                    raise PermissionError("Command working directory must belong to the registered project.")
                cwd_str = str(cwd)
                if cwd_str not in targets:
                    targets.append(cwd_str)
                prefixes.append(command_prefix(command))
            return Scope(
                project,
                ("command",),
                targets,
                f"{action} · {len(commands)} commands · {targets[0]}"[:1800],
                command_prefixes=tuple(prefixes),
                impact_key="approval.impact.run_commands",
                impact_args={"count": len(commands), "cwd": targets[0]},
            )
        if action != "run_command":
            job = jobs.lookup(arguments["job_id"], cid)
            return Scope(job.project, (), [], f"{action} {job.id}")
        command = arguments["command"]
        if not command.strip() or "\0" in command:
            raise ValueError("Provide a non-empty shell command without NUL characters.")
        project, _, checkout = resolver.projects.select(arguments["project"], arguments["worktree"])
        cwd = resolver.projects.path(checkout, arguments["cwd"])
        if not cwd.is_dir() or resolver.owner(cwd) != project:
            raise PermissionError("Command working directory must belong to the registered project.")
        return Scope(project, ("command",), [str(cwd)], f"{action} · {cwd}"[:1800],
                     command_prefix=command_prefix(command), impact_key="approval.impact.run_command",
                     impact_args={"cwd": str(cwd)})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def run_command(command: Annotated[str, Field(min_length=1, max_length=16000)],
                          cwd: str = ".",
                          timeout_seconds: Annotated[float, Field(
                              gt=0, le=1800, description="Initial synchronous wait in seconds (single HTTP call is capped at 45s; longer commands automatically stay running in background and return state='running' with job_id for command_status)."
                          )] = 45,
                          background: bool = False, project: str | None = None,
                          worktree: str | None = None) -> CommandResult:
        """Run an owner-approved local shell command in a local project directory (在本机项目目录运行终端命令、测试或构建脚本，需本机确认). The working directory is project-scoped; commands use the local OS account. Use regular file and Git tools for those operations. Each run_command call waits at most 45s synchronously before returning state='running' with a short job_id (without killing the process), and supply background=true for dev servers or long builds; then follow up with command_status(job_id=..., wait_seconds=45) instead of Start-Sleep/sleep. If output is truncated on failure, error_highlights extracts root-cause error lines; use command_status with mode or filter_pattern for earlier logs."""
        cid, scope, _ = ctx.current_call()
        return await jobs.run(command, Path(scope.targets[0]), cid, scope.project, timeout_seconds, background,
                              bind_job=getattr(ctx.mcp.permissions, "bind_job", None),
                              prepare_command=getattr(ctx.mcp.permissions, "prepare_command", None))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def run_commands(
        commands: Annotated[list[CommandSpec], Field(min_length=1, max_length=6)],
        timeout_seconds: Annotated[float, Field(gt=0, le=1800)] = 45,
        background: bool = False,
        concurrency: Annotated[int, Field(ge=1, le=6)] = 4,
        output_mode: Literal["compact", "full"] = "compact",
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict[str, Any]:
        """Run 1–6 independent local shell commands concurrently in one call (在一次调用中并发运行多条本机独立命令，如单测/构建/lint，显著减少串行等待). Shares a single 45s synchronous wait cap; unfinished jobs keep running in background and return job_id for commands_status. output_mode='compact' keeps concise tails on passing commands and detailed tails + error_highlights on failures."""
        cid, scope, _ = ctx.current_call()
        _, _, checkout = ctx.projects.select(project, worktree)
        prepare_command = getattr(ctx.mcp.permissions, "prepare_command", None)
        bind_job = getattr(ctx.mcp.permissions, "bind_job", None)
        resolved_cwds = [ctx.projects.path(checkout, item.cwd) for item in commands]
        early_wait = 1.5 if os.name == "nt" else 0.8
        wait_budget = min(timeout_seconds, early_wait if background else MAX_FOREGROUND_WAIT_SECONDS)
        deadline = time.monotonic() + wait_budget
        sem = asyncio.Semaphore(min(concurrency, len(commands)))
        spawned_jobs: list[Job] = []
        results: list[dict | None] = [None] * len(commands)
        job_bound = False
        unspawned_failures = 0

        def aggregate_state() -> str:
            if not spawned_jobs:
                return "failed"
            states = [j.result(1).state for j in spawned_jobs]
            if any(s == "running" for s in states):
                return "running"
            if any(s == "interrupted" for s in states):
                return "interrupted"
            if unspawned_failures > 0 or any(s in ("failed", "cancelled", "timed_out") for s in states):
                return "failed"
            return "succeeded"

        async def stop_all():
            await asyncio.gather(*(jobs.stop(j, "interrupted") for j in list(spawned_jobs) if not j.done.is_set()), return_exceptions=True)

        def ensure_bound():
            nonlocal job_bound
            if not job_bound and bind_job and spawned_jobs:
                bind_job(stop_all, aggregate_state)
                job_bound = True

        def format_item(idx: int, spec: CommandSpec, job: Job | None, cwd: Path, error: str | None = None, state_override: str | None = None) -> dict:
            if job is None:
                return {
                    "index": idx,
                    "name": spec.name or f"cmd-{idx + 1}",
                    "command": spec.command,
                    "job_id": None,
                    "cwd": str(cwd),
                    "state": state_override or "failed",
                    "exit_code": None,
                    "elapsed_seconds": 0.0,
                    "stdout_tail": "",
                    "stderr_tail": error or "",
                    "error_highlights": None,
                }
            # 预判是否真正成功（排除 stop_reason 导致的非零语义终止）以决定 compact 尾部预算
            done_ok = job.done.is_set() and job.stop_reason is None and job.proc.returncode == 0
            tail = (800 if done_ok else 4000) if output_mode == "compact" else 6000
            res = job.result(tail)
            return {
                "index": idx,
                "name": spec.name or f"cmd-{idx + 1}",
                "command": spec.command,
                "job_id": res.job_id,
                "cwd": res.cwd,
                "state": res.state,
                "exit_code": res.exit_code,
                "elapsed_seconds": res.elapsed_seconds,
                "stdout_tail": res.stdout_tail,
                "stderr_tail": res.stderr_tail,
                "error_highlights": res.error_highlights,
            }

        async def run_one(idx: int, spec: CommandSpec, cwd: Path) -> None:
            nonlocal unspawned_failures
            async with sem:
                remaining = deadline - time.monotonic()
                if not background and remaining <= 0.05:
                    unspawned_failures += 1
                    results[idx] = format_item(idx, spec, None, cwd, error="Not started: batch wait budget elapsed.", state_override="not_run")
                    return
                try:
                    job = await jobs.spawn(
                        spec.command, cwd, cid, scope.project,
                        prepare_command=prepare_command, on_spawn=spawned_jobs.append,
                    )
                except Exception as exc:
                    unspawned_failures += 1
                    results[idx] = format_item(idx, spec, None, cwd, error=str(exc), state_override="failed")
                    return
                ensure_bound()
                if not background:
                    wait_for = max(0.0, deadline - time.monotonic())
                    if wait_for > 0 and not job.done.is_set():
                        with anyio.move_on_after(wait_for):
                            await job.done.wait()
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    results[idx] = format_item(idx, spec, job, cwd)
                    return
            # 后台模式在释放并发槽后再等共享秒挂检测窗口，避免阻塞其余命令启动
            wait_for = max(0.0, deadline - time.monotonic())
            if wait_for > 0 and not job.done.is_set():
                with anyio.move_on_after(wait_for):
                    await job.done.wait()
            await anyio.lowlevel.checkpoint_if_cancelled()
            results[idx] = format_item(idx, spec, job, cwd)

        tasks = [
            asyncio.create_task(run_one(idx, spec, cwd))
            for idx, (spec, cwd) in enumerate(zip(commands, resolved_cwds))
        ]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.gather(*(jobs.stop(j) for j in list(spawned_jobs) if not j.done.is_set()), return_exceptions=True)
            raise

        items = [item for item in results if item is not None]
        return {
            "project": scope.project,
            "output_mode": output_mode,
            "summary": _summarize_command_items(items),
            "results": items,
        }

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def command_status(
        job_id: str,
        tail_bytes: Annotated[int, Field(ge=1, le=LOG_LIMIT)] = 8000,
        mode: Literal["tail", "head", "errors"] = "tail",
        filter_pattern: Annotated[str | None, Field(max_length=256)] = None,
        filter_regex: bool = False,
        wait_seconds: Annotated[float, Field(ge=0, le=60, description="Wait in seconds (0–45 recommended; values >45 are capped at 45s per HTTP call).")] = 0,
    ) -> CommandResult:
        """Read stdout/stderr, status and exit code of your command. Pass wait_seconds (0–45 recommended; single call capped at 45s) to wait until completion or timeout (returns immediately when finished; prefer this over Start-Sleep/sleep polling). Use mode='head' for earliest output, 'errors' to extract error blocks, or filter_pattern (literal or filter_regex=true) to search the retained 256 KiB buffer."""
        cid, _, _ = ctx.current_call()
        job = jobs.lookup(job_id, cid)
        effective_wait = min(wait_seconds, MAX_STATUS_WAIT_SECONDS)
        if effective_wait > 0 and not job.done.is_set():
            with anyio.move_on_after(effective_wait):
                await job.done.wait()
        return job.result(
            tail_bytes,
            mode=mode,
            filter_pattern=filter_pattern,
            filter_regex=filter_regex,
        )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def commands_status(
        job_ids: Annotated[list[str], Field(min_length=1, max_length=12)],
        wait_seconds: Annotated[float, Field(ge=0, le=60)] = 0,
        wait_mode: Literal["any", "all"] = "all",
        tail_bytes: Annotated[int, Field(ge=1, le=LOG_LIMIT)] = 4000,
        mode: Literal["tail", "head", "errors"] = "tail",
    ) -> dict[str, Any]:
        """Check status and logs of multiple background command jobs in one call (批量查询并等待多个后台命令作业，支持 wait_mode='any'|'all'，避免逐个轮询)."""
        cid, _, _ = ctx.current_call()
        looked_up = [jobs.lookup(jid, cid) for jid in job_ids]
        effective_wait = min(wait_seconds, MAX_STATUS_WAIT_SECONDS)
        pending = [job for job in looked_up if not job.done.is_set()]
        if effective_wait > 0 and pending:
            if wait_mode == "all":
                with anyio.move_on_after(effective_wait):
                    await asyncio.gather(*(job.done.wait() for job in pending))
            else:
                waiters = [asyncio.create_task(job.done.wait()) for job in pending]
                try:
                    done, remaining = await asyncio.wait(
                        waiters, timeout=effective_wait, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in remaining:
                        task.cancel()
                    if remaining:
                        await asyncio.gather(*remaining, return_exceptions=True)
                except asyncio.CancelledError:
                    for task in waiters:
                        task.cancel()
                    await asyncio.gather(*waiters, return_exceptions=True)
                    raise
        results = [job.result(tail_bytes, mode=mode).model_dump() for job in looked_up]
        return {
            "summary": _summarize_command_items(results),
            "results": results,
        }

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def stop_command(job_id: str) -> CommandResult:
        """Stop your command's local process session and retain its last output."""
        cid, _, _ = ctx.current_call()
        return await jobs.stop(jobs.lookup(job_id, cid))

    ctx.register_tools(ACTIONS, resolve)
    ctx.shutdown.append(jobs.shutdown)
