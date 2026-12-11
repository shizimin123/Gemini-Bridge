"""Read-only HTTP monitor endpoints plus remote command stop for server-direct deployments.

Security model:
- Disabled by default; routes are only registered when `--enable-monitor` or `GEMINI_BRIDGE_MONITOR=1` is set.
- Authenticated with a 256-bit Bearer token stored in `<state>/monitor_token.json` (0600 inside 0700 state dir).
- Invalid or missing credentials return 404 Not Found with `Cache-Control: no-store`.
- Exposes only read snapshots (`dashboard`, `activity`, `approvals`) with secret redaction,
  plus `POST /monitor/calls/{call_id}/stop` to interrupt an active stoppable command.
- Never exposes policy edits, approval decisions, workspace mutations, or local path reveal.
"""

from __future__ import annotations

import asyncio
import hmac
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

from starlette.responses import JSONResponse, PlainTextResponse

from .control_store import Problem
from .i18n import ui_language_payload
from .settings import read_json, write_json

MONITOR_TOKEN_FILE = "monitor_token.json"
_CALL_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SEC_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_BEARER_RE = re.compile(
    r"(?i)(\b(?:authorization\s*:\s*)?bearer\s+)[A-Za-z0-9._~+/=-]{8,}"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:access[_-]?|refresh[_-]?|auth[_-]?|api[_-]?|monitor[_-]?|tunnel[_-]?)?"
    r"(?:token|secret|password|passwd|pwd|api[_-]?key|private[_-]?key))"
    r"(\s*[:=]\s*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;\"'`]+)"
)
_URL_CRED_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")


def monitor_enabled_from_env() -> bool:
    raw = os.environ.get("GEMINI_BRIDGE_MONITOR", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def ensure_monitor_token(directory: Path, *, rotate: bool = False) -> str:
    """Read or generate (optionally rotate) the 256-bit monitor Bearer token."""
    path = directory / MONITOR_TOKEN_FILE
    if not rotate:
        existing = read_json(path, {})
        token = existing.get("token") if isinstance(existing, dict) else None
        if isinstance(token, str) and len(token) >= 32:
            return token
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    write_json(path, {"token": token, "createdAt": int(time.time())})
    return token


def load_monitor_token(directory: Path) -> str | None:
    existing = read_json(directory / MONITOR_TOKEN_FILE, {})
    token = existing.get("token") if isinstance(existing, dict) else None
    if isinstance(token, str) and len(token) >= 32:
        return token
    return None


def redact_sensitive(text: str | None) -> str | None:
    if text is None or not isinstance(text, str) or not text:
        return text
    out = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", out)
    out = _URL_CRED_RE.sub(r"\1[REDACTED]@", out)
    return out


def redact_activity_payload(payload: dict) -> dict:
    items = []
    for item in payload.get("items", []):
        copied = dict(item)
        if "summary" in copied:
            copied["summary"] = redact_sensitive(copied["summary"])
        if "log" in copied:
            copied["log"] = redact_sensitive(copied["log"])
        items.append(copied)
    return {"items": items, "nextCursor": payload.get("nextCursor")}


def redact_approvals_payload(payload: dict) -> dict:
    items = []
    for item in payload.get("items", []):
        copied = dict(item)
        for field in ("diff", "impact", "command"):
            if field in copied and isinstance(copied[field], str):
                copied[field] = redact_sensitive(copied[field])
        if isinstance(copied.get("targets"), list):
            copied["targets"] = [
                redact_sensitive(t) if isinstance(t, str) else t
                for t in copied["targets"]
            ]
        items.append(copied)
    return {"items": items, "nextCursor": payload.get("nextCursor")}


def build_monitor_dashboard(state: Path, store, origin: str, port: int, version: str) -> dict:
    projects, registry, plugins = [], "ready", []
    has_command = True
    try:
        data = store.catalog(origin)
        has_command = bool(data.get("capabilities", {}).get("command", True))
        plugins = data.get("plugins", [])
        for name, spec in list(data.get("projects", {}).items())[:64]:
            projects.append(
                {
                    "id": name,
                    "path": spec["root"],
                    "tasks": list(spec.get("tasks", ()))[:32],
                    "isDefault": name == data.get("default"),
                }
            )
    except (Problem, OSError, KeyError, TypeError, ValueError, AttributeError):
        projects, registry = [], "unavailable"

    capabilities = {
        "command": has_command,
        "stopCall": True,
        "policyEdit": False,
        "approvalDecide": False,
        "workspaceAdd": False,
        "workspaceRemove": False,
        "workspacePick": False,
        "pathReveal": False,
        "fileCards": False,
        "ownerNotes": False,
        "sessionTickets": False,
        "sessionModes": False,
        "uiLanguage": True,
    }
    summary = store.dashboard(origin)
    for call in summary.get("activeCalls", []):
        if isinstance(call.get("summary"), str):
            call["summary"] = redact_sensitive(call["summary"])
    last_call = summary.get("lastToolCall")
    if isinstance(last_call, dict) and isinstance(last_call.get("summary"), str):
        last_call["summary"] = redact_sensitive(last_call["summary"])
    if has_command:
        for row in summary.get("policies", []):
            pol = row.get("policy")
            if isinstance(pol, dict):
                pol.setdefault("command", "ask")
                pol.setdefault("commandAllowPrefixes", [])
    return {
        "service": {"state": "ready", "port": port, "version": version, "origin": origin},
        "projects": projects,
        "registry": registry,
        "enforcement": "active",
        "mode": "remote-monitor",
        "plugins": plugins,
        "capabilities": capabilities,
        "uiLanguage": ui_language_payload(state),
        "ownerNotes": [],
        "chatSessions": [],
        **summary,
    }


def _not_found() -> PlainTextResponse:
    return PlainTextResponse("Not found.", status_code=404, headers=_SEC_HEADERS)


def _ok(data) -> JSONResponse:
    return JSONResponse({"v": 1, "ok": True, "data": data}, headers=_SEC_HEADERS)


def _err(code: str, message: str, *, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"v": 1, "ok": False, "error": {"code": code, "message": message}},
        status_code=status_code,
        headers=_SEC_HEADERS,
    )


def _authorized(request, state: Path) -> bool:
    expected = load_monitor_token(state)
    if not expected:
        return False
    auth = request.headers.get("authorization") or ""
    parts = auth.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def add_monitor_routes(mcp, state: Path, store, origin: str, port: int, version: str) -> None:
    """Register strictly scoped HTTP monitor endpoints on the FastMCP Starlette app."""
    ensure_monitor_token(state)

    @mcp.custom_route("/monitor/dashboard", methods=["GET"])
    async def monitor_dashboard(request):
        if not _authorized(request, state):
            return _not_found()
        try:
            data = await asyncio.to_thread(build_monitor_dashboard, state, store, origin, port, version)
            return _ok(data)
        except (Problem,) as exc:
            return _err(exc.code, str(exc), status_code=400)
        except (OSError, sqlite3.Error):
            return _err("unavailable", "Monitor control store is temporarily unavailable.", status_code=503)

    @mcp.custom_route("/monitor/activity", methods=["GET"])
    async def monitor_activity(request):
        if not _authorized(request, state):
            return _not_found()
        cursor = request.query_params.get("cursor") or None
        try:
            raw = await asyncio.to_thread(store.activity, cursor)
            return _ok(redact_activity_payload(raw))
        except Problem as exc:
            return _err(exc.code, str(exc), status_code=400)
        except (OSError, sqlite3.Error):
            return _err("unavailable", "Monitor control store is temporarily unavailable.", status_code=503)

    @mcp.custom_route("/monitor/approvals", methods=["GET"])
    async def monitor_approvals(request):
        if not _authorized(request, state):
            return _not_found()
        cursor = request.query_params.get("cursor") or None
        try:
            raw = await asyncio.to_thread(store.approvals, cursor)
            return _ok(redact_approvals_payload(raw))
        except Problem as exc:
            return _err(exc.code, str(exc), status_code=400)
        except (OSError, sqlite3.Error):
            return _err("unavailable", "Monitor control store is temporarily unavailable.", status_code=503)

    @mcp.custom_route("/monitor/calls/{call_id}/stop", methods=["POST"])
    async def monitor_stop_call(request):
        if not _authorized(request, state):
            return _not_found()
        call_id = request.path_params.get("call_id", "")
        if not _CALL_ID_RE.fullmatch(call_id):
            return _err("invalid_request", "Invalid call ID.", status_code=400)
        try:
            # Store.stop_call polls synchronously for up to 8s waiting for monitor_jobs on the main loop;
            # offloading to a worker thread avoids deadlocking the ASGI event loop.
            data = await asyncio.to_thread(store.stop_call, origin, call_id)
            return _ok(data)
        except Problem as exc:
            status = 404 if exc.code == "not_found" else 409 if exc.code in ("already_finished", "stop_pending") else 400
            return _err(exc.code, str(exc), status_code=status)
        except (OSError, sqlite3.Error):
            return _err("unavailable", "Monitor control store is temporarily unavailable.", status_code=503)
