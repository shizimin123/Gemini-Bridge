"""Opaque, chat-scoped references to paths returned by successful file tools."""

import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3


FILE_CARD_INSTRUCTIONS = '''
When replying in the Gemini web chat, append one file-card block after
your normal answer if a successful local tool result contains relevant entries
in its top-level file_cards list. Copy each fileRef verbatim from those entries;
never invent an ID, substitute a path, or add a card for a failed tool result.
Prefer copying file_card_reply.block directly from the tool result when its files are all relevant.
Include at most eight distinct references, with short labels in the user's language.
Use exactly one fenced text block, with GB_FILES_V1 on the first line and a strict
JSON object on the remaining lines. Format example (placeholder only; never reuse it):

```text
GB_FILES_V1
{"files":[{"label":"Source file","fileRef":"<copy the fileRef from the tool>"}]}
```

If there are no relevant references, omit the entire block. Do not call tools
solely to populate cards or retry a reply for missing cards. Keep the normal
answer useful on its own, using plain file names in the Gemini reply rather
than wrapping paths in inline backticks for the old reveal buttons.
'''.strip()

_CHAT_PATH = re.compile(r"/(?:u/\d+/)?app/[\w-]{1,160}")
_REFERENCE = re.compile(r"gbf_[0-9a-f]{32}")
_MAX_CARDS = 8
_MAX_STORED = 2048
log = logging.getLogger(__name__)


class FileCards:
    def __init__(self, store, instance):
        self.store = store
        self.instance = instance
        with store.tx() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS file_card_refs (
                    ref TEXT PRIMARY KEY, instance TEXT NOT NULL,
                    chat_path TEXT NOT NULL, path TEXT NOT NULL
                )
            """)

    def publish(self, name, result, session):
        chat_path = session["path"] if session else ""
        if not _CHAT_PATH.fullmatch(chat_path) or not isinstance(result, dict):
            return
        if name in ("read_file", "read_lines", "list_directory", "apply_patch"):
            paths = [result.get("path")]
        elif name in ("read_project_files", "write_project_files", "file_outline"):
            paths = [item.get("path") for item in result.get("results", []) if item.get("ok") is True]
        elif name == "patch_project_files":
            paths = [item.get("path") for item in result.get("files", [])]
        elif name == "search_files":
            if not result.get("checkout"):
                return
            checkout = Path(result["checkout"])
            paths = [str(checkout / item["path"]) for item in result.get("matches", [])]
        elif name == "batch_search":
            if not result.get("checkout"):
                return
            checkout = Path(result["checkout"])
            paths = [
                str(checkout / match["path"])
                for item in result.get("results", [])
                if item.get("ok") is True
                for match in item.get("matches", [])
                if isinstance(match, dict) and match.get("path")
            ]
        else:
            return

        unique_paths = list(dict.fromkeys(
            path for path in paths if isinstance(path, str) and Path(path).is_absolute()
        ))[:_MAX_CARDS]
        if not unique_paths:
            return
        cards = [{"fileRef": "gbf_" + secrets.token_hex(16), "path": path} for path in unique_paths]
        try:
            with self.store.tx() as db:
                db.executemany(
                    "INSERT INTO file_card_refs(ref,instance,chat_path,path) VALUES (?,?,?,?)",
                    [(card["fileRef"], self.instance, chat_path, card["path"]) for card in cards],
                )
                db.execute("""
                    DELETE FROM file_card_refs WHERE rowid IN (
                        SELECT rowid FROM file_card_refs ORDER BY rowid DESC LIMIT -1 OFFSET ?
                    )
                """, (_MAX_STORED,))
        except sqlite3.Error:
            # Optional reply decoration must not turn a successful tool call into an error.
            log.warning("Could not persist file-card references", exc_info=True)
            return
        result["file_cards"] = cards
        files = [{"label": (Path(card["path"]).name.strip() or "Local directory")[:120],
                  "fileRef": card["fileRef"]} for card in cards]
        payload = json.dumps({"files": files}, ensure_ascii=False, separators=(",", ":"))
        result["file_card_reply"] = {
            "instruction": "Gemini web reply: if relevant, append this block after the answer. "
                           "If selecting a subset, copy the corresponding fileRef values exactly. "
                           "Omit the whole block if none are relevant. Do not retry.",
            "block": f"```text\nGB_FILES_V1\n{payload}\n```",
        }

    def path_for(self, ref, chat_path):
        if (not isinstance(ref, str) or not _REFERENCE.fullmatch(ref)
                or not isinstance(chat_path, str) or not _CHAT_PATH.fullmatch(chat_path)):
            return None
        with self.store.read_tx() as db:
            row = db.execute(
                "SELECT path FROM file_card_refs WHERE ref=? AND instance=? AND chat_path=?",
                (ref, self.instance, chat_path),
            ).fetchone()
        return row[0] if row else None
