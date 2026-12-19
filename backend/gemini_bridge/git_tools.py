import asyncio
import os
import shlex
import subprocess
from pathlib import Path
from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from .files import build_path_guard
from .project_registry import require_git


MAX_GIT_OUTPUT_CHARS = 32000

_READ_SUBCOMMANDS = {
    "status": ["status"],
    "log": ["log"],
    "diff": ["diff"],
    "show": ["show"],
    "rev-parse": ["rev-parse"],
    "ls-files": ["ls-files"],
    "grep": ["grep"],
    "blame": ["blame"],
    "branches": ["branch", "-a", "-vv"],
    "remotes": ["remote", "-v"],
    "tags": ["tag", "--list"],
    "stash_list": ["stash", "list"],
}

_REDUNDANT_LIST_ARGS = {
    "branches": frozenset({"-a", "--all", "-v", "-vv", "--list"}),
    "remotes": frozenset({"-v", "--verbose"}),
    "tags": frozenset({"-l", "--list"}),
    "stash_list": frozenset(),
}

_EXEC_SUBCOMMANDS = {
    "add",
    "branch",
    "checkout",
    "cherry-pick",
    "commit",
    "fetch",
    "init",
    "merge",
    "pull",
    "push",
    "rebase",
    "reset",
    "restore",
    "rm",
    "switch",
    "tag",
}

_BLOCKED_FLAG_PREFIXES = (
    "-c",
    "--config",
    "--config-env",
    "--exec-path",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--template",
    "--upload-pack",
    "--receive-pack",
    "--exec",
    "--ext-diff",
    "--textconv",
    "--gui",
    "-C",
)


_GIT_ENV_ALLOWLIST = (
    "HOME",
    "PATH",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "GPG_TTY",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)


def _build_git_env() -> dict[str, str]:
    if os.name == "nt":
        from .windows_jobs import environment
        env = environment()
        for key in _GIT_ENV_ALLOWLIST:
            if key in os.environ and key not in env:
                env[key] = os.environ[key]
    else:
        env = {key: os.environ[key] for key in _GIT_ENV_ALLOWLIST if key in os.environ}
    extra_bins = [str(Path.home() / "bin"), str(Path.home() / ".local/bin")]
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for b in reversed(extra_bins):
        if b not in path_parts:
            path_parts.insert(0, b)
    env["PATH"] = os.pathsep.join(path_parts)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C.UTF-8")
    return env


def _validate_args(args: list[str], blocked: tuple[Path, ...], *, subcommand: str | None = None) -> None:
    after_double_dash = False
    skip_flag_check = False
    for arg in args:
        is_message_value = False
        if skip_flag_check:
            skip_flag_check = False
            is_message_value = True
        elif after_double_dash:
            pass
        elif arg == "--":
            after_double_dash = True
        else:
            # git grep 位于子命令后的 -c 表示 --count（计数），而非顶层 git -c 配置覆盖。
            if not (subcommand == "grep" and arg == "-c") and any(
                arg == p or arg.startswith(p + "=") or (len(p) == 2 and arg.startswith(p))
                for p in _BLOCKED_FLAG_PREFIXES
            ):
                raise ValueError(f"Disallowed git flag for security reasons: {arg}")
            if (
                (subcommand in (None, "commit", "tag", "merge") and arg in ("-m", "--message"))
                or (subcommand == "grep" and arg == "-e")
            ):
                skip_flag_check = True
        low = arg.lower()
        if not after_double_dash and not is_message_value and "file://" in low:
            raise ValueError("file:// remotes are not allowed.")
        for b in blocked:
            if str(b) in arg:
                raise PermissionError(f"Argument references a protected path: {arg}")


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...(truncated {len(text) - limit} chars)..."


def _run_git_sync(
    git_bin: str,
    repo_dir: Path,
    cmd_args: list[str],
    timeout_seconds: float,
    output_limit: int,
    *,
    ceiling_dir: Path | None = None,
) -> dict:
    command = [git_bin, "-C", str(repo_dir), *cmd_args]
    env = _build_git_env()
    if ceiling_dir is not None and ceiling_dir != repo_dir:
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling_dir)
    try:
        extra = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
        proc = subprocess.run(
            command,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            env=env,
            **extra,
        )
        return {
            "repo_path": str(repo_dir),
            "command": ["git", *cmd_args],
            "exit_code": proc.returncode,
            "timed_out": False,
            "stdout": _truncate(proc.stdout, output_limit),
            "stderr": _truncate(proc.stderr, output_limit),
        }
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "repo_path": str(repo_dir),
            "command": ["git", *cmd_args],
            "exit_code": None,
            "timed_out": True,
            "stdout": _truncate(out, output_limit),
            "stderr": _truncate(err, output_limit),
        }


def parse_git_read_query(query: str, args: list[str] | None = None) -> tuple[str, list[str]]:
    """Parse a read-only Git query into (action, args) without passing through a shell."""
    text = (query or "").strip()
    if not text:
        raise ValueError("Git query must not be empty.")
    if args:
        tokens = text.split()
        if tokens and tokens[0] == "git":
            tokens = tokens[1:]
        if len(tokens) != 1:
            raise ValueError("Pass only the git subcommand in 'query' when 'args' is also provided.")
        action = tokens[0]
        extra = [str(item) for item in args]
    else:
        try:
            tokens = shlex.split(text)
        except ValueError as exc:
            raise ValueError(f"Invalid git query syntax: {exc}") from exc
        if tokens and tokens[0] == "git":
            tokens = tokens[1:]
        if not tokens:
            raise ValueError("Git query must specify a read-only subcommand.")
        action, extra = tokens[0], tokens[1:]
    if action not in _READ_SUBCOMMANDS:
        allowed = ", ".join(sorted(_READ_SUBCOMMANDS))
        raise ValueError(f"Unsupported read-only git action {action!r}. Allowed: {allowed}")
    return action, extra


def execute_git_read_sync(
    repo_dir: Path,
    action: str,
    args: list[str],
    blocked: tuple[Path, ...],
    *,
    timeout_seconds: float = 15.0,
    max_output_chars: int = 16000,
    ceiling_dir: Path | None = None,
) -> dict:
    """Execute a validated read-only Git inspection command."""
    if not repo_dir.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {repo_dir}")
    if action not in _READ_SUBCOMMANDS:
        raise ValueError(f"Unsupported read-only git action: {action!r}")
    _validate_args(args, blocked, subcommand=action)
    base_args = list(_READ_SUBCOMMANDS[action])
    # Ignore redundant read-only listing flags (e.g. branches -a) while rejecting anything else.
    if action in _REDUNDANT_LIST_ARGS:
        allowed_redundant = _REDUNDANT_LIST_ARGS[action]
        if any(arg not in allowed_redundant for arg in args):
            raise ValueError(f"Action {action!r} does not accept extra args.")
        effective_args = []
    else:
        effective_args = args
    git_bin = require_git()
    return _run_git_sync(
        git_bin, repo_dir, [*base_args, *effective_args], timeout_seconds, max_output_chars,
        ceiling_dir=ceiling_dir,
    )


def add_git_tools(mcp, root: Path, bridge_dir: Path, projects) -> None:
    """Register safe read-only and user-approved mutating Git tools."""
    _, blocked = build_path_guard(root, bridge_dir)
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    mutating = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

    @mcp.tool(annotations=read_only)
    async def git_read(
        repo_path: str,
        action: Literal[
            "status",
            "log",
            "diff",
            "show",
            "rev-parse",
            "ls-files",
            "grep",
            "blame",
            "branches",
            "remotes",
            "tags",
            "stash_list",
        ] = "status",
        args: list[str] = [],
        timeout_seconds: Annotated[float, Field(ge=1.0, le=60.0)] = 15.0,
        max_output_chars: Annotated[int, Field(ge=500, le=MAX_GIT_OUTPUT_CHARS)] = 16000,
    ) -> dict:
        """Run read-only Git inspection commands on a local repository (查看本机 Git 仓库状态、提交日志、diff、分支、blame 等: status, log, diff, show, branches, remotes, etc.). Relative repo_path starts in the default project checkout."""
        repo_dir = projects.file_path(repo_path)
        return await asyncio.to_thread(
            execute_git_read_sync,
            repo_dir,
            action,
            args,
            blocked,
            timeout_seconds=timeout_seconds,
            max_output_chars=max_output_chars,
        )

    @mcp.tool(annotations=mutating)
    async def git_exec(
        repo_path: str,
        subcommand: Literal[
            "add",
            "branch",
            "checkout",
            "cherry-pick",
            "commit",
            "fetch",
            "init",
            "merge",
            "pull",
            "push",
            "rebase",
            "reset",
            "restore",
            "rm",
            "switch",
            "tag",
        ],
        args: list[str] = [],
        timeout_seconds: Annotated[float, Field(ge=1.0, le=180.0)] = 60.0,
        max_output_chars: Annotated[int, Field(ge=500, le=MAX_GIT_OUTPUT_CHARS)] = 16000,
    ) -> dict:
        """Run a state-changing or network Git command on a local repository (对本机 Git 仓库执行提交、切换分支、拉取、推送等操作: fetch, pull, push, switch, checkout, commit, merge, etc.). Relative repo_path starts in the default project checkout. Never passes through a shell. commit only accepts ['-m', '<message>'] (no --amend); add/rm/restore require '--' before explicit paths; checkout/switch/merge/rebase/cherry-pick/reset take a single ref."""
        if subcommand not in _EXEC_SUBCOMMANDS:
            raise ValueError(f"Unsupported git subcommand: {subcommand}")
        repo_dir = projects.file_path(repo_path)
        if not repo_dir.is_dir():
            raise FileNotFoundError(f"Repository directory does not exist: {repo_dir}")
        _validate_args(args, blocked, subcommand=subcommand)
        git_bin = require_git()
        return await asyncio.to_thread(
            _run_git_sync, git_bin, repo_dir, [subcommand, *args], timeout_seconds, max_output_chars
        )
