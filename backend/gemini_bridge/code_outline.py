"""Lightweight multi-language code & document outline extraction for `file_outline`."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
import re
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import Field

from .project_edit import read_text

_EXT_TO_LANG = {
    ".py": "python",
    ".pyi": "python",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".vue": "vue",
    ".svelte": "svelte",
    ".go": "go",
    ".rs": "rust",
    ".cs": "csharp",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".md": "markdown",
    ".markdown": "markdown",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".css": "css",
    ".scss": "css",
    ".less": "css",
    ".html": "html",
    ".htm": "html",
}

_CONTROL_KEYWORDS = frozenset({
    "if", "else", "for", "while", "switch", "case", "default", "catch", "try",
    "finally", "synchronized", "do", "return", "throw", "new", "sizeof", "typeof",
    "delete", "await", "yield", "using", "lock", "fixed", "checked", "unchecked",
})

_TYPE_DECL_RE = re.compile(
    r"\b(?:@interface|class|interface|enum|record|struct|trait|namespace|impl)\s+([A-Za-z_][A-Za-z0-9_<>:]*)"
)
_FUNC_DECL_RE = re.compile(
    r"\b(?:function\s*\*?|fn|func\s*(?:\([^)]*\)\s*)?|def)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\("
)
_JS_CONST_FN_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"
)
_JS_CONST_EXPR_FN_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?function\b"
)
_TS_TYPE_ALIAS_RE = re.compile(
    r"^\s*(?:export\s+)?type\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*="
)
_METHOD_CALL_OR_DECL_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|synchronized|native|override|virtual|async|export|default|inline|constexpr|suspend|operator)\s+)*"
    r"(?:[\w<>\[\],.?&*\s]+?\s+)?([A-Za-z_$][A-Za-z0-9_$]*)\s*\("
)
_CSS_RULE_RE = re.compile(r"^\s*([@.#A-Za-z_][^{;]{0,80}?)\s*\{")
_HTML_SFC_TAG_RE = re.compile(r"^\s*<(template|script|style)(?:\s[^>]*)?>", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_YAML_KEY_RE = re.compile(r"^([A-Za-z0-9_.\"-][^:#\r\n]*?)\s*:(?:\s|$)")
_JSON_KEY_RE = re.compile(r'^(\s*)"((?:\\.|[^"\\])+)"\s*:')


def detect_language(path: Path) -> str:
    return _EXT_TO_LANG.get(path.suffix.casefold(), "text")


def _strip_comments_and_strings(lines: list[str], *, allow_backtick: bool = False) -> list[str]:
    """Return code lines with comments and string contents blanked out, preserving line count."""
    cleaned: list[str] = []
    in_block = False
    for line in lines:
        out: list[str] = []
        i = 0
        n = len(line)
        in_quote: str | None = None
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if in_block:
                if ch == "*" and nxt == "/":
                    in_block = False
                    out.append("  ")
                    i += 2
                else:
                    out.append(" ")
                    i += 1
                continue
            if in_quote is not None:
                if ch == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                    out.append(ch)
                else:
                    out.append(" ")
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block = True
                out.append("  ")
                i += 2
                continue
            if ch in ("'", '"') or (allow_backtick and ch == "`"):
                in_quote = ch
                out.append(ch)
                i += 1
                continue
            out.append(ch)
            i += 1
        cleaned.append("".join(out))
    return cleaned


def _outline_python(text: str) -> list[dict]:
    symbols: list[dict] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        lines = text.splitlines()
        py_re = re.compile(r"^(\s*)(async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
        for idx, line in enumerate(lines, 1):
            if m := py_re.match(line):
                kw, name = m.group(2), m.group(3)
                kind = "class" if kw == "class" else ("async_function" if kw.startswith("async") else "function")
                symbols.append({"kind": kind, "name": name, "parent": None, "start_line": idx, "end_line": idx})
        return symbols

    def visit(body: list[ast.stmt], parent: str | None = None) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                end_line = int(getattr(node, "end_lineno", node.lineno) or node.lineno)
                symbols.append({
                    "kind": "class",
                    "name": node.name,
                    "parent": parent,
                    "start_line": int(node.lineno),
                    "end_line": end_line,
                })
                visit(node.body, parent=node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_async = isinstance(node, ast.AsyncFunctionDef)
                if parent:
                    kind = "async_method" if is_async else "method"
                else:
                    kind = "async_function" if is_async else "function"
                end_line = int(getattr(node, "end_lineno", node.lineno) or node.lineno)
                symbols.append({
                    "kind": kind,
                    "name": node.name,
                    "parent": parent,
                    "start_line": int(node.lineno),
                    "end_line": end_line,
                })

    visit(tree.body)
    return symbols


def _detect_brace_symbol(stmt: str, language: str, parent: str | None) -> tuple[str, str] | None:
    stripped = stmt.strip()
    if not stripped or stripped.startswith("@"):
        return None
    if language == "css":
        if m := _CSS_RULE_RE.match(stripped + " {"):
            name = " ".join(m.group(1).split())
            if name:
                return ("rule", name)
        return None

    if m := _TYPE_DECL_RE.search(stripped):
        kw = stripped[m.start():].split(None, 1)[0].lstrip("@")
        name = m.group(1).split("<", 1)[0]
        if kw in ("class", "interface", "enum", "record", "struct", "trait", "namespace", "impl"):
            return (kw, name)

    if language in ("javascript", "typescript"):
        if m := _JS_CONST_FN_RE.match(stripped):
            return ("function", m.group(1))
        if m := _JS_CONST_EXPR_FN_RE.match(stripped):
            return ("function", m.group(1))

    if m := _FUNC_DECL_RE.search(stripped):
        name = m.group(1)
        if name not in _CONTROL_KEYWORDS:
            return ("method" if parent else "function", name)

    # Class method / C-family function / TS class method (skip calls with `;` or `=` before `(`)
    prefix_before_paren = stripped.split("(", 1)[0]
    if "=" in prefix_before_paren or "." in prefix_before_paren:
        return None
    if m := _METHOD_CALL_OR_DECL_RE.match(stripped):
        name = m.group(1)
        if name not in _CONTROL_KEYWORDS:
            return ("method" if parent else "function", name)
    return None


def _outline_brace_language(lines: list[str], language: str, *, line_offset: int = 0) -> list[dict]:
    cleaned = _strip_comments_and_strings(lines, allow_backtick=language in ("javascript", "typescript"))
    symbols: list[dict] = []
    # Stack entries: (depth_entered, symbol_dict_or_None, is_container)
    scope_stack: list[tuple[int, dict | None, bool]] = []
    depth = 0
    pending_stmt = ""
    pending_start = 1

    for idx, clean in enumerate(cleaned, 1):
        line_no = idx + line_offset
        stripped = clean.strip()

        if not stripped:
            continue

        if language == "typescript" and depth <= 1 and stripped.endswith(";"):
            if m := _TS_TYPE_ALIAS_RE.match(stripped):
                symbols.append({
                    "kind": "type",
                    "name": m.group(1),
                    "parent": None,
                    "start_line": line_no,
                    "end_line": line_no,
                })

        if "{" not in clean and "}" not in clean:
            if stripped.startswith("@") and not pending_stmt:
                continue
            if stripped.endswith(";"):
                pending_stmt = ""
            else:
                if not pending_stmt:
                    pending_start = line_no
                pending_stmt = f"{pending_stmt} {stripped}".strip()
                if len(pending_stmt) > 400:
                    pending_stmt = ""
            continue

        # Process braces in the line
        pos = 0
        for ch in clean:
            if ch == "{":
                before = clean[:pos].strip()
                stmt_text = f"{pending_stmt} {before}".strip() if pending_stmt else before
                start_ln = pending_start if pending_stmt else line_no
                pending_stmt = ""

                parent = None
                for _, sym, is_container in reversed(scope_stack):
                    if is_container and sym is not None:
                        parent = sym["name"]
                        break

                detected = _detect_brace_symbol(stmt_text, language, parent)
                if detected is not None:
                    kind, name = detected
                    is_container = kind in ("class", "interface", "enum", "record", "struct", "trait", "namespace", "impl")
                    sym = {
                        "kind": kind,
                        "name": name,
                        "parent": parent,
                        "start_line": start_ln,
                        "end_line": start_ln,
                    }
                    symbols.append(sym)
                    scope_stack.append((depth + 1, sym, is_container))
                else:
                    scope_stack.append((depth + 1, None, False))
                depth += 1
            elif ch == "}":
                if depth > 0:
                    if scope_stack and scope_stack[-1][0] == depth:
                        _, sym, _ = scope_stack.pop()
                        if sym is not None:
                            sym["end_line"] = line_no
                    depth -= 1
                pending_stmt = ""
            pos += 1

        after_last_brace = clean.rsplit("}", 1)[-1].rsplit("{", 1)[-1].strip()
        if after_last_brace and not after_last_brace.endswith(";"):
            pending_stmt = after_last_brace
            pending_start = line_no
        else:
            pending_stmt = ""

    last_line = len(lines) + line_offset
    while scope_stack:
        _, sym, _ = scope_stack.pop()
        if sym is not None and sym["end_line"] < last_line:
            sym["end_line"] = last_line
    return symbols


def _outline_sfc(lines: list[str]) -> list[dict]:
    symbols: list[dict] = []
    current_tag: str | None = None
    start_ln = 1
    script_lines: list[str] = []
    script_start = 1
    for idx, line in enumerate(lines, 1):
        if current_tag is None:
            if m := _HTML_SFC_TAG_RE.match(line):
                current_tag = m.group(1).lower()
                start_ln = idx
                if current_tag == "script":
                    script_lines = []
                    script_start = idx
        else:
            if f"</{current_tag}>" in line.lower():
                symbols.append({
                    "kind": "section",
                    "name": f"<{current_tag}>",
                    "parent": None,
                    "start_line": start_ln,
                    "end_line": idx,
                })
                if current_tag == "script" and script_lines:
                    symbols.extend(_outline_brace_language(script_lines, "typescript", line_offset=script_start))
                current_tag = None
            elif current_tag == "script":
                script_lines.append(line)
    if current_tag is not None:
        symbols.append({
            "kind": "section",
            "name": f"<{current_tag}>",
            "parent": None,
            "start_line": start_ln,
            "end_line": len(lines),
        })
    return symbols


def _outline_markdown(lines: list[str]) -> list[dict]:
    symbols: list[dict] = []
    stack: list[tuple[int, dict]] = []
    in_fence = False
    fence_char = ""
    for idx, line in enumerate(lines, 1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            ch = stripped[0]
            if not in_fence:
                in_fence = True
                fence_char = ch
            elif ch == fence_char:
                in_fence = False
            continue
        if in_fence:
            continue
        if m := _MD_HEADING_RE.match(line):
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                _, prev = stack.pop()
                prev["end_line"] = max(prev["start_line"], idx - 1)
            sym = {
                "kind": f"h{level}",
                "name": title,
                "parent": stack[-1][1]["name"] if stack else None,
                "start_line": idx,
                "end_line": idx,
            }
            symbols.append(sym)
            stack.append((level, sym))
    total = len(lines)
    while stack:
        _, prev = stack.pop()
        prev["end_line"] = max(prev["start_line"], total)
    return symbols


def _outline_json(text: str, lines: list[str]) -> list[dict]:
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    symbols: list[dict] = []
    # Match keys at the shallowest indentation level inside the root object
    root_indent = None
    for idx, line in enumerate(lines, 1):
        if m := _JSON_KEY_RE.match(line):
            indent = len(m.group(1))
            key = m.group(2)
            if root_indent is None:
                root_indent = indent
            if indent == root_indent and key in parsed:
                if symbols:
                    symbols[-1]["end_line"] = max(symbols[-1]["start_line"], idx - 1)
                symbols.append({
                    "kind": "key",
                    "name": key,
                    "parent": None,
                    "start_line": idx,
                    "end_line": idx,
                })
    if symbols:
        symbols[-1]["end_line"] = max(symbols[-1]["start_line"], len(lines))
    return symbols


def _outline_yaml(lines: list[str]) -> list[dict]:
    symbols: list[dict] = []
    for idx, line in enumerate(lines, 1):
        if not line or line[0] in (" ", "\t", "#", "-"):
            continue
        if line.strip() in ("---", "..."):
            continue
        if m := _YAML_KEY_RE.match(line):
            key = m.group(1).strip().strip("'\"")
            if symbols:
                symbols[-1]["end_line"] = max(symbols[-1]["start_line"], idx - 1)
            symbols.append({
                "kind": "key",
                "name": key,
                "parent": None,
                "start_line": idx,
                "end_line": idx,
            })
    if symbols:
        symbols[-1]["end_line"] = max(symbols[-1]["start_line"], len(lines))
    return symbols


def extract_outline(path: Path, text: str, *, max_symbols: int = 120) -> tuple[str, int, list[dict], bool]:
    """Extract language, line count, symbol outline, and truncation flag from file text."""
    language = detect_language(path)
    lines = text.splitlines()
    total_lines = len(lines)
    if language == "python":
        symbols = _outline_python(text)
    elif language in ("java", "kotlin", "javascript", "typescript", "go", "rust", "csharp", "c", "cpp", "css"):
        symbols = _outline_brace_language(lines, language)
    elif language in ("vue", "svelte"):
        symbols = _outline_sfc(lines)
    elif language == "markdown":
        symbols = _outline_markdown(lines)
    elif language == "json":
        symbols = _outline_json(text, lines)
    elif language == "yaml":
        symbols = _outline_yaml(lines)
    else:
        symbols = []
    truncated = len(symbols) > max_symbols
    return language, total_lines, symbols[:max_symbols], truncated


def outline_files(projects, paths: list[str], *, max_symbols: int = 120, project=None, worktree=None) -> dict:
    """Return structural outlines for 1–12 project files without returning full file contents."""
    _, _, checkout = projects.select(project, worktree)
    results = []
    for raw in paths:
        try:
            dest = projects.path(checkout, raw)
            sha, text = read_text(dest)
            language, total_lines, symbols, truncated = extract_outline(dest, text, max_symbols=max_symbols)
            results.append({
                "requested_path": raw,
                "path": str(dest),
                "ok": True,
                "language": language,
                "total_lines": total_lines,
                "sha256": sha,
                "symbols": symbols,
                "truncated": truncated,
            })
        except (OSError, ValueError, UnicodeDecodeError, PermissionError) as exc:
            results.append({
                "requested_path": raw,
                "ok": False,
                "error": str(exc),
            })
    return {"checkout": str(checkout), "results": results}


def add_outline_tools(mcp, projects) -> None:
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def file_outline(
        paths: Annotated[list[str], Field(min_length=1, max_length=12)],
        max_symbols: Annotated[int, Field(ge=10, le=300)] = 120,
        project: str | None = None,
        worktree: str | None = None,
    ) -> dict:
        """Inspect symbol outlines (classes, interfaces, functions, methods, headings, keys with line ranges and file sha256) for 1–12 local project files without reading full contents (快速查看本机代码/文档大纲：提取类、接口、方法、标题、配置键的起止行号与 sha256，大文件先看大纲再按需 read_lines 精准读取，显著减少上下文浪费). Supports Python, Java, Kotlin, JS/TS, Vue/Svelte, Go, Rust, C/C++, C#, Markdown, JSON, YAML, CSS."""
        return await asyncio.to_thread(
            outline_files, projects, paths, max_symbols=max_symbols, project=project, worktree=worktree
        )
