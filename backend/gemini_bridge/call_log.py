"""Structured, readable console & rotating-file logging for MCP tool calls and key HTTP events."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import unicodedata

CALL_LOGGER_NAME = "gemini_bridge.call_log"

TOOL_ACTION_LABELS = {
    "file_access_scope": "查看项目工作区概览",
    "list_directory": "浏览目录",
    "read_file": "读取文件",
    "read_image": "查看项目图片",
    "read_lines": "按行读取代码",
    "read_project_files": "批量读取项目文件",
    "file_outline": "查看代码大纲",
    "search_files": "搜索文件与代码",
    "batch_search": "批量搜索文件与代码",
    "write_file": "写入文件",
    "write_project_files": "批量写入项目文件",
    "apply_patch": "局部修改文件（补丁）",
    "patch_project_files": "批量修改项目文件（补丁）",
    "create_directory": "新建目录",
    "move_file": "移动 / 重命名文件",
    "delete_file": "删除文件（移入回收站）",
    "create_upload_url": "创建上传链接",
    "create_download_url": "创建下载链接",
    "create_download_urls": "批量创建下载链接",
    "git_read": "查询 Git 状态 / 历史",
    "git_exec": "执行 Git 变更 / 推送",
    "run_task": "运行项目预设任务",
    "task_status": "查看任务日志与状态",
    "cancel_task": "取消运行中的任务",
    "run_command": "运行命令行",
    "run_commands": "批量并行运行命令",
    "command_status": "查看命令日志与状态",
    "commands_status": "批量查看命令日志与状态",
    "stop_command": "停止运行中的命令",
    "shutdown_pc": "关机（影响整台电脑）",
    "suspend_pc": "待机 / 睡眠（影响整台电脑）",
    "power_status": "查询电源倒计时状态",
    "cancel_power_request": "取消电源操作请求",
    "list_windows": "列出 Windows 窗口",
    "window_screenshot": "截取 Windows 窗口",
    "approval_status": "查询审批进度",
    "cancel_approval": "取消待审批请求",
    "web_screenshot": "本机网页截图检查",
    "web_open": "打开本机网页预览会话",
    "web_interact": "本机网页交互与截图",
    "web_close": "关闭本机网页预览会话",
    "run_godot": "启动 Godot 游戏窗口",
    "get_godot_logs": "查看 Godot 运行日志",
    "stop_godot": "关闭 Godot 游戏窗口",
    "capture_screenshot": "截取游戏画面",
    "godot_input": "发送游戏按键操作",
    "run_godot_sequence": "执行游戏按键并截图",
    "godot_runtime": "读取 Godot 运行时诊断",
    "capture_clip": "录制游戏短动图与连拍",
}


def tool_display_name(name: str) -> str:
    return TOOL_ACTION_LABELS.get(name, name)


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_display(text: str, width: int = 22) -> str:
    pad = max(0, width - _display_width(text))
    return f"{text}{' ' * pad}"

_NOISY_LOGGERS = (
    "mcp.server.lowlevel.server",
    "mcp.server.streamable_http",
    "mcp.server.streamable_http_manager",
)

_SENSITIVE_KEYS = frozenset({
    "sessionid",
    "sessiontoken",
    "authorization",
    "token",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "secret",
    "clientsecret",
    "password",
    "passwd",
    "apikey",
    "codeverifier",
    "tunnel_token",
    "tunneltoken",
})

_OMIT_DISPLAY_KEYS = frozenset({"session_id", "session_token", "_session_id"})
_NOISE_RESULT_KEYS = frozenset({"sha256", "before_sha256", "after_sha256", "checkout", "path_rule", "_session_id"})
_TICKET_PATH_RE = re.compile(r"^/(owner|upload|download)/[^/?#]+")

_ANSI_RESET = "\x1b[0m"
_ANSI_DIM = "\x1b[90m"
_ANSI_CYAN = "\x1b[36m"
_ANSI_GREEN = "\x1b[32m"
_ANSI_YELLOW = "\x1b[33m"
_ANSI_RED = "\x1b[31m"
_ANSI_MAGENTA = "\x1b[35m"
_ANSI_BOLD = "\x1b[1m"


def _enable_windows_ansi(stream) -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        fileno = stream.fileno()
        if fileno == 1:
            handle = ctypes.windll.kernel32.GetStdHandle(-11)
        elif fileno == 2:
            handle = ctypes.windll.kernel32.GetStdHandle(-12)
        else:
            return False
        mode = ctypes.c_uint32()
        if not ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & 0x0004:
            return True
        return bool(ctypes.windll.kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def _supports_color(stream) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty) or not isatty():
        return False
    return _enable_windows_ansi(stream)


def _format_elapsed(elapsed_ms: int) -> str:
    if elapsed_ms < 1000:
        return f"{elapsed_ms}ms"
    return f"{elapsed_ms / 1000:.1f}s"


def _shorten_path(raw_path: str, max_len: int = 68) -> str:
    text = str(raw_path or "").strip()
    if len(text) <= max_len or not text:
        return text
    norm = text.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if len(parts) <= 2:
        return "…" + text[-(max_len - 1):]
    head = ("/" + parts[0]) if norm.startswith("/") else parts[0]
    tail = "/".join(parts[-2:])
    for candidate in (f"{head}/…/{tail}", f"…/{tail}", f"{head}/…/{parts[-1]}", f"…/{parts[-1]}"):
        if len(candidate) <= max_len:
            return candidate
    return "…" + parts[-1][-(max_len - 1):]


def _path_basename(raw_path: str) -> str:
    norm = str(raw_path or "").replace("\\", "/").rstrip("/")
    return norm.rsplit("/", 1)[-1] if "/" in norm else norm


def _norm_log_path(raw_path: str) -> str:
    return str(raw_path or "").replace("\\", "/").strip("/")


def _distinct_short_names(paths: list[str]) -> list[str]:
    """Use basename when unique among distinct paths, falling back to parent/basename on collisions."""
    basenames = [_path_basename(p) for p in paths]
    unique_paths_by_base: dict[str, set[str]] = {}
    for raw, base in zip(paths, basenames):
        if base:
            unique_paths_by_base.setdefault(base, set()).add(_norm_log_path(raw) or base)
    out: list[str] = []
    for raw, base in zip(paths, basenames):
        if len(unique_paths_by_base.get(base, ())) > 1:
            parts = [seg for seg in _norm_log_path(raw).split("/") if seg]
            out.append(f"{parts[-2]}/{parts[-1]}" if len(parts) >= 2 else base)
        else:
            out.append(base)
    return out


def _annotate_read_labels(raw_paths: list[str], start_lines: list) -> list[str]:
    short_names = _distinct_short_names(raw_paths)
    norm_counts: dict[str, int] = {}
    for raw in raw_paths:
        norm = _norm_log_path(raw)
        if norm:
            norm_counts[norm] = norm_counts.get(norm, 0) + 1
    out: list[str] = []
    for raw, name, start in zip(raw_paths, short_names, start_lines):
        if not name:
            continue
        repeated = norm_counts.get(_norm_log_path(raw), 0) > 1
        line_num = start if isinstance(start, int) and not isinstance(start, bool) else None
        if line_num is not None and (repeated or line_num > 1):
            out.append(f"{name}:L{line_num}")
        else:
            out.append(name)
    return out


def _display_path(raw_path: str, *, short_path: bool) -> str:
    return _shorten_path(raw_path) if short_path else str(raw_path or "")


def _is_sensitive_key(key: str) -> bool:
    normalized = key.replace("-", "").replace("_", "").lower()
    return normalized in _SENSITIVE_KEYS or key.lower() in _SENSITIVE_KEYS


def _truncate_str(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return f"{value[:limit]}… <truncated {len(value)} chars>"


def _compact_text(value: str) -> str:
    return " ".join(value.split())


def _sanitize_value(value, *, max_str: int, max_items: int, depth: int = 0):
    if depth >= 6:
        return "<nested>"
    if isinstance(value, dict):
        out = {}
        items = list(value.items())
        for key, item in items[:max_items]:
            key_str = str(key)
            if _is_sensitive_key(key_str):
                out[key_str] = "<redacted>"
            else:
                out[key_str] = _sanitize_value(item, max_str=max_str, max_items=max_items, depth=depth + 1)
        if len(items) > max_items:
            out["__truncated_keys__"] = len(items) - max_items
        return out
    if isinstance(value, (list, tuple)):
        out = [
            _sanitize_value(item, max_str=max_str, max_items=max_items, depth=depth + 1)
            for item in value[:max_items]
        ]
        if len(value) > max_items:
            out.append(f"... <{len(value) - max_items} more items>")
        return out
    if isinstance(value, str):
        return _truncate_str(value, max_str)
    if isinstance(value, (bytes, bytearray)):
        return f"<bytes {len(value)}>"
    return value


def sanitize_args(
    arguments,
    *,
    max_str: int = 500,
    max_items: int = 20,
    max_total: int = 1200,
) -> str:
    """Redact sensitive fields and truncate oversized values in tool call arguments."""
    cleaned = _sanitize_value(arguments or {}, max_str=max_str, max_items=max_items)
    try:
        serialized = json.dumps(cleaned, ensure_ascii=False, separators=(",", ": "), default=str)
    except Exception:
        serialized = str(cleaned)
    return _truncate_str(serialized, max_total)


def _format_kv_args(args: dict, *, short_path: bool, max_total: int = 180) -> str:
    parts = []
    for key, val in args.items():
        if key in _OMIT_DISPLAY_KEYS or val is None:
            continue
        if _is_sensitive_key(str(key)):
            parts.append(f"{key}=<redacted>")
        elif isinstance(val, str):
            shown = _display_path(val, short_path=short_path) if ("/" in val or "\\" in val) else val
            parts.append(f"{key}={_truncate_str(_compact_text(shown), 80)}")
        elif isinstance(val, (list, dict)):
            parts.append(f"{key}={_truncate_str(json.dumps(_sanitize_value(val, max_str=60, max_items=6), ensure_ascii=False), 80)}")
        else:
            parts.append(f"{key}={val}")
    return _truncate_str(" ".join(parts), max_total)


def summarize_args(name: str, arguments, *, short_path: bool = False) -> str:
    """Produce a concise, human-readable single-line summary of MCP tool arguments."""
    raw = arguments if isinstance(arguments, dict) else {}
    args = {k: v for k, v in raw.items() if k not in _OMIT_DISPLAY_KEYS}

    if name == "read_lines":
        path = _display_path(args.get("path", ""), short_path=short_path)
        start = args.get("start_line", 1)
        end = args.get("end_line")
        if isinstance(end, int) and not isinstance(end, bool):
            return f"{path} (L{start}-L{end})"
        count = args.get("max_lines", 200)
        return f"{path} (L{start}, {count}行)"

    if name == "read_file":
        path = _display_path(args.get("path", ""), short_path=short_path)
        offset = args.get("offset", 0)
        return f"{path} (offset={offset})" if offset else path

    if name == "read_project_files":
        items = args.get("files") if isinstance(args.get("files"), list) else []
        valid_items = [item for item in items if isinstance(item, dict) and item.get("path")]
        raw_paths = [str(item.get("path", "")) for item in valid_items]
        start_lines = [item.get("start_line", 1) for item in valid_items]
        names = _annotate_read_labels(raw_paths, start_lines)
        preview = ", ".join(names[:3]) + ("..." if len(names) > 3 else "")
        return f"{len(items)} 个文件 ({preview})" if preview else f"{len(items)} 个文件"

    if name in ("patch_project_files", "write_project_files"):
        items = args.get("files") if isinstance(args.get("files"), list) else []
        raw_paths = [str(item.get("path", "")) for item in items if isinstance(item, dict) and item.get("path")]
        names = [n for n in _distinct_short_names(raw_paths) if n]
        preview = ", ".join(names[:3]) + ("..." if len(names) > 3 else "")
        dry = " [dry_run]" if args.get("dry_run") else ""
        verify = f" [verify: {_truncate_str(_compact_text(str(args['verify'])), 40)}]" if args.get("verify") else ""
        return f"{len(items)} 个文件 ({preview}){dry}{verify}" if preview else f"{len(items)} 个文件{dry}{verify}"

    if name == "file_outline":
        paths = args.get("paths") if isinstance(args.get("paths"), list) else []
        raw_paths = [p for p in paths if isinstance(p, str) and p]
        names = [n for n in _distinct_short_names(raw_paths) if n]
        preview = ", ".join(names[:3]) + ("..." if len(names) > 3 else "")
        return f"{len(paths)} 个文件 ({preview})" if preview else f"{len(paths)} 个文件"

    if name == "batch_search":
        queries = args.get("queries") if isinstance(args.get("queries"), list) else []
        terms = [f'"{_truncate_str(_compact_text(str(q.get("query", ""))), 24)}"' for q in queries[:3] if isinstance(q, dict)]
        preview = ", ".join(terms) + ("..." if len(queries) > 3 else "")
        return f"{len(queries)} 个查询 ({preview})" if preview else f"{len(queries)} 个查询"

    if name == "search_files":
        query = _truncate_str(_compact_text(str(args.get("query", ""))), 60)
        under = _display_path(args.get("under", "."), short_path=short_path)
        extras = []
        if args.get("mode") and args.get("mode") != "name":
            extras.append(str(args["mode"]))
        if args.get("glob") and args.get("glob") != "*":
            extras.append(f"glob={args['glob']}")
        suffix = f" [{', '.join(extras)}]" if extras else ""
        return f'"{query}" in {under}{suffix}'

    if name == "list_directory":
        path = _display_path(args.get("path", "."), short_path=short_path)
        offset = args.get("offset", 0)
        return f"{path} (offset={offset})" if offset else path

    if name == "write_file":
        path = _display_path(args.get("path", ""), short_path=short_path)
        content = args.get("content")
        size = len(content) if isinstance(content, str) else 0
        return f"{path} ({size} 字符)"

    if name == "apply_patch":
        path = _display_path(args.get("path", ""), short_path=short_path)
        edits = args.get("edits")
        edit_count = len(edits) if isinstance(edits, list) else 0
        dry = " [dry_run]" if args.get("dry_run") else ""
        return f"{path} ({edit_count} 处修改){dry}"

    if name == "run_command":
        cmd = _truncate_str(_compact_text(str(args.get("command", ""))), 120)
        cwd = str(args.get("cwd") or ".").strip()
        bg = " [bg]" if args.get("background") else ""
        return f"$ {cmd} @ {_display_path(cwd, short_path=short_path)}{bg}" if cwd and cwd != "." else f"$ {cmd}{bg}"

    if name == "run_commands":
        cmds = args.get("commands") if isinstance(args.get("commands"), list) else []
        labels = [
            _truncate_str(_compact_text(str(c.get("name") or c.get("command") or "")), 24)
            for c in cmds[:3]
            if isinstance(c, dict)
        ]
        preview = ", ".join(x for x in labels if x) + ("..." if len(cmds) > 3 else "")
        bg = " [bg]" if args.get("background") else ""
        return f"{len(cmds)} 条命令 ({preview}){bg}" if preview else f"{len(cmds)} 条命令{bg}"

    if name == "commands_status":
        job_ids = args.get("job_ids") if isinstance(args.get("job_ids"), list) else []
        parts = [f"jobs={','.join(str(x) for x in job_ids[:4])}{'...' if len(job_ids) > 4 else ''}"]
        wait_s = args.get("wait_seconds")
        if isinstance(wait_s, (int, float)) and wait_s > 0:
            parts.append(f"wait={wait_s:g}s({args.get('wait_mode', 'all')})")
        return " ".join(parts)

    if name in ("git_read", "git_exec"):
        sub = args.get("action") or args.get("subcommand") or ""
        extra = " ".join(str(x) for x in (args.get("args") or [])[:8])
        repo = _display_path(args.get("repo_path", "."), short_path=short_path)
        cmd_part = _compact_text(f"git {sub} {extra}".strip())
        return f"{_truncate_str(cmd_part, 90)} ({repo})"

    if name == "file_access_scope":
        proj = args.get("project")
        return f"project={proj}" if proj else "默认工作区"

    if name in ("approval_status", "cancel_approval"):
        return f"id={args.get('id', '')}"

    if name == "command_status":
        parts = [f"job={args.get('job_id', '')}"]
        wait_s = args.get("wait_seconds")
        if isinstance(wait_s, (int, float)) and wait_s > 0:
            parts.append(f"wait={wait_s:g}s")
        if args.get("mode") and args.get("mode") != "tail":
            parts.append(f"mode={args['mode']}")
        if args.get("filter_pattern"):
            parts.append(f'filter="{_truncate_str(_compact_text(str(args["filter_pattern"])), 40)}"')
        return " ".join(parts)

    if name == "stop_command":
        return f"job={args.get('job_id', '')}"

    return _format_kv_args(args, short_path=short_path)


def _extract_error_summary(raw: str) -> str:
    text = str(raw or "").strip()
    if "Traceback (most recent call last):" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) >= 2:
            return _compact_text(lines[-1])
    return _compact_text(text)


def _format_batch_error_suffix(err_items: list[dict]) -> str:
    if not err_items:
        return ""
    first_pair = next(
        (
            (r, str(r.get("error") or "").strip())
            for r in err_items
            if str(r.get("error") or "").strip()
        ),
        None,
    )
    if first_pair is None:
        return ""
    first_item, first_err = first_pair
    raw_path = str(first_item.get("requested_path") or first_item.get("path") or "").strip()
    label = _path_basename(raw_path) if raw_path else ""
    if not label and first_item.get("query") is not None:
        q_text = _compact_text(str(first_item.get("query") or ""))
        if q_text:
            label = f'"{_truncate_str(q_text, 24)}"'
    err_text = _truncate_str(_compact_text(first_err), 80)
    detail = f"{label}: {err_text}" if label else err_text
    return f" (失败 {len(err_items)}: {detail})"


def _extract_content_summary(content, *, max_str: int) -> tuple[str, dict | None]:
    if not content:
        return "", None
    parsed_json = None
    if len(content) == 1:
        first_text = getattr(content[0], "text", None) if not isinstance(content[0], dict) else content[0].get("text")
        if isinstance(first_text, str) and first_text.lstrip().startswith("{"):
            try:
                loaded = json.loads(first_text)
                if isinstance(loaded, dict):
                    parsed_json = loaded
            except ValueError:
                parsed_json = None
    parts = []
    for block in content:
        block_type = getattr(block, "type", None) or (block.get("type") if isinstance(block, dict) else None)
        text = getattr(block, "text", None) if not isinstance(block, dict) else block.get("text")
        if isinstance(text, str):
            parts.append(_compact_text(text))
        elif block_type == "image" or hasattr(block, "mimeType"):
            mime = getattr(block, "mimeType", None) or (block.get("mimeType") if isinstance(block, dict) else None)
            parts.append(f"<图片 {mime or 'binary'}>")
        else:
            parts.append(f"<{block_type or 'block'}>")
    return _truncate_str(" ".join(p for p in parts if p), max_str), parsed_json


def _summarize_tool_dict(tool_name: str | None, data: dict, *, short_path: bool, max_str: int) -> str | None:
    if tool_name == "read_lines" and "start_line" in data and "total_lines" in data:
        start = int(data["start_line"])
        total = int(data["total_lines"])
        next_line = data.get("next_line")
        end = (int(next_line) - 1) if next_line is not None else total
        count = max(0, end - start + 1)
        return f"读取 {count} 行 (L{start}-{end} / 共 {total} 行)"

    if tool_name == "read_file" and "content" in data:
        chars = len(data["content"]) if isinstance(data.get("content"), str) else 0
        more = ", 未完" if data.get("next_offset") is not None else ""
        return f"读取 {chars} 字符{more}"

    if tool_name == "file_outline" and "results" in data:
        results = data.get("results") if isinstance(data.get("results"), list) else []
        ok_items = [r for r in results if isinstance(r, dict) and r.get("ok")]
        err_items = [r for r in results if isinstance(r, dict) and not r.get("ok")]
        sym_total = sum(len(r.get("symbols") or []) for r in ok_items)
        return f"成功 {len(ok_items)}/{len(results)} 个文件，共 {sym_total} 个符号{_format_batch_error_suffix(err_items)}"

    if tool_name == "batch_search" and "results" in data:
        results = data.get("results") if isinstance(data.get("results"), list) else []
        ok_items = [r for r in results if isinstance(r, dict) and r.get("ok")]
        err_items = [r for r in results if isinstance(r, dict) and not r.get("ok")]
        git_count = sum(1 for r in ok_items if r.get("mode") == "git")
        hit_total = sum(len(r.get("matches") or []) for r in ok_items if r.get("mode") != "git")
        partial_count = sum(1 for r in ok_items if r.get("partial"))
        git_suffix = f", git {git_count} 项" if git_count else ""
        partial_suffix = f" (部分超时 {partial_count})" if partial_count else ""
        return f"成功 {len(ok_items)}/{len(results)} 个查询，共命中 {hit_total} 处{git_suffix}{partial_suffix}{_format_batch_error_suffix(err_items)}"

    if tool_name == "search_files" and "matches" in data:
        matches = data.get("matches") if isinstance(data.get("matches"), list) else []
        files = {m.get("path") for m in matches if isinstance(m, dict) and m.get("path")}
        more = " +更多" if data.get("next_offset") is not None else ""
        if files:
            return f"命中 {len(matches)} 处 ({len(files)} 个文件){more}"
        return f"命中 {len(matches)} 处{more}"

    if tool_name == "list_directory" and "entries" in data:
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        names = [e.get("name", "") for e in entries[:3] if isinstance(e, dict) and e.get("name")]
        preview = f" ({', '.join(names)}{'...' if len(entries) > 3 else ''})" if names else ""
        more = " +更多" if data.get("next_offset") is not None else ""
        return f"共 {len(entries)} 项{preview}{more}"

    if tool_name == "read_project_files" and "results" in data:
        results = data.get("results") if isinstance(data.get("results"), list) else []
        ok_items = [r for r in results if isinstance(r, dict) and r.get("ok")]
        err_items = [r for r in results if isinstance(r, dict) and not r.get("ok")]
        raw_paths = [str(r.get("requested_path") or r.get("path") or "") for r in ok_items]
        start_lines = [r.get("start_line", 1) for r in ok_items]
        all_names = _annotate_read_labels(raw_paths, start_lines)
        names = [n for n in all_names[:2] if n]
        preview = f" ({', '.join(names)}{'...' if len(ok_items) > 2 else ''})" if names else ""
        return f"成功 {len(ok_items)}/{len(results)} 个文件{preview}{_format_batch_error_suffix(err_items)}"

    if tool_name in ("run_commands", "commands_status") and isinstance(data.get("summary"), dict):
        s = data["summary"]
        parts = [f"成功 {s.get('succeeded', 0)}/{s.get('total', 0)}"]
        if s.get("failed"):
            parts.append(f"失败 {s['failed']}")
        if s.get("running"):
            parts.append(f"运行中 {s['running']}")
        if s.get("not_run"):
            parts.append(f"未启动 {s['not_run']}")
        return " · ".join(parts)

    if tool_name == "write_project_files" and "results" in data:
        results = data.get("results") if isinstance(data.get("results"), list) else []
        ok_count = sum(1 for r in results if isinstance(r, dict) and r.get("ok"))
        err_items = [r for r in results if isinstance(r, dict) and not r.get("ok")]
        v = data.get("verify") if isinstance(data.get("verify"), dict) else None
        vsuffix = f" · verify={v.get('state') or ('skipped' if v.get('skipped') else '-')}" if v else ""
        return f"写入 {ok_count}/{len(results)} 个文件{vsuffix}{_format_batch_error_suffix(err_items)}"

    if tool_name == "patch_project_files" and "files" in data:
        files = data.get("files") if isinstance(data.get("files"), list) else []
        changed = sum(1 for f in files if isinstance(f, dict) and f.get("changed"))
        verb = "已应用" if data.get("written") else "预览"
        v = data.get("verify") if isinstance(data.get("verify"), dict) else None
        vsuffix = f" · verify={v.get('state') or ('skipped' if v.get('skipped') else '-')}" if v else ""
        return f"{verb} {changed}/{len(files)} 个文件{vsuffix}"

    if tool_name == "apply_patch" and "path" in data:
        return f"补丁已应用 ({_display_path(data['path'], short_path=short_path)})"

    if tool_name == "file_access_scope" and "project" in data:
        branch = data.get("branch") or "-"
        changes = data.get("change_count", 0)
        return f"项目={data.get('project')} 分支={branch} 改动={changes}"

    if "exit_code" in data or "job_id" in data:
        parts = []
        if data.get("job_id"):
            parts.append(f"job={data['job_id']}")
        if data.get("exit_code") is not None:
            parts.append(f"exit={data['exit_code']}")
        if data.get("exit_code") not in (None, 0) and data.get("state") not in ("cancelled", "interrupted"):
            err_src = (
                data.get("error_highlights")
                or data.get("stderr_tail")
                or data.get("stderr")
                or data.get("stdout_tail")
            )
            if isinstance(err_src, str) and err_src.strip():
                parts.append(_truncate_str(_extract_error_summary(err_src), 120))
        return " ".join(parts)

    filtered = {k: v for k, v in data.items() if k not in _NOISE_RESULT_KEYS}
    if not filtered:
        return None
    return _truncate_str(_format_kv_args(filtered, short_path=short_path, max_total=max_str), max_str)


def summarize_result(
    result,
    *,
    max_str: int = 180,
    tool_name: str | None = None,
    short_path: bool = False,
) -> tuple[str, str]:
    """Return (status, concise_summary) for a tool dict or CallToolResult."""
    if result is None:
        return "succeeded", ""

    is_error = bool(getattr(result, "isError", False))
    raw_structured = result if isinstance(result, dict) else getattr(result, "structuredContent", None)
    text_summary = ""
    parsed_json = None
    if not isinstance(result, dict):
        text_summary, parsed_json = _extract_content_summary(getattr(result, "content", None), max_str=max_str)

    data = raw_structured if isinstance(raw_structured, dict) else (parsed_json if isinstance(parsed_json, dict) else {})

    if data.get("status") == "pending" and data.get("id"):
        return "pending", f"approval={data['id']}"
    if data.get("interrupted_by_owner"):
        return "interrupted", "已被用户打断"

    state = data.get("state")
    if is_error:
        status = "failed"
    elif isinstance(data.get("summary"), dict) and "running" in data["summary"] and "failed" in data["summary"]:
        summary = data["summary"]
        if summary.get("running", 0) > 0:
            status = "running"
        elif summary.get("failed", 0) > 0 or summary.get("not_run", 0) > 0:
            status = "failed"
        else:
            status = "succeeded"
    elif isinstance(data.get("verify"), dict) and data["verify"].get("state") in ("running", "failed", "cancelled", "timed_out", "interrupted"):
        vstate = data["verify"]["state"]
        status = "running" if vstate == "running" else "failed"
    elif data.get("timed_out") or state == "timed_out":
        status = "timed_out"
    elif state in ("cancelled", "interrupted"):
        status = state
    elif data.get("exit_code") not in (None, 0):
        status = "failed"
    elif isinstance(state, str) and state:
        status = state
    else:
        status = "succeeded"

    if is_error and text_summary and not data:
        return status, text_summary

    if data:
        semantic = _summarize_tool_dict(tool_name, data, short_path=short_path, max_str=max_str)
        if semantic:
            return status, semantic

    if text_summary:
        return status, text_summary
    if isinstance(result, dict):
        return status, _truncate_str(_format_kv_args(result, short_path=short_path, max_total=max_str), max_str)
    return status, ""


def sanitize_http_path(path: str) -> str:
    """Mask one-time ticket segments in /owner, /upload, and /download paths."""
    if not isinstance(path, str):
        return ""
    return _TICKET_PATH_RE.sub(lambda m: f"/{m.group(1)}/<ticket>", path)


def _short_cid(cid: str | None) -> str:
    raw = str(cid or "-")
    if raw.startswith("link-") and len(raw) > 13:
        return raw[-8:]
    return raw[:12]


class _ConsoleFormatter(logging.Formatter):
    def __init__(self, *, use_color: bool):
        super().__init__(datefmt="%H:%M:%S")
        self.use_color = use_color

    def _paint(self, code: str, text: str) -> str:
        if not self.use_color:
            return text
        return f"{code}{text}{_ANSI_RESET}"

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, self.datefmt)
        ts_part = self._paint(_ANSI_DIM, ts)
        event = getattr(record, "call_event", None)
        if not isinstance(event, dict):
            return f"{ts_part} {record.getMessage()}"

        kind = event.get("kind")
        if kind == "mcp_start":
            tool = event["tool"]
            summary = summarize_args(tool, event.get("arguments"), short_path=True)
            icon = self._paint(_ANSI_CYAN, "▶")
            name_col = self._paint(_ANSI_BOLD, _pad_display(tool_display_name(tool), 22))
            return f"{ts_part} {icon} {name_col} {'':>6}  {summary}".rstrip()

        if kind == "mcp_end":
            tool = event["tool"]
            status = event["status"]
            elapsed = _format_elapsed(int(event["elapsed_ms"]))
            summary = event.get("console_summary") or ""
            icon_char, color = _status_style(status)
            icon = self._paint(color, icon_char)
            name_col = _pad_display(tool_display_name(tool), 22)
            elapsed_col = self._paint(_ANSI_DIM, f"{elapsed:>6}")
            return f"{ts_part} {icon} {name_col} {elapsed_col}  {summary}".rstrip()

        if kind == "approval_start":
            label = f"审批·{tool_display_name(event['tool'])}"
            icon = self._paint(_ANSI_YELLOW, "▶")
            name_col = _pad_display(label, 22)
            return f"{ts_part} {icon} {name_col} {'':>6}  项目={event.get('project') or '-'} ({event['id']})"

        if kind == "approval_end":
            label = f"审批·{tool_display_name(event['tool'])}"
            status = event["status"]
            elapsed = _format_elapsed(int(event["elapsed_ms"]))
            icon_char, color = _status_style(status)
            icon = self._paint(color, icon_char)
            name_col = _pad_display(label, 22)
            elapsed_col = self._paint(_ANSI_DIM, f"{elapsed:>6}")
            summary = event.get("console_summary") or ""
            return f"{ts_part} {icon} {name_col} {elapsed_col}  {summary}".rstrip()

        if kind == "http":
            code = int(event["status_code"])
            elapsed = _format_elapsed(int(event["elapsed_ms"]))
            icon_char, color = ("✗", _ANSI_RED) if code >= 400 else ("✓", _ANSI_GREEN)
            icon = self._paint(color, icon_char)
            name_col = _pad_display("HTTP 请求", 22)
            elapsed_col = self._paint(_ANSI_DIM, f"{elapsed:>6}")
            return f"{ts_part} {icon} {name_col} {elapsed_col}  {event['method']} {event['path']} ({code})"

        return f"{ts_part} {record.getMessage()}"


class _FileFormatter(logging.Formatter):
    def __init__(self):
        super().__init__(datefmt="%Y-%m-%d %H:%M:%S")

    def _format_line(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, self.datefmt)
        event = getattr(record, "call_event", None)
        if not isinstance(event, dict):
            return f"{ts} {record.getMessage()}"

        kind = event.get("kind")
        if kind == "mcp_start":
            action = tool_display_name(event["tool"])
            summary = summarize_args(event["tool"], event.get("arguments"), short_path=False)
            chat = f" chat={event['chat']}" if event.get("chat") else ""
            return f"{ts} [MCP ->] action={action} tool={event['tool']} conn={event['conn']}{chat} args={summary}"

        if kind == "mcp_end":
            action = tool_display_name(event["tool"])
            summary = event.get("file_summary") or ""
            tail = f" {summary}" if summary else ""
            return (
                f"{ts} [MCP <-] action={action} tool={event['tool']} conn={event['conn']} "
                f"status={event['status']} elapsed={event['elapsed_ms']}ms{tail}"
            )

        if kind == "approval_start":
            action = tool_display_name(event["tool"])
            return (
                f"{ts} [APPROVAL ->] id={event['id']} action={action} tool={event['tool']} "
                f"conn={event['conn']} project={event.get('project') or '-'}"
            )

        if kind == "approval_end":
            action = tool_display_name(event["tool"])
            summary = event.get("file_summary") or ""
            tail = f" {summary}" if summary else ""
            return (
                f"{ts} [APPROVAL <-] id={event['id']} action={action} tool={event['tool']} "
                f"conn={event['conn']} status={event['status']} elapsed={event['elapsed_ms']}ms{tail}"
            )

        if kind == "http":
            return (
                f"{ts} [HTTP] {event['method']} {event['path']} "
                f"status={event['status_code']} elapsed={event['elapsed_ms']}ms"
            )

        return f"{ts} {record.getMessage()}"

    def format(self, record: logging.LogRecord) -> str:
        # Keep every log entry strictly single-line so multiline tool args never split records.
        return self._format_line(record).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _status_style(status: str) -> tuple[str, str]:
    if status == "pending":
        return "⏳", _ANSI_YELLOW
    if status in ("failed", "error", "timed_out", "denied"):
        return "✗", _ANSI_RED
    if status in ("interrupted", "stale", "cancelled"):
        return "⚡", _ANSI_MAGENTA
    return "✓", _ANSI_GREEN


def _get_logger() -> logging.Logger:
    logger = logging.getLogger(CALL_LOGGER_NAME)
    logger.propagate = False
    return logger


def configure_call_logging(
    *,
    verbose: bool = False,
    log_file: Path | str | None = None,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    """Configure console and/or rotating file logging for MCP calls and key HTTP routes."""
    logger = _get_logger()
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    if not verbose and not log_file:
        logger.setLevel(logging.WARNING)
        logger.addHandler(logging.NullHandler())
        return logger

    logger.setLevel(logging.INFO)

    if verbose:
        stream = sys.stdout
        stream_handler = logging.StreamHandler(stream)
        stream_handler.setFormatter(_ConsoleFormatter(use_color=_supports_color(stream)))
        logger.addHandler(stream_handler)

    if log_file:
        path = Path(log_file).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            str(path),
            maxBytes=max(1, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",
        )
        file_handler.setFormatter(_FileFormatter())
        logger.addHandler(file_handler)

    for noisy_name in _NOISY_LOGGERS:
        logging.getLogger(noisy_name).setLevel(logging.WARNING)

    return logger


def log_mcp_start(cid: str, name: str, arguments, *, session=None) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    chat = session.get("path") if isinstance(session, dict) else None
    event = {
        "kind": "mcp_start",
        "tool": name,
        "conn": _short_cid(cid),
        "chat": chat,
        "arguments": arguments,
    }
    logger.info("[MCP ->] %s", name, extra={"call_event": event})


def log_mcp_end(
    cid: str,
    name: str,
    elapsed_ms: int,
    *,
    result=None,
    error: BaseException | None = None,
) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    if error is not None:
        status = "error"
        console_summary = f"error={_truncate_str(_compact_text(str(error)), 180)}"
        file_summary = f"error={_truncate_str(_compact_text(str(error)), 300)}"
    else:
        status, console_summary = summarize_result(result, tool_name=name, short_path=True)
        _, file_summary = summarize_result(result, tool_name=name, short_path=False, max_str=300)
    event = {
        "kind": "mcp_end",
        "tool": name,
        "conn": _short_cid(cid),
        "status": status,
        "elapsed_ms": elapsed_ms,
        "console_summary": console_summary,
        "file_summary": file_summary,
    }
    logger.info("[MCP <-] %s", name, extra={"call_event": event})


def log_approval_start(aid: str, cid: str, name: str, project: str | None) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    event = {
        "kind": "approval_start",
        "id": aid,
        "tool": name,
        "conn": _short_cid(cid),
        "project": project or "-",
    }
    logger.info("[APPROVAL ->] %s", aid, extra={"call_event": event})


def log_approval_end(
    aid: str,
    cid: str,
    name: str,
    status: str,
    elapsed_ms: int,
    *,
    summary: str | None = None,
) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    compact = _compact_text(summary or "")
    event = {
        "kind": "approval_end",
        "id": aid,
        "tool": name,
        "conn": _short_cid(cid),
        "status": status,
        "elapsed_ms": elapsed_ms,
        "console_summary": _truncate_str(compact, 140) if compact else "",
        "file_summary": _truncate_str(compact, 300) if compact else "",
    }
    logger.info("[APPROVAL <-] %s", aid, extra={"call_event": event})


def log_http_request(method: str, path: str, status_code: int, elapsed_ms: int) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    event = {
        "kind": "http",
        "method": method,
        "path": sanitize_http_path(path),
        "status_code": status_code,
        "elapsed_ms": elapsed_ms,
    }
    logger.info("[HTTP] %s %s", method, event["path"], extra={"call_event": event})


def log_shell_pool(message: str, *, level: int = logging.INFO) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(level):
        return
    logger.log(level, "[SHELL-POOL] %s", _compact_text(message))
