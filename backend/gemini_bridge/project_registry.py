import contextvars
from contextlib import contextmanager
import json
import os
import subprocess
import shutil
from pathlib import Path

from .files import build_path_guard
from .platform_files import validate_windows_path


def find_git() -> str | None:
    configured = os.environ.get("GEMINI_GIT_BIN")
    if configured:
        return shutil.which(configured)
    if os.name != "nt":
        for candidate in (Path.home() / "bin/git", Path("/usr/bin/git")):
            if candidate.is_file():
                return str(candidate)
    return shutil.which("git")


def require_git():
    binary = find_git()
    if binary is None:
        raise FileNotFoundError("Git is unavailable. Install Git or set GEMINI_GIT_BIN to its executable.")
    return binary


def git(checkout, *args):
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_TERMINAL_PROMPT": "0"}
    if os.name == "nt":
        from .windows_jobs import environment
        env = environment() | env
    kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
    return subprocess.run(
        [require_git(), "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(checkout), *args],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=12, **kwargs,
    ).stdout


def git_has_head(path):
    try:
        git(path, "rev-parse", "--verify", "HEAD")
    except subprocess.CalledProcessError:
        return False
    return True


class Projects:
    """The owner registers trusted checkouts and task commands outside the shared root."""
    def __init__(self, config, root, bridge):
        self._snapshot = contextvars.ContextVar("project_registry_snapshot", default=None)
        self._config = json.loads(Path(config).read_text(encoding="utf-8"))
        self.guard, self.protected = build_path_guard(root, bridge)

    @property
    def config(self):
        return self._snapshot.get() or self._config

    @config.setter
    def config(self, value):
        self._config = value

    @contextmanager
    def snapshot(self, *, default_project=None):
        cfg = self.config
        if default_project and default_project in cfg["projects"]:
            cfg = {**cfg, "default": default_project}
        token = self._snapshot.set(cfg)
        try:
            yield
        finally:
            self._snapshot.reset(token)

    def checkouts(self, main):
        result = {}
        if not find_git() or not (main / ".git").exists():
            return result
        for record in git(main, "worktree", "list", "--porcelain", "-z").split(b"\x00\x00"):
            parts = record.split(b"\0")
            if not parts[0].startswith(b"worktree ") or any(p.startswith(b"prunable") for p in parts):
                continue
            try:
                path = self.guard(os.fsdecode(parts[0][9:]))
            except PermissionError:
                continue
            ref = next((os.fsdecode(p[7:]).removeprefix("refs/heads/") for p in parts if p.startswith(b"branch ")), "(detached)")
            result[path] = ref
        return result

    def select(self, project=None, worktree=None, *, checkouts=None):
        name = project or self.config["default"]
        spec = self.config["projects"].get(name)
        if not spec:
            raise ValueError(f"Unknown registered project {name!r}. Choose from {list(self.config['projects'])}.")
        main = self.guard(spec["root"])
        target = main if worktree is None else self.guard(worktree)
        if target != main:
            lookup = self.checkouts if checkouts is None else checkouts
            if target not in lookup(main):
                raise ValueError("Use the absolute path of an existing linked worktree of this project.")
        if not target.is_dir():
            raise FileNotFoundError(f"Checkout is not available: {target}")
        return name, spec, target

    def file_path(self, value):
        path = Path(value).expanduser()
        if not path.is_absolute():
            _, _, checkout = self.select()
            return self.path(checkout, path)
        return self.guard(str(path))

    def path(self, checkout, value):
        if os.name == "nt":
            validate_windows_path(value)
        rel = Path(value)
        if any(part.casefold() == ".git" for part in rel.parts):
            raise PermissionError("Git metadata is not a project document.")
        p = self.guard(str(checkout / rel))
        if not p.is_relative_to(checkout) or any(part.casefold() == ".git" for part in p.relative_to(checkout).parts):
            raise PermissionError("Path must stay in the selected checkout, outside .git.")
        return p

    def describe(self, project=None, worktree=None):
        name, spec, path = self.select(project, worktree)
        if (path / ".git").exists() and find_git():
            head = git(path, "rev-parse", "--short", "HEAD").decode().strip() if git_has_head(path) else None
            branch = git(path, "branch", "--show-current").decode().strip() or "(detached)"
            entries = git(path, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal")
            changes = [os.fsdecode(entry) for entry in entries.split(b"\0") if entry]
            trees = self.checkouts(self.guard(spec["root"]))
        else:
            head, branch, changes, trees = None, None, [], {}
        return {"project": name, "registered_projects": list(self.config["projects"]),
                "checkout": str(path), "default_checkout": spec["root"], "branch": branch, "head": head,
                "changes": changes[:80], "change_count": len(changes),
                "worktrees": [{"path": str(p), "branch": b} for p, b in list(trees.items())[:64]],
                "worktree_count": len(trees),
                "instructions": [str(self.path(path, p)) for p in spec["instructions"]],
                "tasks": {k: {"timeout_seconds": v["timeout"]} for k, v in spec["tasks"].items()},
                "path_rule": "read_lines/apply_patch use this checkout for relative paths. "
                             "Pass the same explicit worktree to each project tool; selection is not shared."}
