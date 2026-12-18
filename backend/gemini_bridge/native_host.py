"""Owner-only Native Messaging v1 control plane."""

import http.client
import json
import sqlite3
import struct
import sys

from . import __version__
from .control_store import Problem, Store
from .i18n import save_ui_lang_pref, t, ui_language_payload
from .settings import read_json, state_dir

from .workspace_admin import WorkspaceError, native_add, native_remove, native_workspace_request
from .path_reveal import RevealError, desktop_available, pick_directory, picker_available, show_target

MAX_REQUEST = 8192
MAX_REPLY = 1024 * 1024 - 1


def health(directory):
    runtime = read_json(directory / "runtime.json", {})
    if not runtime:
        return None, {}
    connection = http.client.HTTPConnection("127.0.0.1", runtime["port"], timeout=1.25)
    try:
        connection.request("GET", "/healthz", headers={"X-Gemini-Bridge-Check": runtime["nonce"]})
        reply = connection.getresponse()
        if (reply.status == 200 and reply.read(16) == b"ready\n"
            and reply.getheader("X-Gemini-Bridge-Enforcement") == "v1"
            and reply.getheader("X-Gemini-Bridge-Catalog") == runtime["origin"]):
            return runtime["origin"], {"port": runtime["port"], "version": __version__,
                                       "origin": runtime["origin"]}
    except (OSError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    return None, {}


def dashboard(directory, store, instance, service, chat_path=None):
    projects, registry, plugins = [], "ready", []
    capabilities = {}
    try:
        data = (
            store.catalog(instance) if store else read_json(directory / "projects.json", {"projects": {}, "default": None})
        )
        capabilities = dict(data.get("capabilities", {}), workspaceAdd=bool(data.get("workspaceEndpoint")),
                            workspacePick=bool(data.get("workspaceEndpoint")) and picker_available(),
                            workspaceRemove=bool(data.get("workspaceEndpoint")),
                            pathReveal=bool(data.get("revealSupported")) and desktop_available(),
                            fileCards=bool(data.get("fileCardsSupported")) and desktop_available()) if store else {}
        plugins = data.get("plugins", []) if store else []
        for name, p in list(data["projects"].items())[:64]:
            projects.append(
                {
                    "id": name,
                    "path": p["root"],
                    "tasks": list(p["tasks"])[:32],
                    "isDefault": name == data.get("default"),
                }
            )
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        projects, registry = [], "unavailable"
    if store:
        capabilities["ownerNoteScopes"] = True
    capabilities["uiLanguage"] = True
    summary = store.dashboard(instance) if store else {
        "connections": [], "policies": [], "pendingCount": 0, "activeCalls": [], "lastToolCall": None,
    }
    if capabilities.get("command"):
        for row in summary["policies"]:
            row["policy"].setdefault("command", "ask")
            row["policy"].setdefault("commandAllowPrefixes", [])
    return {
        "service": {"state": "ready" if instance else "offline", **service},
        "projects": projects,
        "registry": registry,
        "enforcement": "active" if store else "not_installed",
        "mode": "local",
        "plugins": plugins,
        "capabilities": capabilities,
        "uiLanguage": ui_language_payload(directory),
        "ownerNotes": store.list_notes(10) if store else [],
        "chatSessions": store.list_chat_sessions(instance, chat_path=chat_path) if store else [],
        **summary,
    }


def dispatch(request, directory=None):
    try:
        directory = directory if directory is not None else state_dir()
        if not isinstance(request, dict) or type(request.get("v")) is not int or request["v"] != 1:
            return error("version", t("native.version", directory=directory))
        fields = {
            "dashboard.get": set(),
            "projects.pick": set(),
            "projects.add": {"path"},
            "projects.remove": {"projectId"},
            "path.reveal": {"path"},
            "fileCards.resolve": {"fileRef", "chatPath"},
            "fileCards.reveal": {"fileRef", "chatPath"},
            "policy.save": {"projectId", "policy", "revision"},
            "approvals.list": set(),
            "approvals.decide": {"id", "decision"},
            "activity.list": {"cursor"},
            "calls.stop": {"id"},
            "notes.enqueue": {"text"},
            "notes.cancel": {"id"},
            "session.ticket": {"cid", "path"},
            "session.mode": {"cid", "path", "mode"},
            "session.project": {"cid", "path", "project"},
            "prefs.setLanguage": {"lang"},
        }
        op = request.get("op")
        if not isinstance(op, str) or op not in fields:
            return error("unsupported", t("native.unsupported", directory=directory))
        if op == "dashboard.get" and "chatPath" in request:
            fields[op].add("chatPath")
        if op == "path.reveal" and "projectId" in request:
            fields[op].add("projectId")
        if op == "projects.pick" and "initialPath" in request:
            fields[op].add("initialPath")
        if op == "projects.add":
            fields[op] |= set(request) & {"name", "makeDefault"}
        if op == "notes.enqueue":
            fields[op] |= set(request) & {"mode", "cid", "from", "scope", "sessionPath"}
        if op == "session.ticket":
            fields[op] |= set(request) & {"draftToken", "lookupOnly", "promoteOnly"}
        if op == "approvals.list" and "cursor" in request:
            fields[op] = {"cursor"}
        if request.keys() != fields[op] | {"v", "op"}:
            return error("invalid_request", t("native.invalid_fields", directory=directory))
        instance, service = health(directory)
        path = directory / "control.sqlite3"
        store = Store(path, note_instance=instance) if instance and path.is_file() else None
        if op == "dashboard.get":
            chat_path = request.get("chatPath")
            if "chatPath" in request and (not isinstance(chat_path, str) or not chat_path.startswith("/")):
                return error("invalid_request", t("native.invalid_fields", directory=directory))
            data = dashboard(directory, store, instance, service, chat_path=chat_path)
        elif op == "prefs.setLanguage":
            try:
                save_ui_lang_pref(directory, request["lang"])
            except ValueError as exc:
                return error("invalid_request", str(exc))
            data = {"uiLanguage": ui_language_payload(directory)}
        elif not store:
            return error("unavailable", t("native.service_unavailable", directory=directory))
        elif op == "session.ticket":
            if not store.catalog(instance).get("capabilities", {}).get("sessionTickets"):
                return error("unavailable", t("native.update_helper", directory=directory))
            lookup = request.get("lookupOnly", False)
            promote = request.get("promoteOnly", False)
            if type(lookup) is not bool or type(promote) is not bool or (lookup and promote):
                return error("invalid_request", t("native.invalid_lookup", directory=directory))
            if promote and not store.catalog(instance).get("capabilities", {}).get("sessionTicketPromote"):
                return error("unavailable", t("native.update_helper", directory=directory))
            data = store.chat_ticket(instance, request["cid"], request["path"], request.get("draftToken"),
                                     lookup_only=lookup, promote_only=promote)
        elif op == "session.mode":
            if not store.catalog(instance).get("capabilities", {}).get("sessionModes"):
                return error("unavailable", t("native.update_helper", directory=directory))
            data = store.set_chat_mode(instance, request["cid"], request["path"], request["mode"])
        elif op == "session.project":
            catalog = store.catalog(instance)
            if not catalog.get("capabilities", {}).get("sessionProjects"):
                return error("unavailable", t("native.update_helper", directory=directory))
            data = store.set_chat_project(
                instance, request["cid"], request["path"], request["project"],
                projects=catalog.get("projects"),
            )
        elif op == "notes.enqueue":
            data = {"note": store.enqueue_note(request["text"], cid=request.get("cid", "*"),
                                               mode=request.get("mode", "note"), sender=request.get("from", "owner"),
                                               session_path=request.get("sessionPath"), scope=request.get("scope"))}
        elif op == "notes.cancel":
            if not isinstance(request["id"], str):
                return error("invalid_request", t("native.note_id", directory=directory))
            data = {"note": store.cancel_note(request["id"])}
        elif op in ("fileCards.resolve", "fileCards.reveal"):
            catalog = store.catalog(instance)
            if not catalog.get("fileCardsSupported"):
                return error("unavailable", t("workspace.update_helper", directory=directory))
            message = {"op": "fileCards.resolve", "fileRef": request["fileRef"], "chatPath": request["chatPath"]}
            target = native_workspace_request(catalog, message, directory=directory)
            data = show_target(target, directory=directory) if op == "fileCards.reveal" else target
        elif op == "path.reveal":
            catalog = store.catalog(instance)
            if not catalog.get("revealSupported"):
                return error("unavailable", t("workspace.update_helper", directory=directory))
            message = {"op": op, "path": request["path"], "projectId": request.get("projectId")}
            target = native_workspace_request(catalog, message, directory=directory)
            data = show_target(target, directory=directory)
        elif op == "projects.pick":
            data = pick_directory(request.get("initialPath"), directory=directory)
        elif op == "projects.add":
            data = native_add(store.catalog(instance), request, directory=directory)
        elif op == "projects.remove":
            data = native_remove(store.catalog(instance), request, directory=directory)
        elif op == "policy.save":
            catalog = store.catalog(instance)
            data = store.save(
                request["projectId"], request["policy"], request["revision"], catalog["projects"],
                {item["permissionKey"] for item in catalog.get("plugins", [])},
                commands=bool(catalog.get("capabilities", {}).get("command")),
            )
        elif op == "calls.stop":
            data = store.stop_call(instance, request["id"])
        elif op == "approvals.list":
            data = store.approvals(request.get("cursor"))
        elif op == "approvals.decide":
            data = store.decide(request["id"], request["decision"], instance=instance)
        else:
            data = store.activity(request["cursor"])
        return {"v": 1, "ok": True, "data": data}
    except (Problem, WorkspaceError, RevealError) as exc:
        return error(exc.code, str(exc))
    except (TypeError, ValueError, KeyError, RecursionError):
        return error("invalid_request", t("native.invalid_data", directory=directory))
    except (OSError, sqlite3.Error):
        return error("unavailable", t("native.control_unavailable", directory=directory))


def error(code, message):
    return {"v": 1, "ok": False, "error": {"code": code, "message": message}}


def send(out, reply):
    payload = json.dumps(reply, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_REPLY:
        payload = json.dumps(error("too_large", t("native.too_large", directory=state_dir()))).encode()
    out.write(struct.pack("=I", len(payload)) + payload)
    out.flush()


def serve_frames(source, out):
    while header := source.read(4):
        if len(header) != 4:
            return
        length = struct.unpack("=I", header)[0]
        if not 0 < length <= MAX_REQUEST:
            send(out, error("bad_length", t("native.bad_length", directory=state_dir())))
            return
        message = source.read(length)
        if len(message) != length:
            return
        try:
            request = json.loads(message)
        except (ValueError, RecursionError):
            send(out, error("invalid_json", t("native.invalid_json", directory=state_dir())))
            continue
        send(out, dispatch(request))


def main():
    if sys.platform == "win32":
        import msvcrt
        import os
        for stream in (sys.stdin, sys.stdout):
            msvcrt.setmode(stream.fileno(), os.O_BINARY)
    serve_frames(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
