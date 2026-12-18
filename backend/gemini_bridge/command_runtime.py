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
from typing import Annotated, Literal
import uuid

import anyio
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .command_cancellation import CommandCancellation
from .command_policy import command_prefix
from .permission_scope import Scope
from .project_tree import _compile_search_pattern

ACTIONS = {"run_command", "command_status", "stop_command"}
MAX_ACTIVE = 6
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

    async def run(self, command, cwd, cid, project, timeout, background, bind_job=None, prepare_command=None):
        active = self.starting + sum(not job.done.is_set() for job in self.jobs.values())
        if active >= MAX_ACTIVE:
            raise ValueError("Too many commands are running. Stop a job and retry.")
        await anyio.lowlevel.checkpoint_if_cancelled()
        self.starting += 1
        job = None
        try:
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
                    watch_task = asyncio.create_task(self.watch(job))
                    self._watch_tasks.add(watch_task)
                    watch_task.add_done_callback(self._watch_tasks.discard)
                    if bind_job:
                        try:
                            bind_job(lambda: self.stop(job, "interrupted"), lambda: job.result(1).state)
                        except Exception:
                            await self.stop(job)
                            raise
            finally:
                self.starting -= 1
            # 单次 HTTP 同步等待上限 45 秒，避免长命令触发云端/代理读超时假断连；超时未完保留后台运行。
            early_wait = 1.5 if os.name == "nt" else 0.8
            wait_for = min(timeout, MAX_FOREGROUND_WAIT_SECONDS) if not background else min(timeout, early_wait)
            with anyio.move_on_after(wait_for):
                await job.done.wait()
            await anyio.lowlevel.checkpoint_if_cancelled()
            return job.result()
        except asyncio.CancelledError:
            if job is not None:
                with anyio.CancelScope(shield=True):
                    await self.stop(job)
            raise

    async def watch(self, job):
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


def register_commands(ctx):
    jobs = CommandJobs()
    mcp = ctx.mcp
    mcp.command_cancellation = CommandCancellation()

    def resolve(resolver, cid, action, arguments):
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

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def stop_command(job_id: str) -> CommandResult:
        """Stop your command's local process session and retain its last output."""
        cid, _, _ = ctx.current_call()
        return await jobs.stop(jobs.lookup(job_id, cid))

    ctx.register_tools(ACTIONS, resolve)
    ctx.shutdown.append(jobs.shutdown)
