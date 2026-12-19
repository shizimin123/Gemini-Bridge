"""Resolve validated MCP arguments against the owner's registry before touching tool data."""

import contextvars
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from .command_policy import command_prefix
from .git_tools import parse_git_read_query
from .i18n import t
from .project_edit import Edit, PatchFile, batch_paths, batch_write_data, make_edit, plan_patches, read_text, unified
from .project_registry import git

current_session = contextvars.ContextVar("bridge_current_session", default=None)

BATCH_EDIT_TOOLS = {"patch_project_files", "write_project_files"}
PROJECT_TOOLS = {
    "file_access_scope",
    "read_lines",
    "read_project_files",
    "file_outline",
    "apply_patch",
    "search_files",
    "batch_search",
    "inspect_audio",
    "delete_file",
    "run_task",
} | BATCH_EDIT_TOOLS
FILES = {
    "list_directory": "read",
    "read_file": "read",
    "read_image": "read",
    "write_file": "write",
    "create_directory": "write",
    "create_upload_url": "write",
    "create_download_url": "read",
    "create_download_urls": "read",
}
POWER = {"shutdown_pc", "suspend_pc", "power_status", "cancel_power_request"}
# This text predates i18n and is part of the persisted approval recheck.
# Keep it fixed; editable display text lives in the locale catalog.
_LEGACY_IMPACT_DETAILS = {
    "patch_project_files": "批量修改 {count} 个文件",
    "write_project_files": "批量写入 {count} 个文件",
    "create_upload_url": "签发一次上传链接；允许覆盖={overwrite}，内容由上传方提供。",
    "create_download_url": "签发一次下载链接。",
    "create_download_urls": "为每个目标签发一次下载链接。",
    "write_file": "写入 {count} 个{encoding}字符，允许覆盖={overwrite}。",
    "shutdown_pc": "将在 60 秒倒计时结束时关闭整台电脑。",
    "suspend_pc": "将在 60 秒倒计时结束时挂起整台电脑。",
    "cancel_power_request": "取消本连接的电源倒计时。",
    "power_status": "查看本连接的电源请求和整机可用状态。",
}


@dataclass
class Scope:
    project: str
    permissions: tuple
    targets: list
    impact: str
    command_prefix: str | None = None
    command_prefixes: tuple[str | None, ...] | None = None
    window_identity: tuple[int, int, int, str] | None = None
    verify_cwd: str | None = field(default=None, compare=False)
    impact_key: str | None = field(default=None, compare=False)
    impact_args: dict = field(default_factory=dict, compare=False)

    def localized_impact(self, *, lang=None, directory=None):
        if self.impact_key is None:
            return self.impact
        args = self.impact_args
        if "overwrite" in args:
            key = "approval.impact.yes" if args["overwrite"] else "approval.impact.no"
            args = dict(args, overwrite=t(key, lang=lang, directory=directory))
        return t(self.impact_key, lang=lang, directory=directory, **args)[:1800]

    def summary(self, *, lang=None, directory=None):
        paths = ", ".join(self.targets)
        impact = self.localized_impact(lang=lang, directory=directory)
        return (f"{impact} · {paths}" if paths else impact)[:2000]

    def mode(self, policy):
        modes = [
            policy.get("tasks", {}).get(p[5:], "deny")
            if p.startswith("task:")
            else policy.get("plugins", {}).get(p[7:], "deny")
            if p.startswith("plugin:")
            else policy.get(p, "deny")
            for p in self.permissions
        ]
        if "command" in self.permissions:
            command_mode = policy.get("command", "ask")
            allowed_prefixes = policy.get("commandAllowPrefixes", [])
            if command_mode == "ask":
                if self.command_prefixes is not None:
                    if self.command_prefixes and all(p is not None and p in allowed_prefixes for p in self.command_prefixes):
                        command_mode = "allow"
                elif self.command_prefix is not None and self.command_prefix in allowed_prefixes:
                    command_mode = "allow"
            modes[self.permissions.index("command")] = command_mode
        return "deny" if "deny" in modes else "ask" if "ask" in modes else "allow"


def file_stamp(path):
    try:
        s = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if os.name == "nt":
        # Match project_trash.signature: exclude st_ctime_ns on Windows to avoid NTFS metadata drift.
        return [s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns]
    return [s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def tree_stamp(folder):
    h = hashlib.sha256()

    def fail(exc):
        raise exc

    for base, dirs, names in os.walk(folder, onerror=fail):
        if os.name == "nt":
            dirs[:] = [d for d in dirs if not (Path(base) / d).lstat().st_file_attributes & 0x400]
        dirs.sort()
        for name in sorted(dirs + names):
            p = Path(base) / name
            s = p.lstat()
            h.update(os.fsencode(p))
            fields = (
                (s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns)
                if os.name == "nt"
                else (s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            )
            h.update(str(fields).encode())
    return h.hexdigest()


def batch_edit_diff(action, args, paths, signature, *, lang=None, allow_hints=False):
    names = [item["path"] for item in args["files"]]
    parts = [t("approval.diff.file_list", lang=lang, names=", ".join(names)) + "\n"]
    if action == "patch_project_files":
        files = [PatchFile(**item) for item in args["files"]]
        for plan, name in zip(plan_patches(paths, files, args["dry_run"], include_hints=allow_hints), names):
            parts.append(unified(plan.before, plan.after, name))
    else:
        for path, item, (_, stamp) in zip(paths, args["files"], signature):
            try:
                batch_write_data(item["content"])
                if stamp is not None and not item["overwrite"]:
                    raise ValueError(t("approval.diff.overwrite_required", lang=lang))
                before = read_text(path)[1] if stamp is not None else ""
                parts.append(unified(before, item["content"], item["path"]))
            except (OSError, ValueError) as exc:
                parts.append(f"{item['path']}: {exc}\n")
    diff = "".join(parts)
    marker = "\n" + t("approval.diff.truncated", lang=lang)
    return diff if len(diff) <= 4800 else diff[:4800 - len(marker)] + marker


def preview(action, args, scope, *, lang=None, allow_hints=False):
    if scope.window_identity is not None:
        return list(scope.window_identity), None
    paths = [Path(p) for p in scope.targets]
    signature = [[str(p), file_stamp(p)] for p in paths]
    if action in BATCH_EDIT_TOOLS:
        diff_text = batch_edit_diff(action, args, paths, signature, lang=lang, allow_hints=allow_hints)
        verify_cmd = args.get("verify")
        if verify_cmd and not args.get("dry_run"):
            verify_cwd = args.get("verify_cwd") or "."
            compact_verify = " ".join(str(verify_cmd).split())
            if len(compact_verify) > 300:
                compact_verify = compact_verify[:297] + "…"
            preview_line = f"\n[verify] {compact_verify} (cwd: {verify_cwd})"
            diff_text = diff_text + preview_line
        return signature, diff_text
    for p, entry in zip(paths, signature):
        if p.is_dir() and action not in POWER and action not in ("run_command", "run_commands"):
            entry.append(tree_stamp(p))
            if action.startswith("git_") and (p / ".git").is_file():
                for key in ("HEAD", "index", "config", "packed-refs", "refs"):
                    meta = Path(
                        os.fsdecode(
                            git(p, "rev-parse", "--path-format=absolute", "--git-path", key)
                        ).strip()
                    )
                    entry.append(tree_stamp(meta) if meta.is_dir() else file_stamp(meta))
    diff = None
    if action == "apply_patch":
        sha, before = read_text(paths[0])
        if sha != args["expected_sha256"]:
            if allow_hints:
                raise ValueError(t("approval.diff.stale_sha_current", lang=lang, sha256=sha))
            raise ValueError(t("approval.diff.stale_sha", lang=lang))
        diff = unified(
            before,
            make_edit(before, [Edit(**e) for e in args["edits"]], include_hints=allow_hints),
            str(paths[0]),
        )
    elif action == "write_file" and args["encoding"] == "utf8":
        if len(args["content"]) <= 96000 and (
            not paths[0].exists() or (paths[0].is_file() and paths[0].stat().st_size <= 96000)
        ):
            try:
                before = read_text(paths[0])[1] if paths[0].exists() else ""
                diff = unified(before, args["content"], str(paths[0]))
            except (UnicodeError, ValueError):
                pass
    if diff and len(diff) > 1800:
        marker = "\n" + t("approval.diff.truncated", lang=lang)
        diff = diff[:1800 - len(marker)] + marker
    return signature, diff


_REDUNDANT_GIT_LIST_FLAGS = {
    "branches": frozenset({"-a", "--all", "-v", "-vv", "--list"}),
    "remotes": frozenset({"-v", "--verbose"}),
    "tags": frozenset({"-l", "--list"}),
    "stash_list": frozenset(),
}
_GIT_LOG_VALUE_FLAGS = ("--grep", "--author", "--committer", "--since", "--after", "--until", "--before")
_GIT_LOG_INT_FLAGS = ("-n", "--max-count", "--skip")
_GIT_GREP_FLAGS = frozenset({
    "-n", "--line-number",
    "-l", "--files-with-matches", "--name-only",
    "-c", "--count",
    "-i", "--ignore-case",
    "-F", "--fixed-strings",
    "-E", "--extended-regexp",
    "-w", "--word-regexp",
    "-I", "-h", "-H",
    "--no-color", "--heading", "--break",
    "-o", "--only-matching",
})


def _valid_git_filter_value(val: str) -> bool:
    return bool(val) and len(val) <= 256 and "\0" not in val and "\r" not in val and "\n" not in val


def scoped_git(a, checkout, projects, *, directory=None):
    args = a["args"]
    paths = [checkout]
    flags, names = args, []
    if "--" in args:
        split = args.index("--")
        flags, names = args[:split], args[split + 1 :]
        for name in names:
            if not name or name[0] == ":" or any(c in name for c in "*?[") or ".." in Path(name).parts:
                raise ValueError(t("approval.scope.explicit_git_paths", directory=directory))
            paths.append(projects.path(checkout, name))

    def ref(value):
        return (
            bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*(?:[~^][0-9]*)?", value))
            and ".." not in value
        )

    def ref_range(value):
        if "..." in value:
            parts = value.split("...")
        elif ".." in value:
            parts = value.split("..")
        else:
            return False
        return len(parts) == 2 and any(parts) and all(not p or ref(p) for p in parts)

    if "action" in a:
        action = a["action"]
        if action in _REDUNDANT_GIT_LIST_FLAGS:
            allowed_list_flags = _REDUNDANT_GIT_LIST_FLAGS[action]
            bad = [x for x in flags if x not in allowed_list_flags]
            if bad:
                raise PermissionError(
                    t("approval.scope.git_inspection_args_detail", directory=directory, arg=", ".join(bad))
                )
            return ("read",), paths

        allowed = {
            "--short",
            "-b",
            "-sb",
            "-bs",
            "--branch",
            "--porcelain",
            "--porcelain=v1",
            "--porcelain=v2",
            "-u",
            "-uno",
            "-unormal",
            "-uall",
            "--untracked-files=no",
            "--untracked-files=normal",
            "--untracked-files=all",
            "--stat",
            "--shortstat",
            "--numstat",
            "--summary",
            "--name-only",
            "--name-status",
            "--cached",
            "--staged",
            "--oneline",
            "--decorate",
            "--all",
            "--graph",
            "--abbrev-ref",
            "--show-toplevel",
            "--verify",
            "--no-patch",
            "-s",
            "-v",
            "-vv",
            "--no-renames",
            "--find-renames",
            "--ignore-space-change",
            "--ignore-all-space",
            "-w",
            "--no-merges",
            "--merges",
            "--first-parent",
            "-i",
            "--regexp-ignore-case",
            "--fixed-strings",
            "-F",
            "--reverse",
            "--date=short",
            "--date=iso",
            "--date=iso-strict",
            "--date=relative",
            "--word-diff",
            "--no-color",
        }
        seen_grep_pattern = False
        grep_e_count = 0
        i = 0
        while i < len(flags):
            x = flags[i]
            if action == "log":
                if x in _GIT_LOG_INT_FLAGS:
                    if i + 1 >= len(flags) or not re.fullmatch(r"[0-9]{1,4}", flags[i + 1]):
                        bad_arg = x if i + 1 >= len(flags) else f"{x} {flags[i + 1]}"
                        raise PermissionError(
                            t("approval.scope.git_inspection_args_detail", directory=directory, arg=bad_arg)
                        )
                    i += 2
                    continue
                if re.fullmatch(r"(?:--max-count=|--skip=|-n)[0-9]{1,4}", x):
                    i += 1
                    continue
                matched_eq = False
                for key in _GIT_LOG_VALUE_FLAGS:
                    prefix = key + "="
                    if x.startswith(prefix):
                        if not _valid_git_filter_value(x[len(prefix):]):
                            raise PermissionError(
                                t("approval.scope.git_inspection_args_detail", directory=directory, arg=x)
                            )
                        matched_eq = True
                        break
                if matched_eq:
                    i += 1
                    continue
                if x in _GIT_LOG_VALUE_FLAGS:
                    if (
                        i + 1 >= len(flags)
                        or flags[i + 1].startswith("-")
                        or not _valid_git_filter_value(flags[i + 1])
                    ):
                        bad_arg = x if i + 1 >= len(flags) else f"{x} {flags[i + 1]}"
                        raise PermissionError(
                            t("approval.scope.git_inspection_args_detail", directory=directory, arg=bad_arg)
                        )
                    i += 2
                    continue

            if action in ("log", "show"):
                if x.startswith("--format=") or x.startswith("--pretty="):
                    val = x.split("=", 1)[1]
                    if not _valid_git_filter_value(val):
                        raise PermissionError(
                            t("approval.scope.git_inspection_args_detail", directory=directory, arg=x)
                        )
                    i += 1
                    continue
                if x in ("--format", "--pretty"):
                    if (
                        i + 1 >= len(flags)
                        or flags[i + 1].startswith("-")
                        or not _valid_git_filter_value(flags[i + 1])
                    ):
                        bad_arg = x if i + 1 >= len(flags) else f"{x} {flags[i + 1]}"
                        raise PermissionError(
                            t("approval.scope.git_inspection_args_detail", directory=directory, arg=bad_arg)
                        )
                    i += 2
                    continue

            if action == "grep":
                if x in _GIT_GREP_FLAGS:
                    i += 1
                    continue
                if x == "-e":
                    if (
                        grep_e_count >= 8
                        or i + 1 >= len(flags)
                        or not _valid_git_filter_value(flags[i + 1])
                    ):
                        bad_arg = x if i + 1 >= len(flags) else f"{x} {flags[i + 1]}"
                        raise PermissionError(
                            t("approval.scope.git_inspection_args_detail", directory=directory, arg=bad_arg)
                        )
                    grep_e_count += 1
                    i += 2
                    continue
                if not x.startswith("-"):
                    if not seen_grep_pattern and grep_e_count == 0 and _valid_git_filter_value(x):
                        seen_grep_pattern = True
                        i += 1
                        continue
                    if ref(x):
                        i += 1
                        continue
                raise PermissionError(t("approval.scope.git_inspection_args_detail", directory=directory, arg=x))

            if (
                x in allowed
                or re.fullmatch(r"-[1-9][0-9]{0,3}", x)
                or ref(x)
                or (action in ("log", "diff", "show") and ref_range(x))
                or (action in ("rev-parse", "log", "show", "diff") and re.fullmatch(r"--short=(?:[4-9]|[1-3][0-9]|40)", x))
            ):
                i += 1
                continue
            raise PermissionError(t("approval.scope.git_inspection_args_detail", directory=directory, arg=x))
        return ("read",), paths

    sub = a["subcommand"]
    if sub in ("push", "fetch", "pull") and args == flags:
        # A remote name is owner configuration. Never interpret a caller-supplied URL or path as a remote.
        remotes = os.fsdecode(git(checkout, "remote")).splitlines()
        delete = sub == "push" and "--delete" in args
        parts = [x for x in args if x != "--delete"] if delete else args
        if parts and (parts[0] not in remotes or not re.fullmatch(r"[A-Za-z0-9_][\w.-]*", parts[0])):
            raise PermissionError(t("approval.scope.git_remote", directory=directory))
        if len(parts) > 2 or (len(parts) == 2 and not ref(parts[1])) or (delete and len(parts) != 2):
            raise PermissionError(t("approval.scope.git_remote_branch", directory=directory))
        if sub == "push":
            return (("push", "delete") if delete else ("push",)), paths
        return (("write", "delete") if sub == "pull" else ("write",)), paths
    if sub == "commit" and len(args) == 2 and args[0] == "-m":
        return ("write",), paths
    if sub in ("add", "rm", "restore") and not flags and names:
        return (("delete",) if sub == "rm" else ("write",)), paths
    if sub == "init" and not args:
        return ("write",), paths
    if sub in ("tag", "branch") and len(args) in (1, 2) and all(ref(x) for x in args):
        return ("write",), paths
    if sub in ("tag", "branch") and len(args) == 2 and args[0] in ("-d", "-D") and ref(args[1]):
        return ("delete",), paths
    if (
        sub in ("checkout", "switch", "merge", "rebase", "cherry-pick", "reset")
        and len(args) == 1
        and ref(args[0])
    ):
        return ("write", "delete"), paths
    raw_preview = " ".join(" ".join(str(x) for x in args[:4]).split())
    arg_preview = (raw_preview[:57] + "...") if len(raw_preview) > 60 else (raw_preview or "(no args)")
    raise PermissionError(
        t("approval.scope.git_unsupported_detail", directory=directory, subcommand=sub, args=arg_preview)
    )


class Resolver:
    def __init__(self, projects, store, plugin_tools):
        self.projects, self.store, self.plugin_tools = projects, store, plugin_tools

    def project_roots(self, checkouts):
        result = {}
        for project, spec in self.projects.config["projects"].items():
            root = self.projects.guard(spec["root"])
            roots = {root}
            if root.is_dir() and (root / ".git").exists():
                roots.update(checkouts(root))
            result[project] = roots
        return result

    def owner(self, path, project_roots=None):
        if project_roots is None:
            project_roots = self.project_roots(self.projects.checkouts)
        matches = set()
        for project, roots in project_roots.items():
            for checkout in roots:
                if path.is_relative_to(checkout):
                    self.projects.path(checkout, str(path))
                    matches.add(project)
                elif checkout.is_relative_to(path) and not any(path.is_relative_to(r) for r in roots):
                    raise PermissionError(t("approval.scope.contains_checkout", directory=self.store.directory))
        if len(matches) != 1:
            raise PermissionError(t("approval.scope.must_be_registered", directory=self.store.directory))
        return matches.pop()

    def handle(self, cid, kind, key, *, session=None):
        sess = session if session is not None else current_session.get()
        with self.store.read_tx() as db:
            row = db.execute(
                "SELECT * FROM handles WHERE id=? AND kind=?", (key, kind)
            ).fetchone()
            allowed = False
            if row:
                if row["cid"] == cid:
                    allowed = True
                elif (
                    isinstance(sess, dict)
                    and sess.get("token")
                    and row["session_token"] == sess["token"]
                    and self.store.is_gemini_sibling(
                        db, cid, row["cid"], instance=self.store.note_instance or None
                    )
                    and self.store.resolve_chat_session(db, cid, sess["token"]) is not None
                ):
                    allowed = True
        if not row or not allowed:
            raise PermissionError(t("approval.scope.unknown_handle", directory=self.store.directory))
        return row

    def resolve(self, cid, action, a):
        if action in self.plugin_tools:
            return self.plugin_tools[action].resolve(self, cid, action, a)
        # This cache belongs to one resolution. The execution recheck calls resolve again.
        checkouts = cache(self.projects.checkouts)
        project_roots = None
        project = None
        rights = ("read",)
        detail = ""
        impact_args = {}
        if action in PROJECT_TOOLS:
            if a.get("project") and a["project"] not in self.projects.config["projects"]:
                raise PermissionError(t("approval.scope.unknown_project", directory=self.store.directory))
            project, spec, checkout = self.projects.select(
                a.get("project"), a.get("worktree"), checkouts=checkouts
            )
            if action in BATCH_EDIT_TOOLS:
                paths = batch_paths(self.projects, checkout, (item["path"] for item in a["files"]))
            elif action == "read_project_files":
                paths = [self.projects.path(checkout, item["path"]) for item in a["files"]]
            elif action == "file_outline":
                paths = [self.projects.path(checkout, p) for p in a["paths"]]
            elif action == "batch_search":
                paths = []
                for item in a["queries"]:
                    target_path = self.projects.path(checkout, item.get("under", "."))
                    if item.get("mode") == "git":
                        git_action, git_args = parse_git_read_query(item["query"], item.get("args"))
                        _, git_paths = scoped_git(
                            {"action": git_action, "args": git_args},
                            target_path,
                            self.projects,
                            directory=self.store.directory,
                        )
                        paths.extend(git_paths)
                    else:
                        paths.append(target_path)
            else:
                paths = [self.projects.path(checkout, a.get("path", a.get("under", ".")))]
            if action == "run_task":
                if a["task"] not in spec["tasks"]:
                    raise PermissionError(t("approval.scope.unknown_task", directory=self.store.directory))
                rights = ("task:" + a["task"],)
                detail = " ".join(spec["tasks"][a["task"]]["argv"])
                impact_args = {"command": detail}
            elif action in ("apply_patch", "patch_project_files"):
                rights = ("read",) if a["dry_run"] else ("read", "write")
                if action == "patch_project_files":
                    impact_args = {"count": len(paths)}
            elif action == "write_project_files":
                rights = ("write",)
                impact_args = {"count": len(paths)}
            elif action == "delete_file":
                rights = ("read",) if a["mode"] == "preview" else ("delete",)
                detail = a["mode"]
            verify_cmd_prefix = None
            verify_cwd_abs = None
            impact_action_key = None
            if action in BATCH_EDIT_TOOLS and a.get("verify") and not a.get("dry_run"):
                verify_cmd = a["verify"]
                if not isinstance(verify_cmd, str) or not verify_cmd.strip() or "\0" in verify_cmd:
                    raise ValueError("Provide a non-empty verify command without NUL characters.")
                if project_roots is None:
                    project_roots = self.project_roots(checkouts)
                verify_dir = self.projects.path(checkout, a.get("verify_cwd", "."))
                if not verify_dir.is_dir() or self.owner(verify_dir, project_roots) != project:
                    raise PermissionError("Verify working directory must belong to the registered project.")
                rights = (*rights, "command")
                verify_cmd_prefix = command_prefix(verify_cmd)
                verify_cwd_abs = str(verify_dir)
                compact_verify = " ".join(verify_cmd.split())
                impact_args = {**impact_args, "command": compact_verify[:120]}
                impact_action_key = f"approval.impact.{action}_verify"
        elif action in FILES or action == "move_file":
            values = (
                a["paths"]
                if action == "create_download_urls"
                else ([a["source"], a["destination"]] if action == "move_file" else [a["path"]])
            )
            paths = [self.projects.file_path(v) for v in values]
            rights = ("write", "delete") if action == "move_file" else (FILES[action],)
            if action == "create_upload_url":
                impact_args = {"overwrite": a.get("overwrite", False)}
            elif action == "write_file":
                impact_args = {"count": len(a["content"]), "encoding": a["encoding"], "overwrite": a["overwrite"]}
        elif action in ("git_read", "git_exec"):
            checkout = self.projects.file_path(a["repo_path"])
            project_roots = self.project_roots(checkouts)
            project = self.owner(checkout, project_roots)
            nested_repo = (
                checkout.is_dir()
                and (checkout / ".git").exists()
                and not (checkout / ".git").is_symlink()
            )
            if not nested_repo:
                self.projects.select(project, str(checkout), checkouts=checkouts)
            rights, paths = scoped_git(a, checkout, self.projects, directory=self.store.directory)
            detail = json.dumps([a.get("action", a.get("subcommand")), *a["args"]], ensure_ascii=False)
            impact_args = {"args": detail}
        elif action in ("task_status", "cancel_task"):
            row = self.handle(cid, "task", a["job_id"])
            project, rights, paths = row["project"], (row["permission"],), [Path(row["target"])]
            detail = a["job_id"]
            impact_args = {"job_id": detail}
        elif action in POWER:
            project, _, checkout = self.projects.select(a.get("project"))
            paths, rights = [checkout], ("power",)
        else:
            raise PermissionError(t("approval.scope.no_grant", directory=self.store.directory))
        if project_roots is None:
            project_roots = self.project_roots(checkouts)
        if action in _LEGACY_IMPACT_DETAILS:
            detail = _LEGACY_IMPACT_DETAILS[action].format(**impact_args)
        display_action = f"delete_file.{detail}" if action == "delete_file" else action
        return self.target_scope(
            project, rights, paths, action, detail, project_roots=project_roots,
            impact_key=(impact_action_key if action in PROJECT_TOOLS and impact_action_key else f"approval.impact.{display_action}"),
            impact_args=impact_args,
            command_prefix=(verify_cmd_prefix if action in PROJECT_TOOLS else None),
            verify_cwd=(verify_cwd_abs if action in PROJECT_TOOLS else None),
        )

    def target_scope(self, project, rights, paths, action, detail="", *, project_roots=None,
                     impact_key=None, impact_args=None, command_prefix=None, verify_cwd=None):
        if project_roots is None:
            project_roots = self.project_roots(self.projects.checkouts)
        owners = {self.owner(p, project_roots) for p in paths}
        if len(owners) != 1 or (project and project not in owners):
            raise PermissionError(t("approval.scope.same_project", directory=self.store.directory))
        return Scope(
            owners.pop(), rights, [str(p) for p in paths], (action + " " + detail).strip()[:1800],
            command_prefix=command_prefix,
            verify_cwd=verify_cwd,
            impact_key=impact_key, impact_args=impact_args or {},
        )
