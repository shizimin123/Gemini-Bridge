import asyncio
import base64
import codecs
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from itertools import chain
from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, model_validator
from pathspec import GitIgnoreSpec
from .git_tools import execute_git_read_sync, parse_git_read_query
from .project_registry import git
from .platform_files import pin_parents, open_read, validate_windows_path


def find_rg() -> str | None:
    """Locate a local ripgrep (`rg`) binary, or return None if unavailable/disabled."""
    configured = os.environ.get("GEMINI_BRIDGE_RG_BIN")
    if configured is not None:
        cleaned = configured.strip()
        if not cleaned or cleaned.lower() in ("0", "off", "false", "none"):
            return None
        resolved = shutil.which(cleaned)
        if resolved:
            return resolved
        candidate = Path(cleaned).expanduser()
        return str(candidate) if candidate.is_file() else None
    found = shutil.which("rg")
    if found:
        return found
    if os.name == "nt":
        for candidate in (
            Path.home() / ".cache/opencode/bin/rg.exe",
            Path.home() / ".codefree-o/.cache/bin/rg.exe",
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def checked_path(projects, checkout, value):
    if os.name == "nt":
        validate_windows_path(value)
    given = checkout / value
    if ".." in given.parts or not given.is_relative_to(checkout):
        raise PermissionError("Path must be inside the selected checkout.")
    canonical = projects.path(checkout, str(given))
    if canonical != given:
        raise PermissionError("Symlinks are not allowed for this operation.")
    return canonical


@contextmanager
def regular_at(checkout, path):
    parts = path.relative_to(checkout).parts
    if not parts or any(s.casefold()==".git" for s in parts) or ".." in parts:
        raise PermissionError("Expected a project file, not a directory or Git metadata.")
    if os.name == "nt":
        with pin_parents(path), os.fdopen(open_read(path), "rb") as stream:
            yield stream, None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(checkout, flags)
    try:
        for component in parts[:-1]:
            nxt = os.open(component, flags, dir_fd=parent)
            os.close(parent)
            parent = nxt
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Only regular files are supported.")
            yield stream, parent
    finally:
        os.close(parent)


def filesystem_files(projects, checkout, folder, include_ignored, check_deadline=None):
    # Walk from the checkout so a scoped search inherits parent .gitignore files.
    # Keep only the branch leading to the requested folder before reaching it.
    start = folder if include_ignored else checkout
    rules_by_directory = {start: ()}
    for base, dirs, names in os.walk(start, followlinks=False):
        if check_deadline is not None:
            check_deadline()
        base = Path(base)
        rules = rules_by_directory.pop(base)
        try:
            checked_path(projects, checkout, base)
        except (PermissionError, FileNotFoundError):
            dirs.clear()
            continue
        ignore_file = base / ".gitignore"
        if not include_ignored and ".gitignore" in names:
            try:
                if stat.S_ISREG(ignore_file.lstat().st_mode):
                    with regular_at(checkout, ignore_file) as (stream, _):
                        first = stream.readline().removeprefix(codecs.BOM_UTF8)
                        lines = (os.fsdecode(line) for line in chain((first,), stream))
                        spec = GitIgnoreSpec.from_lines(lines)
                    rules += ((base, spec),)
            except FileNotFoundError:
                pass

        def ignored(path, directory=False):
            for origin, spec in reversed(rules):
                rel = path.relative_to(origin).as_posix() + ("/" if directory else "")
                match = spec.check_file(rel).include
                if match is not None:
                    return match
            return False

        kept = []
        for name in sorted(dirs):
            path = base / name
            if name.casefold() == ".git" or not (path.is_relative_to(folder) or folder.is_relative_to(path)):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                continue
            if not ignored(path, directory=True):
                kept.append(name)
                rules_by_directory[path] = rules
        dirs[:] = kept
        if base.is_relative_to(folder):
            for idx, name in enumerate(sorted(names)):
                if check_deadline is not None and (idx & 255) == 0:
                    check_deadline()
                if name.casefold() != ".git" and not ignored(base / name):
                    yield base / name


def files_under(projects, checkout, folder, ignored=False, check_deadline=None):
    if not folder.is_dir():
        raise ValueError("Search scope must be a directory.")
    if not ignored:
        rel = folder.relative_to(checkout).as_posix()
        try:
            entries = git(checkout, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--",
                          ":(literal)" + rel if rel != "." else ".")
        except FileNotFoundError:
            pass
        except subprocess.CalledProcessError as exc:
            if not exc.stderr.startswith(b"fatal: not a git repository"):
                raise
        else:
            for idx, name in enumerate(sorted(set(os.fsdecode(v) for v in entries.split(b"\0") if v))):
                if check_deadline is not None and (idx & 255) == 0:
                    check_deadline()
                yield checkout / name
            return
    yield from filesystem_files(projects, checkout, folder, ignored, check_deadline=check_deadline)


REGEX_SEARCH_TIMEOUT = 5.0
TEXT_RG_TIMEOUT = 15.0
BATCH_QUERY_TIMEOUT = 20.0
BATCH_TOTAL_TIMEOUT = 28.0
BATCH_CONCURRENCY = 4
BATCH_RG_THREADS = 4
BATCH_SINGLE_RG_THREADS = min(8, os.cpu_count() or 8)
MAX_REGEX_LINE_CHARS = 32_768
_DEFAULT_SKIP_DIRS = (
    "node_modules",
    "target",
    "dist",
    "build",
    ".idea",
    ".gradle",
    ".venv",
    "venv",
    "__pycache__",
    "unpackage",
    ".nuxt",
    ".next",
    ".cache",
)
_DEFAULT_TEXT_SKIP_EXTS = (
    "png", "jpg", "jpeg", "gif", "webp", "ico", "bmp", "tif", "tiff",
    "woff", "woff2", "ttf", "eot", "otf",
    "mp3", "mp4", "wav", "avi", "mov", "mkv", "flv", "webm",
    "pdf", "zip", "tar", "gz", "tgz", "7z", "rar",
    "jar", "war", "ear", "class", "exe", "dll", "so", "dylib",
    "pyc", "pyo", "bcmap", "min.js", "min.css", "map",
)


class _RgFallback(Exception):
    """Raised when ripgrep cannot evaluate a query and Python fallback should run."""


def _rg_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _decode_rg_value(obj: dict | None) -> str:
    if not isinstance(obj, dict):
        return ""
    text = obj.get("text")
    if isinstance(text, str):
        return text
    raw_b64 = obj.get("bytes")
    if isinstance(raw_b64, str):
        return base64.b64decode(raw_b64).decode("utf-8", errors="replace")
    return ""


def _char_column_from_byte_offset(line_text: str, byte_offset: int) -> int:
    if byte_offset <= 0:
        return 1
    raw = line_text.encode("utf-8", errors="replace")
    return len(raw[:byte_offset].decode("utf-8", errors="replace")) + 1


def _glob_matches(rel: str, filt: str, *, case_sensitive: bool) -> bool:
    name = rel if case_sensitive else rel.casefold()
    return fnmatch.fnmatchcase(name, filt) or fnmatch.fnmatchcase(name.rsplit("/", 1)[-1], filt)


def _normalize_rg_rel(checkout: Path, folder: Path, raw_rel: str) -> str | None:
    cleaned = raw_rel.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned == ".":
        return None
    full = folder / cleaned
    try:
        rel = full.relative_to(checkout).as_posix()
    except ValueError:
        return None
    if any(part.casefold() == ".git" for part in Path(rel).parts):
        return None
    return rel


def _terminate_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=0.5)
    except OSError:
        pass


def _start_stderr_drain(pipe, limit: int = 4096) -> tuple[threading.Thread, bytearray]:
    """Drain stderr in a daemon thread to avoid pipe buffer deadlocks on Windows."""
    buf = bytearray()

    def _drain() -> None:
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                if len(buf) < limit:
                    buf.extend(chunk[: limit - len(buf)])
        except (OSError, ValueError):
            pass

    thread = threading.Thread(target=_drain, daemon=True)
    thread.start()
    return thread, buf


def _rg_glob_args(checkout: Path, folder: Path, filt: str, case_sensitive: bool) -> list[str]:
    if (
        filt != "*"
        and not filt.startswith("!")
        and ("/" not in filt or (folder == checkout and "**" in filt))
    ):
        return ["--glob" if case_sensitive else "--iglob", filt]
    return []


def _rg_default_exclude_globs(
    checkout: Path,
    folder: Path,
    include_ignored: bool,
    *,
    text_mode: bool = False,
    filt: str = "*",
) -> list[str]:
    args = ["--glob", "!.git", "--glob", "!.git/**"]
    if include_ignored:
        return args
    rel_parts = {p.casefold() for p in folder.relative_to(checkout).parts}
    for dirname in _DEFAULT_SKIP_DIRS:
        if dirname.casefold() in rel_parts:
            continue
        args.extend(["--glob", f"!{dirname}/**", "--glob", f"!**/{dirname}/**"])
    if text_mode:
        filt_cf = filt.casefold()
        for ext in _DEFAULT_TEXT_SKIP_EXTS:
            if filt_cf.endswith("." + ext):
                continue
            args.extend(["--iglob", f"!*.{ext}"])
    return args


def _search_name_with_rg(
    rg_bin: str,
    projects,
    checkout: Path,
    folder: Path,
    query: str,
    filt: str,
    pattern: re.Pattern,
    case_sensitive: bool,
    include_ignored: bool,
    offset: int,
    limit: int,
    regex: bool,
    *,
    timeout_seconds: float | None = None,
    rg_threads: int | None = None,
):
    if not folder.is_dir():
        raise ValueError("Search scope must be a directory.")
    cmd = [
        rg_bin,
        "--files",
        "--hidden",
        "--no-messages",
        "--no-require-git",
        *_rg_default_exclude_globs(checkout, folder, include_ignored),
    ]
    if rg_threads is not None and rg_threads > 0:
        cmd.extend(["--threads", str(rg_threads)])
    cmd.extend(_rg_glob_args(checkout, folder, filt, case_sensitive))
    if include_ignored:
        cmd.append("--no-ignore")
    cmd.append(".")
    needle = query if case_sensitive else query.casefold()
    matches = []
    wanted = offset + limit + 1
    timed_out = threading.Event()
    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else (REGEX_SEARCH_TIMEOUT if regex else TEXT_RG_TIMEOUT)
    )
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(folder),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_rg_creationflags(),
        )
    except OSError as exc:
        raise _RgFallback(str(exc)) from exc

    stderr_thread, stderr_buf = _start_stderr_drain(proc.stderr)
    timer = threading.Timer(effective_timeout, lambda: (timed_out.set(), _terminate_proc(proc)))
    timer.daemon = True
    timer.start()
    early_stop = False
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if timed_out.is_set():
                break
            rel_text = raw_line.rstrip(b"\r\n").decode("utf-8", errors="surrogateescape")
            rel = _normalize_rg_rel(checkout, folder, rel_text)
            if not rel or not _glob_matches(rel, filt, case_sensitive=case_sensitive):
                continue
            name = rel if case_sensitive else rel.casefold()
            if regex:
                if not pattern.search(rel):
                    continue
            elif not (
                needle in name
                or fnmatch.fnmatchcase(name, needle)
                or fnmatch.fnmatchcase(name.rsplit("/", 1)[-1], needle)
            ):
                continue
            try:
                path = checked_path(projects, checkout, checkout / rel)
                if not path.is_file():
                    continue
            except (OSError, PermissionError):
                continue
            matches.append({"path": rel})
            if len(matches) >= wanted:
                early_stop = True
                _terminate_proc(proc)
                break
        rc = proc.wait()
        stderr_thread.join(timeout=1.0)
        if timed_out.is_set():
            if regex:
                raise ValueError("Regex search timed out; narrow the pattern, under path, or glob.")
            raise ValueError("Search timed out; narrow the under path, glob, or query.")
        if not early_stop and rc not in (0, 1):
            raise _RgFallback(bytes(stderr_buf).decode("utf-8", errors="replace"))
    finally:
        timer.cancel()
        _terminate_proc(proc)
        stderr_thread.join(timeout=0.5)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    matches.sort(key=lambda m: m["path"])
    page = matches[offset : offset + limit]
    return {
        "checkout": str(checkout),
        "mode": "name",
        "regex": regex,
        "group_by_file": False,
        "matches": page,
        "next_offset": offset + limit if len(matches) > offset + limit else None,
        "files_skipped_so_far": 0,
        "includes_untracked": True,
        "includes_ignored": include_ignored,
    }


def _search_text_with_rg(
    rg_bin: str,
    projects,
    checkout: Path,
    folder: Path,
    query: str,
    filt: str,
    case_sensitive: bool,
    include_ignored: bool,
    offset: int,
    limit: int,
    regex: bool,
    group_by_file: bool,
    *,
    timeout_seconds: float | None = None,
    rg_threads: int | None = None,
):
    if not folder.is_dir():
        raise ValueError("Search scope must be a directory.")
    cmd = [
        rg_bin,
        "--json",
        "--no-messages",
        "--hidden",
        "--no-require-git",
        "--max-filesize",
        "4M",
        "--max-columns",
        str(MAX_REGEX_LINE_CHARS),
        "--max-columns-preview",
        *_rg_default_exclude_globs(checkout, folder, include_ignored, text_mode=True, filt=filt),
    ]
    if rg_threads is not None and rg_threads > 0:
        cmd.extend(["--threads", str(rg_threads)])
    cmd.extend(_rg_glob_args(checkout, folder, filt, case_sensitive))
    if include_ignored:
        cmd.append("--no-ignore")
    cmd.append("--case-sensitive" if case_sensitive else "-i")
    if not regex:
        cmd.append("-F")
    cmd.extend(["--", query, "."])

    wanted = offset + limit + 1
    matches = []
    grouped: dict[str, dict] = {}
    skipped = 0
    checked_cache: dict[str, bool] = {}
    timed_out = threading.Event()
    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else (REGEX_SEARCH_TIMEOUT if regex else TEXT_RG_TIMEOUT)
    )

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(folder),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_rg_creationflags(),
        )
    except OSError as exc:
        raise _RgFallback(str(exc)) from exc

    stderr_thread, stderr_buf = _start_stderr_drain(proc.stderr)
    timer = threading.Timer(effective_timeout, lambda: (timed_out.set(), _terminate_proc(proc)))
    timer.daemon = True
    timer.start()
    early_stop = False

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if timed_out.is_set():
                break
            try:
                event = json.loads(raw_line)
            except ValueError:
                continue
            if event.get("type") != "match":
                continue
            data = event.get("data") or {}
            raw_rel = _decode_rg_value(data.get("path"))
            rel = _normalize_rg_rel(checkout, folder, raw_rel)
            if not rel or not _glob_matches(rel, filt, case_sensitive=case_sensitive):
                continue

            allowed = checked_cache.get(rel)
            if allowed is None:
                try:
                    path = checked_path(projects, checkout, checkout / rel)
                    allowed = path.is_file()
                except (OSError, PermissionError):
                    allowed = False
                checked_cache[rel] = allowed
            if not allowed:
                continue

            submatches = data.get("submatches") or []
            if not submatches:
                if regex:
                    skipped += 1
                continue
            line_text = _decode_rg_value(data.get("lines")).rstrip("\r\n")
            if regex and len(line_text) > MAX_REGEX_LINE_CHARS:
                skipped += 1
                continue

            line_no = int(data.get("line_number") or 1)
            byte_start = int(submatches[0].get("start") or 0)
            col = _char_column_from_byte_offset(line_text, byte_start)
            left = max(0, (col - 1) - 70)
            excerpt = line_text[left:left + 220]

            if group_by_file:
                existing = grouped.get(rel)
                if existing is None:
                    if len(grouped) >= wanted:
                        early_stop = True
                        _terminate_proc(proc)
                        break
                    grouped[rel] = {
                        "path": rel,
                        "match_count": 1,
                        "first_line": line_no,
                        "first_column": col,
                        "excerpt": excerpt,
                    }
                else:
                    existing["match_count"] += 1
                    if (line_no, col) < (existing["first_line"], existing["first_column"]):
                        existing["first_line"] = line_no
                        existing["first_column"] = col
                        existing["excerpt"] = excerpt
            else:
                matches.append({"path": rel, "line": line_no, "column": col, "excerpt": excerpt})
                if len(matches) >= wanted:
                    early_stop = True
                    _terminate_proc(proc)
                    break

        rc = proc.wait()
        stderr_thread.join(timeout=1.0)
        if timed_out.is_set():
            if regex:
                raise ValueError("Regex search timed out; narrow the pattern, under path, or glob.")
            raise ValueError("Search timed out; narrow the under path, glob, or query.")
        if not early_stop and rc not in (0, 1):
            raise _RgFallback(bytes(stderr_buf).decode("utf-8", errors="replace"))
    finally:
        timer.cancel()
        _terminate_proc(proc)
        stderr_thread.join(timeout=0.5)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    if group_by_file:
        matches = sorted(
            grouped.values(),
            key=lambda m: (m["path"], m["first_line"], m["first_column"]),
        )
    else:
        matches.sort(key=lambda m: (m["path"], m["line"], m["column"]))
    page = matches[offset : offset + limit]
    return {
        "checkout": str(checkout),
        "mode": "text",
        "regex": regex,
        "group_by_file": group_by_file,
        "matches": page,
        "next_offset": offset + limit if len(matches) > offset + limit else None,
        "files_skipped_so_far": skipped,
        "includes_untracked": True,
        "includes_ignored": include_ignored,
    }


def _finalize_batch_rg_results(
    states: list[dict],
    checkout: Path,
    timed_out: bool,
    *,
    is_text: bool,
) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for st in states:
        item = st["item"]
        incomplete_timeout = timed_out and not st["done"]
        if is_text and item.group_by_file:
            all_matches = sorted(
                st["grouped"].values(),
                key=lambda m: (m["path"], m["first_line"], m["first_column"]),
            )
        elif is_text:
            all_matches = sorted(
                st["matches"],
                key=lambda m: (m["path"], m["line"], m["column"]),
            )
        else:
            all_matches = sorted(st["matches"], key=lambda m: m["path"])

        page = all_matches[item.offset : item.offset + item.limit]
        if incomplete_timeout and not page:
            out[st["idx"]] = {
                "ok": False,
                "query": item.query,
                "mode": item.mode,
                "under": item.under,
                "error": "Search timed out; narrow the under path, glob, or query.",
            }
            continue
        if is_text and not item.group_by_file and item.context_lines > 0 and page:
            _attach_context_lines(checkout, page, item.context_lines)
        entry = {
            "ok": True,
            "query": item.query,
            "mode": item.mode,
            "under": item.under,
            "matches": page,
            "next_offset": item.offset + item.limit if len(all_matches) > item.offset + item.limit else None,
        }
        if incomplete_timeout:
            entry["partial"] = True
            entry["warning"] = (
                "Search timed out before scanning all files; narrow the under path or glob for exhaustive results."
            )
        out[st["idx"]] = entry
    return out


def _batch_search_name_with_rg(
    rg_bin: str,
    projects,
    checkout: Path,
    folder: Path,
    items: list[tuple[int, "SearchQuery"]],
    glob_str: str,
    case_sensitive: bool,
    include_ignored: bool,
    *,
    timeout_seconds: float,
    rg_threads: int | None = None,
) -> dict[int, dict]:
    """Run multiple literal name queries sharing one scope via a single ripgrep --files scan."""
    if not folder.is_dir():
        raise ValueError("Search scope must be a directory.")
    filt = glob_str if case_sensitive else glob_str.casefold()
    cmd = [
        rg_bin,
        "--files",
        "--hidden",
        "--no-messages",
        "--no-require-git",
        *_rg_default_exclude_globs(checkout, folder, include_ignored, text_mode=False),
    ]
    if rg_threads is not None and rg_threads > 0:
        cmd.extend(["--threads", str(rg_threads)])
    cmd.extend(_rg_glob_args(checkout, folder, filt, case_sensitive))
    if include_ignored:
        cmd.append("--no-ignore")
    cmd.append(".")

    states = [
        {
            "idx": idx,
            "item": item,
            "needle": item.query if case_sensitive else item.query.casefold(),
            "wanted": item.offset + item.limit + 1,
            "matches": [],
            "done": False,
        }
        for idx, item in items
    ]
    checked_cache: dict[str, bool] = {}
    timed_out = threading.Event()

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(folder),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_rg_creationflags(),
        )
    except OSError as exc:
        raise _RgFallback(str(exc)) from exc

    stderr_thread, stderr_buf = _start_stderr_drain(proc.stderr)
    timer = threading.Timer(timeout_seconds, lambda: (timed_out.set(), _terminate_proc(proc)))
    timer.daemon = True
    timer.start()
    early_stop = False

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if timed_out.is_set():
                break
            rel_text = raw_line.rstrip(b"\r\n").decode("utf-8", errors="surrogateescape")
            rel = _normalize_rg_rel(checkout, folder, rel_text)
            if not rel or not _glob_matches(rel, filt, case_sensitive=case_sensitive):
                continue
            name = rel if case_sensitive else rel.casefold()
            base_name = name.rsplit("/", 1)[-1]
            matching_states = [
                st
                for st in states
                if not st["done"]
                and (
                    st["needle"] in name
                    or fnmatch.fnmatchcase(name, st["needle"])
                    or fnmatch.fnmatchcase(base_name, st["needle"])
                )
            ]
            if not matching_states:
                continue

            allowed = checked_cache.get(rel)
            if allowed is None:
                try:
                    path = checked_path(projects, checkout, checkout / rel)
                    allowed = path.is_file()
                except (OSError, PermissionError):
                    allowed = False
                checked_cache[rel] = allowed
            if not allowed:
                continue

            for st in matching_states:
                st["matches"].append({"path": rel})
                if len(st["matches"]) >= st["wanted"]:
                    st["done"] = True

            if all(st["done"] for st in states):
                early_stop = True
                _terminate_proc(proc)
                break

        rc = proc.wait()
        stderr_thread.join(timeout=1.0)
        if not timed_out.is_set() and not early_stop and rc not in (0, 1):
            raise _RgFallback(bytes(stderr_buf).decode("utf-8", errors="replace"))
    finally:
        timer.cancel()
        _terminate_proc(proc)
        stderr_thread.join(timeout=0.5)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    return _finalize_batch_rg_results(states, checkout, timed_out.is_set(), is_text=False)


def _batch_search_text_with_rg(
    rg_bin: str,
    projects,
    checkout: Path,
    folder: Path,
    items: list[tuple[int, "SearchQuery"]],
    glob_str: str,
    case_sensitive: bool,
    include_ignored: bool,
    *,
    timeout_seconds: float,
    rg_threads: int | None = None,
) -> dict[int, dict]:
    """Run multiple literal text queries sharing one scope via a single ripgrep scan."""
    if not folder.is_dir():
        raise ValueError("Search scope must be a directory.")
    filt = glob_str if case_sensitive else glob_str.casefold()
    unique_queries = list(dict.fromkeys(item.query for _, item in items))
    cmd = [
        rg_bin,
        "--json",
        "--no-messages",
        "--hidden",
        "--no-require-git",
        "--max-filesize",
        "4M",
        "--max-columns",
        str(MAX_REGEX_LINE_CHARS),
        "--max-columns-preview",
        *_rg_default_exclude_globs(checkout, folder, include_ignored, text_mode=True, filt=filt),
    ]
    if rg_threads is not None and rg_threads > 0:
        cmd.extend(["--threads", str(rg_threads)])
    cmd.extend(_rg_glob_args(checkout, folder, filt, case_sensitive))
    if include_ignored:
        cmd.append("--no-ignore")
    cmd.append("--case-sensitive" if case_sensitive else "-i")
    cmd.append("-F")
    for q in unique_queries:
        cmd.append(f"--regexp={q}")
    cmd.extend(["--", "."])

    states = [
        {
            "idx": idx,
            "item": item,
            "needle": item.query if case_sensitive else item.query.casefold(),
            "wanted": item.offset + item.limit + 1,
            "grouped": {},
            "matches": [],
            "done": False,
        }
        for idx, item in items
    ]
    checked_cache: dict[str, bool] = {}
    timed_out = threading.Event()

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(folder),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_rg_creationflags(),
        )
    except OSError as exc:
        raise _RgFallback(str(exc)) from exc

    stderr_thread, stderr_buf = _start_stderr_drain(proc.stderr)
    timer = threading.Timer(timeout_seconds, lambda: (timed_out.set(), _terminate_proc(proc)))
    timer.daemon = True
    timer.start()
    early_stop = False

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if timed_out.is_set():
                break
            try:
                event = json.loads(raw_line)
            except ValueError:
                continue
            if event.get("type") != "match":
                continue
            data = event.get("data") or {}
            rel = _normalize_rg_rel(checkout, folder, _decode_rg_value(data.get("path")))
            if not rel or not _glob_matches(rel, filt, case_sensitive=case_sensitive):
                continue

            allowed = checked_cache.get(rel)
            if allowed is None:
                try:
                    path = checked_path(projects, checkout, checkout / rel)
                    allowed = path.is_file()
                except (OSError, PermissionError):
                    allowed = False
                checked_cache[rel] = allowed
            if not allowed:
                continue

            submatches = data.get("submatches") or []
            if not submatches:
                continue
            line_text = _decode_rg_value(data.get("lines")).rstrip("\r\n")
            line_no = int(data.get("line_number") or 1)
            haystack = line_text if case_sensitive else line_text.casefold()

            for st in states:
                if st["done"]:
                    continue
                pos = haystack.find(st["needle"])
                if pos < 0:
                    continue
                col = pos + 1
                left = max(0, pos - 70)
                excerpt = line_text[left:left + 220]
                if st["item"].group_by_file:
                    grouped = st["grouped"]
                    existing = grouped.get(rel)
                    if existing is None:
                        if len(grouped) >= st["wanted"]:
                            st["done"] = True
                            continue
                        grouped[rel] = {
                            "path": rel,
                            "match_count": 1,
                            "first_line": line_no,
                            "first_column": col,
                            "excerpt": excerpt,
                        }
                    else:
                        existing["match_count"] += 1
                        if (line_no, col) < (existing["first_line"], existing["first_column"]):
                            existing["first_line"] = line_no
                            existing["first_column"] = col
                            existing["excerpt"] = excerpt
                else:
                    st["matches"].append({"path": rel, "line": line_no, "column": col, "excerpt": excerpt})
                    if len(st["matches"]) >= st["wanted"]:
                        st["done"] = True

            if all(st["done"] for st in states):
                early_stop = True
                _terminate_proc(proc)
                break

        rc = proc.wait()
        stderr_thread.join(timeout=1.0)
        if not timed_out.is_set() and not early_stop and rc not in (0, 1):
            raise _RgFallback(bytes(stderr_buf).decode("utf-8", errors="replace"))
    finally:
        timer.cancel()
        _terminate_proc(proc)
        stderr_thread.join(timeout=0.5)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    return _finalize_batch_rg_results(states, checkout, timed_out.is_set(), is_text=True)


def _read_quantifier(pattern: str, idx: int) -> tuple[bool, int]:
    """Check whether pattern[idx:] begins with a quantifier; return (is_repeating, next_idx)."""
    n = len(pattern)
    if idx >= n:
        return False, idx
    ch = pattern[idx]
    if ch in ("*", "+"):
        end = idx + 1
        if end < n and pattern[end] in ("?", "+"):
            end += 1
        return True, end
    if ch == "?":
        end = idx + 1
        if end < n and pattern[end] in ("?", "+"):
            end += 1
        return False, end
    if ch == "{":
        m = re.match(r"\{(\d*)(?:,(\d*))?\}", pattern[idx:])
        if m and (m.group(1) or m.group(2)):
            low = int(m.group(1)) if m.group(1) else 0
            comma = "," in m.group(0)
            high_str = m.group(2)
            end = idx + m.end()
            if end < n and pattern[end] in ("?", "+"):
                end += 1
            if comma:
                repeating = high_str is None or high_str == "" or int(high_str) > 1
            else:
                repeating = low > 1
            return repeating, end
    return False, idx


def _has_nested_quantifier(pattern: str) -> bool:
    """Reject nested repeating quantifiers and adjacent unbounded dot-wildcards to prevent ReDoS."""
    frames = [False]
    i = 0
    n = len(pattern)
    prev_unbounded_dot = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            repeating, i = _read_quantifier(pattern, i)
            if repeating:
                frames[-1] = True
            prev_unbounded_dot = False
            continue
        if ch == "[":
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            while i < n and pattern[i] != "]":
                if pattern[i] == "\\":
                    i += 2
                else:
                    i += 1
            if i < n:
                i += 1
            repeating, i = _read_quantifier(pattern, i)
            if repeating:
                frames[-1] = True
            prev_unbounded_dot = False
            continue
        if ch == "(":
            if i + 2 < n and pattern[i + 1:i + 3] == "?#":
                close = pattern.find(")", i + 3)
                i = n if close == -1 else close + 1
                continue
            frames.append(False)
            i += 1
            if i < n and pattern[i] == "?":
                i += 1
                if i < n and pattern[i] == "P":
                    if i + 1 < n and pattern[i + 1] == "<":
                        end_name = pattern.find(">", i + 2)
                        i = n if end_name == -1 else end_name + 1
                    elif i + 1 < n and pattern[i + 1] == "=":
                        end_name = pattern.find(")", i + 2)
                        if end_name != -1:
                            i = end_name
                elif i < n and pattern[i] in (":", "=", "!"):
                    i += 1
                elif i + 1 < n and pattern[i:i + 2] in ("<=", "<!"):
                    i += 2
            prev_unbounded_dot = False
            continue
        if ch == ")":
            inner_repeat = frames.pop() if len(frames) > 1 else False
            i += 1
            repeating, i = _read_quantifier(pattern, i)
            if repeating and inner_repeat:
                return True
            if repeating or inner_repeat:
                frames[-1] = True
            prev_unbounded_dot = False
            continue
        i += 1
        repeating, next_i = _read_quantifier(pattern, i)
        if repeating:
            frames[-1] = True
        is_unbounded_dot = ch == "." and repeating
        if is_unbounded_dot and prev_unbounded_dot:
            return True
        prev_unbounded_dot = is_unbounded_dot
        i = next_i
    return False


def _compile_search_pattern(query: str, *, regex: bool, case_sensitive: bool) -> re.Pattern:
    flags = 0 if case_sensitive else re.IGNORECASE
    if not regex:
        return re.compile(re.escape(query), flags)
    if _has_nested_quantifier(query):
        raise ValueError(
            "Invalid regular expression: nested quantifiers or adjacent wildcard loops are not allowed."
        )
    try:
        return re.compile(query, flags)
    except re.error as exc:
        raise ValueError(f"Invalid regular expression: {exc}") from exc


def _line_context(lines: list[str], line_no: int, context_lines: int) -> tuple[list[str], list[str]]:
    if context_lines <= 0:
        return [], []
    idx = line_no - 1
    lo = max(0, idx - context_lines)
    hi = min(len(lines), idx + 1 + context_lines)
    before = [ln.rstrip("\r\n")[:220] for ln in lines[lo:idx]]
    after = [ln.rstrip("\r\n")[:220] for ln in lines[idx + 1:hi]]
    return before, after


def _attach_context_lines(checkout: Path, matches: list[dict], context_lines: int) -> None:
    if context_lines <= 0 or not matches:
        return
    file_lines_cache: dict[str, list[str] | None] = {}
    for hit in matches:
        rel = hit.get("path")
        line_no = hit.get("line")
        if not rel or not isinstance(line_no, int):
            continue
        if rel not in file_lines_cache:
            lines: list[str] | None = None
            try:
                with regular_at(checkout, checkout / rel) as (stream, _):
                    if os.fstat(stream.fileno()).st_size <= 4 * 1024 * 1024:
                        data = stream.read(4 * 1024 * 1024 + 1)
                        if len(data) <= 4 * 1024 * 1024 and b"\x00" not in data:
                            lines = data.decode("utf-8", errors="replace").splitlines()
            except (OSError, PermissionError, ValueError, UnicodeDecodeError):
                lines = None
            file_lines_cache[rel] = lines
        lines = file_lines_cache[rel]
        if lines is not None and 1 <= line_no <= len(lines):
            before, after = _line_context(lines, line_no, context_lines)
        else:
            before, after = [], []
        hit["before"] = before
        hit["after"] = after


def _search_single_file(
    checkout: Path,
    target: Path,
    mode: str,
    needle: str,
    filt: str,
    pattern: re.Pattern,
    case_sensitive: bool,
    include_ignored: bool,
    offset: int,
    limit: int,
    regex: bool,
    group_by_file: bool,
    context_lines: int,
    check_deadline,
) -> dict:
    rel_path = target.relative_to(checkout)
    if any(part.casefold() == ".git" for part in rel_path.parts):
        raise PermissionError("Git metadata is not searchable.")
    rel = rel_path.as_posix()
    skipped = 0
    matches = []

    if _glob_matches(rel, filt, case_sensitive=case_sensitive):
        if mode == "name":
            name = rel if case_sensitive else rel.casefold()
            matched = bool(pattern.search(rel)) if regex else (
                needle in name
                or fnmatch.fnmatchcase(name, needle)
                or fnmatch.fnmatchcase(name.rsplit("/", 1)[-1], needle)
            )
            if matched and offset == 0:
                matches.append({"path": rel})
        else:
            try:
                with regular_at(checkout, target) as (stream, _):
                    if os.fstat(stream.fileno()).st_size > 4 * 1024 * 1024:
                        skipped += 1
                    else:
                        head = stream.read(8192)
                        if b"\x00" in head:
                            skipped += 1
                        else:
                            data = head + stream.read(4 * 1024 * 1024 + 1 - len(head))
                            if len(data) > 4 * 1024 * 1024:
                                skipped += 1
                            else:
                                lines = data.decode("utf-8").splitlines()
                                long_line_skipped = False
                                if group_by_file:
                                    count = 0
                                    first_hit = None
                                    for line_no, line in enumerate(lines, 1):
                                        if line_no & 511 == 0:
                                            check_deadline()
                                        if regex and len(line) > MAX_REGEX_LINE_CHARS:
                                            long_line_skipped = True
                                            continue
                                        if hit := pattern.search(line):
                                            count += 1
                                            if first_hit is None:
                                                left = max(0, hit.start() - 70)
                                                first_hit = (line_no, hit.start() + 1, line[left:left + 220])
                                    if long_line_skipped:
                                        skipped += 1
                                    if count and offset == 0:
                                        matches.append({
                                            "path": rel,
                                            "match_count": count,
                                            "first_line": first_hit[0],
                                            "first_column": first_hit[1],
                                            "excerpt": first_hit[2],
                                        })
                                else:
                                    seen = 0
                                    for line_no, line in enumerate(lines, 1):
                                        if line_no & 511 == 0:
                                            check_deadline()
                                        if regex and len(line) > MAX_REGEX_LINE_CHARS:
                                            long_line_skipped = True
                                            continue
                                        if hit := pattern.search(line):
                                            if seen >= offset:
                                                left = max(0, hit.start() - 70)
                                                item = {
                                                    "path": rel,
                                                    "line": line_no,
                                                    "column": hit.start() + 1,
                                                    "excerpt": line[left:left + 220],
                                                }
                                                if context_lines > 0 and len(matches) < limit:
                                                    before, after = _line_context(lines, line_no, context_lines)
                                                    item["before"] = before
                                                    item["after"] = after
                                                matches.append(item)
                                                if len(matches) > limit:
                                                    break
                                            seen += 1
                                    if long_line_skipped:
                                        skipped += 1
            except (OSError, UnicodeDecodeError):
                skipped += 1

    return {
        "checkout": str(checkout),
        "mode": mode,
        "regex": regex,
        "group_by_file": group_by_file,
        "matches": matches[:limit],
        "next_offset": offset + limit if len(matches) > limit else None,
        "files_skipped_so_far": skipped,
        "includes_untracked": True,
        "includes_ignored": include_ignored,
    }


def search(projects, project, worktree, mode, query, under, glob, case_sensitive, include_ignored, offset, limit,
           regex=False, group_by_file=False, context_lines: int = 0, *, timeout_seconds: float | None = None,
           rg_threads: int | None = None):
    _, _, checkout = projects.select(project, worktree)
    folder = checked_path(projects, checkout, under)
    needle = query if case_sensitive else query.casefold()
    filt = glob if case_sensitive else glob.casefold()
    pattern = _compile_search_pattern(query, regex=regex, case_sensitive=case_sensitive)

    effective_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else (REGEX_SEARCH_TIMEOUT if regex else TEXT_RG_TIMEOUT)
    )
    deadline = time.monotonic() + effective_timeout

    def check_deadline():
        if time.monotonic() > deadline:
            if regex:
                raise ValueError("Regex search timed out; narrow the pattern, under path, or glob.")
            raise ValueError("Search timed out; narrow the under path, glob, or query.")

    if folder.is_file():
        return _search_single_file(
            checkout, folder, mode, needle, filt, pattern,
            case_sensitive, include_ignored, offset, limit, regex, group_by_file,
            context_lines, check_deadline,
        )
    if not folder.is_dir():
        raise ValueError("Search scope must be an existing file or directory.")

    rg_bin = find_rg()
    if rg_bin:
        try:
            if mode == "text":
                res = _search_text_with_rg(
                    rg_bin, projects, checkout, folder, query, filt,
                    case_sensitive, include_ignored, offset, limit, regex, group_by_file,
                    timeout_seconds=timeout_seconds,
                    rg_threads=rg_threads,
                )
                if not group_by_file and context_lines > 0:
                    _attach_context_lines(checkout, res["matches"], context_lines)
                return res
            if mode == "name":
                return _search_name_with_rg(
                    rg_bin, projects, checkout, folder, query, filt, pattern,
                    case_sensitive, include_ignored, offset, limit, regex,
                    timeout_seconds=timeout_seconds,
                    rg_threads=rg_threads,
                )
        except _RgFallback:
            pass

    skipped = 0

    def hits():
        nonlocal skipped
        for raw in files_under(projects, checkout, folder, include_ignored, check_deadline=check_deadline):
            check_deadline()
            rel = raw.relative_to(checkout).as_posix()
            name = rel if case_sensitive else rel.casefold()
            if not (fnmatch.fnmatchcase(name, filt) or fnmatch.fnmatchcase(name.rsplit("/", 1)[-1], filt)):
                continue
            if mode == "name":
                if regex:
                    if not pattern.search(rel):
                        continue
                elif not (needle in name or fnmatch.fnmatchcase(name, needle)
                          or fnmatch.fnmatchcase(name.rsplit("/", 1)[-1], needle)):
                    continue
            try:
                path = checked_path(projects, checkout, raw)
                if not path.is_file():
                    continue
                if mode == "name":
                    yield {"path": rel}
                    continue
                with regular_at(checkout, path) as (stream, _):
                    if os.fstat(stream.fileno()).st_size > 4 * 1024 * 1024:
                        skipped += 1
                        continue
                    head = stream.read(8192)
                    if b"\x00" in head:
                        skipped += 1
                        continue
                    data = head + stream.read(4 * 1024 * 1024 + 1 - len(head))
                if len(data) > 4 * 1024 * 1024:
                    skipped += 1
                    continue
                lines = data.decode("utf-8").splitlines()
                long_line_skipped = False
                if group_by_file:
                    count = 0
                    first_hit = None
                    for line_no, line in enumerate(lines, 1):
                        if line_no & 511 == 0:
                            check_deadline()
                        if regex and len(line) > MAX_REGEX_LINE_CHARS:
                            long_line_skipped = True
                            continue
                        if hit := pattern.search(line):
                            count += 1
                            if first_hit is None:
                                left = max(0, hit.start() - 70)
                                first_hit = (line_no, hit.start() + 1, line[left:left + 220])
                    if long_line_skipped:
                        skipped += 1
                    if count:
                        yield {
                            "path": rel,
                            "match_count": count,
                            "first_line": first_hit[0],
                            "first_column": first_hit[1],
                            "excerpt": first_hit[2],
                        }
                else:
                    for line_no, line in enumerate(lines, 1):
                        if line_no & 511 == 0:
                            check_deadline()
                        if regex and len(line) > MAX_REGEX_LINE_CHARS:
                            long_line_skipped = True
                            continue
                        if hit := pattern.search(line):
                            left = max(0, hit.start() - 70)
                            yield {"path": rel, "line": line_no, "column": hit.start() + 1,
                                   "excerpt": line[left:left + 220]}
                    if long_line_skipped:
                        skipped += 1
            except (OSError, UnicodeDecodeError):
                skipped += 1
    matches = []
    for i, hit in enumerate(hits()):
        if i >= offset:
            matches.append(hit)
            if len(matches) > limit:
                break
    page = matches[:limit]
    if mode == "text" and not group_by_file and context_lines > 0:
        _attach_context_lines(checkout, page, context_lines)
    return {"checkout": str(checkout), "mode": mode, "regex": regex, "group_by_file": group_by_file,
            "matches": page,
            "next_offset": offset + limit if len(matches) > limit else None, "files_skipped_so_far": skipped,
            "includes_untracked": True, "includes_ignored": include_ignored}


_ORIG_SEARCH = search


class SearchQuery(BaseModel, extra="forbid"):
    query: Annotated[str, Field(min_length=1, max_length=512)]
    mode: Literal["name", "text", "git"] = "text"
    args: Annotated[list[Annotated[str, Field(max_length=512)]], Field(max_length=32)] = Field(default_factory=list)
    under: str = "."
    glob: str = "*"
    case_sensitive: bool = False
    include_ignored: bool = False
    regex: bool = False
    group_by_file: bool = True
    context_lines: Annotated[int, Field(ge=0, le=20)] = 0
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=60)] = 20

    @model_validator(mode="before")
    @classmethod
    def _accept_pattern_alias(cls, data):
        if isinstance(data, dict) and "query" not in data and "pattern" in data:
            data = dict(data)
            data["query"] = data.pop("pattern")
        return data


def add_search(mcp, projects):
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def search_files(query: Annotated[str, Field(min_length=1, max_length=512)],
                           mode: Literal["name", "text"] = "name", under: str = ".", glob: str = "*",
                           case_sensitive: bool = False, include_ignored: bool = False,
                           offset: Annotated[int, Field(ge=0)] = 0, limit: Annotated[int, Field(ge=1, le=120)] = 40,
                           project: str | None = None, worktree: str | None = None,
                           regex: bool = False, group_by_file: bool = False,
                           context_lines: Annotated[int, Field(ge=0, le=20)] = 0) -> dict:
        """Search files or code text in a local project checkout including untracked files (在本机项目/本地代码里按文件名或关键词搜索，优先于云端工作区). `under` accepts a directory or a single file path. Name mode matches substring, glob, or regex (when regex=true); text mode finds literal or regex UTF-8 lines up to 4 MiB/file. Set group_by_file=true in text mode to aggregate one summary per matching file, or set context_lines (0–20) with group_by_file=false to include surrounding lines. Filter by under/glob; in multi-repo workspaces (when subrepos is non-empty), pass under='<subrepo>' or a narrow glob (e.g. '*.java') whenever possible for much faster scans. Without Git or outside a repository, walks the project using local .gitignore rules. Set include_ignored=true to also scan ignored outputs. Never follows symlinks."""
        return await asyncio.to_thread(
            search, projects, project, worktree, mode, query, under, glob,
            case_sensitive, include_ignored, offset, limit, regex, group_by_file, context_lines,
        )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def batch_search(
        queries: Annotated[list[SearchQuery], Field(min_length=1, max_length=12)],
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Run 1–12 file, code, or read-only Git queries concurrently in one call (在一次调用中并行执行多个本机文件/代码搜索或只读 Git 查询，优先用于同时查多个关键词、符号、文件名或 Git status/diff/log，显著减少工具往返). Each query supports mode='text'|'name'|'git', under (directory or single file), glob, regex, case_sensitive, group_by_file, context_lines (0–20), args (for mode='git'), and limit. In multi-repo workspaces, prefer under='<subrepo>' or a specific glob over whole-workspace scans. Returns per-query results for text/name searches without failing the whole batch on one invalid pattern; an invalid or disallowed mode='git' query fails the batch before running to enforce Git read-only permissions."""
        _, _, checkout = projects.select(project, worktree)
        batch_deadline = time.monotonic() + BATCH_TOTAL_TIMEOUT
        sem = asyncio.Semaphore(BATCH_CONCURRENCY)
        results: list[dict | None] = [None] * len(queries)

        async def run_one(idx: int, item: SearchQuery) -> None:
            async with sem:
                remaining = batch_deadline - time.monotonic()
                if remaining <= 0.5:
                    results[idx] = {
                        "ok": False,
                        "query": item.query,
                        "mode": item.mode,
                        "under": item.under,
                        "error": "Batch search timed out; narrow the under path, glob, or query.",
                    }
                    return
                try:
                    if item.mode == "git":
                        git_action, git_args = parse_git_read_query(item.query, item.args)
                        repo_dir = checked_path(projects, checkout, item.under)
                        res = await asyncio.to_thread(
                            execute_git_read_sync,
                            repo_dir,
                            git_action,
                            git_args,
                            projects.protected,
                            timeout_seconds=min(BATCH_QUERY_TIMEOUT, remaining),
                            max_output_chars=8000,
                            ceiling_dir=checkout.parent if checkout.parent != checkout else None,
                        )
                        results[idx] = {
                            "ok": True,
                            "query": item.query,
                            "mode": "git",
                            "under": item.under,
                            "action": git_action,
                            "command": res["command"],
                            "exit_code": res["exit_code"],
                            "timed_out": res["timed_out"],
                            "stdout": res["stdout"],
                            "stderr": res["stderr"],
                        }
                        return
                    res = await asyncio.to_thread(
                        search,
                        projects,
                        project,
                        worktree,
                        item.mode,
                        item.query,
                        item.under,
                        item.glob,
                        item.case_sensitive,
                        item.include_ignored,
                        item.offset,
                        item.limit,
                        item.regex,
                        item.group_by_file,
                        item.context_lines,
                        timeout_seconds=min(BATCH_QUERY_TIMEOUT, remaining),
                        rg_threads=BATCH_RG_THREADS,
                    )
                    results[idx] = {
                        "ok": True,
                        "query": item.query,
                        "mode": item.mode,
                        "under": item.under,
                        "matches": res["matches"],
                        "next_offset": res["next_offset"],
                    }
                except Exception as exc:
                    results[idx] = {
                        "ok": False,
                        "query": item.query,
                        "mode": item.mode,
                        "under": item.under,
                        "error": str(exc),
                    }

        pending_singles: list[tuple[int, SearchQuery]] = []
        grouped_text: dict[tuple[Path, str, bool, bool], list[tuple[int, SearchQuery]]] = {}
        grouped_name: dict[tuple[Path, str, bool, bool], list[tuple[int, SearchQuery]]] = {}
        rg_bin = find_rg() if search is _ORIG_SEARCH else None

        if rg_bin and len(queries) > 1:
            for idx, item in enumerate(queries):
                if (
                    item.mode in ("text", "name")
                    and not item.regex
                    and "\n" not in item.query
                    and "\r" not in item.query
                ):
                    try:
                        folder = checked_path(projects, checkout, item.under)
                    except Exception:
                        pending_singles.append((idx, item))
                        continue
                    if folder.is_dir():
                        key = (folder, item.glob, item.case_sensitive, item.include_ignored)
                        target_map = grouped_text if item.mode == "text" else grouped_name
                        target_map.setdefault(key, []).append((idx, item))
                        continue
                pending_singles.append((idx, item))
        else:
            pending_singles = list(enumerate(queries))

        merged_text_groups: list[tuple[tuple[Path, str, bool, bool], list[tuple[int, SearchQuery]]]] = []
        merged_name_groups: list[tuple[tuple[Path, str, bool, bool], list[tuple[int, SearchQuery]]]] = []
        for target_groups, merged_list in (
            (grouped_text, merged_text_groups),
            (grouped_name, merged_name_groups),
        ):
            for key, group_items in target_groups.items():
                if len(group_items) >= 2:
                    merged_list.append((key, group_items))
                else:
                    pending_singles.extend(group_items)

        total_tasks = len(merged_text_groups) + len(merged_name_groups) + len(pending_singles)
        merged_rg_threads = BATCH_SINGLE_RG_THREADS if total_tasks == 1 else BATCH_RG_THREADS

        async def run_merged(runner, key: tuple[Path, str, bool, bool], group_items: list[tuple[int, SearchQuery]]) -> None:
            folder, glob_str, case_sensitive, include_ignored = key
            async with sem:
                remaining = batch_deadline - time.monotonic()
                if remaining <= 0.5:
                    for idx, item in group_items:
                        results[idx] = {
                            "ok": False,
                            "query": item.query,
                            "mode": item.mode,
                            "under": item.under,
                            "error": "Batch search timed out; narrow the under path, glob, or query.",
                        }
                    return
                try:
                    merged_out = await asyncio.to_thread(
                        runner,
                        rg_bin,
                        projects,
                        checkout,
                        folder,
                        group_items,
                        glob_str,
                        case_sensitive,
                        include_ignored,
                        timeout_seconds=min(BATCH_QUERY_TIMEOUT, remaining),
                        rg_threads=merged_rg_threads,
                    )
                    for idx, res in merged_out.items():
                        results[idx] = res
                    return
                except _RgFallback:
                    pass
                except Exception as exc:
                    for idx, item in group_items:
                        results[idx] = {
                            "ok": False,
                            "query": item.query,
                            "mode": item.mode,
                            "under": item.under,
                            "error": str(exc),
                        }
                    return
            await asyncio.gather(*(run_one(idx, item) for idx, item in group_items))

        await asyncio.gather(
            *(run_merged(_batch_search_text_with_rg, key, group_items) for key, group_items in merged_text_groups),
            *(run_merged(_batch_search_name_with_rg, key, group_items) for key, group_items in merged_name_groups),
            *(run_one(idx, item) for idx, item in pending_singles),
        )
        return {"checkout": str(checkout), "results": results}
