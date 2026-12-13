"""Structured, redacted console & rotating-file logging for MCP tool calls and key HTTP events."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys

CALL_LOGGER_NAME = "gemini_bridge.call_log"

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

_TICKET_PATH_RE = re.compile(r"^/(owner|upload|download)/[^/?#]+")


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

    formatter = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logger.setLevel(logging.INFO)

    if verbose:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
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
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    for noisy_name in _NOISY_LOGGERS:
        logging.getLogger(noisy_name).setLevel(logging.WARNING)

    return logger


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


def _extract_content_summary(content, *, max_str: int) -> str:
    if not content:
        return ""
    parts = []
    for block in content:
        block_type = getattr(block, "type", None) or (block.get("type") if isinstance(block, dict) else None)
        text = getattr(block, "text", None) if not isinstance(block, dict) else block.get("text")
        if isinstance(text, str):
            parts.append(_compact_text(text))
        elif block_type == "image" or hasattr(block, "mimeType"):
            mime = getattr(block, "mimeType", None) or (block.get("mimeType") if isinstance(block, dict) else None)
            parts.append(f"<image {mime or 'binary'}>")
        else:
            parts.append(f"<{block_type or 'block'}>")
    return _truncate_str(" ".join(p for p in parts if p), max_str)


def summarize_result(result, *, max_str: int = 300) -> tuple[str, str]:
    """Return (status, concise_summary) for a tool dict or CallToolResult."""
    if result is None:
        return "succeeded", ""

    is_error = bool(getattr(result, "isError", False))
    structured = result if isinstance(result, dict) else getattr(result, "structuredContent", None)
    data = structured if isinstance(structured, dict) else {}

    if data.get("status") == "pending" and data.get("id"):
        return "pending", f"approval={data['id']}"
    if data.get("interrupted_by_owner"):
        return "interrupted", "interrupted_by_owner=true"

    state = data.get("state")
    if is_error:
        status = "failed"
    elif data.get("timed_out"):
        status = "timed_out"
    elif data.get("exit_code") not in (None, 0):
        status = "failed"
    elif isinstance(state, str) and state:
        status = state
    else:
        status = "succeeded"

    parts = []
    if data.get("job_id"):
        parts.append(f"job={data['job_id']}")
    if data.get("exit_code") is not None:
        parts.append(f"exit={data['exit_code']}")

    if isinstance(result, dict):
        text_summary = sanitize_args(result, max_str=max_str, max_items=10, max_total=max_str)
    else:
        text_summary = _extract_content_summary(getattr(result, "content", None), max_str=max_str)

    if text_summary:
        parts.append(text_summary)
    return status, _truncate_str(" ".join(parts), max_str)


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


def log_mcp_start(cid: str, name: str, arguments, *, session=None) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    args_text = sanitize_args(arguments)
    sess_hint = f" chat={session['path']}" if isinstance(session, dict) and session.get("path") else ""
    logger.info("[MCP ->] tool=%s conn=%s%s args=%s", name, _short_cid(cid), sess_hint, args_text)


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
        err_text = _truncate_str(_compact_text(str(error)), 300)
        logger.info("[MCP <-] tool=%s conn=%s status=error elapsed=%dms error=%s", name, _short_cid(cid), elapsed_ms, err_text)
        return
    status, summary = summarize_result(result)
    if summary:
        logger.info("[MCP <-] tool=%s conn=%s status=%s elapsed=%dms %s", name, _short_cid(cid), status, elapsed_ms, summary)
    else:
        logger.info("[MCP <-] tool=%s conn=%s status=%s elapsed=%dms", name, _short_cid(cid), status, elapsed_ms)


def log_approval_start(aid: str, cid: str, name: str, project: str | None) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    logger.info("[APPROVAL ->] id=%s tool=%s conn=%s project=%s", aid, name, _short_cid(cid), project or "-")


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
    if summary:
        logger.info(
            "[APPROVAL <-] id=%s tool=%s conn=%s status=%s elapsed=%dms %s",
            aid,
            name,
            _short_cid(cid),
            status,
            elapsed_ms,
            _truncate_str(_compact_text(summary), 300),
        )
    else:
        logger.info(
            "[APPROVAL <-] id=%s tool=%s conn=%s status=%s elapsed=%dms",
            aid,
            name,
            _short_cid(cid),
            status,
            elapsed_ms,
        )


def log_http_request(method: str, path: str, status_code: int, elapsed_ms: int) -> None:
    logger = _get_logger()
    if not logger.isEnabledFor(logging.INFO):
        return
    logger.info("[HTTP] %s %s status=%d elapsed=%dms", method, sanitize_http_path(path), status_code, elapsed_ms)
