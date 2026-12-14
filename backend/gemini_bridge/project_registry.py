import contextvars
from contextlib import contextmanager
import json
import os
import subprocess
import shutil
import stat
from pathlib import Path

from .files import build_path_guard
from .platform_files import open_read, validate_windows_path


AUTO_INSTRUCTION_NAMES = ("AGENTS.md", "AGENT.md")
INSTRUCTION_FILE_MAX_BYTES = 16 * 1024
INSTRUCTION_TOTAL_MAX_BYTES = 24 * 1024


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

    @staticmethod
    def _is_ordinary_non_symlink(path: Path, *, directory: bool = False) -> bool:
        try:
            info = path.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode):
            return False
        if os.name == "nt" and getattr(info, "st_file_attributes", 0) & 0x400:
            return False
        return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)

    @staticmethod
    def _read_instruction_file(checkout: Path, path: Path, max_bytes: int) -> tuple[dict, int] | None:
        try:
            fd = open_read(path)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return None
                raw = stream.read(max_bytes + 1)
        except (OSError, PermissionError, ValueError):
            return None
        if b"\x00" in raw:
            return None
        truncated = len(raw) > max_bytes
        payload = raw[:max_bytes]
        text = payload.decode("utf-8", errors="replace").removeprefix("\ufeff")
        return {
            "path": path.relative_to(checkout).as_posix(),
            "text": text,
            "truncated": truncated,
        }, len(payload)

    def _discover_instructions(self, checkout: Path, configured: list[str]) -> tuple[list[Path], list[dict]]:
        paths: list[Path] = []
        seen: set[str] = set()

        def add_path(candidate: Path) -> None:
            key = str(candidate).casefold() if os.name == "nt" else str(candidate)
            if key not in seen:
                seen.add(key)
                paths.append(candidate)

        for raw in configured:
            add_path(self.path(checkout, raw))

        for name in AUTO_INSTRUCTION_NAMES:
            raw_path = checkout / name
            if not self._is_ordinary_non_symlink(raw_path, directory=False):
                continue
            try:
                verified = self.path(checkout, name)
            except (OSError, PermissionError, ValueError):
                continue
            if self._is_ordinary_non_symlink(verified, directory=False):
                add_path(verified)

        contents: list[dict] = []
        remaining = INSTRUCTION_TOTAL_MAX_BYTES
        for item_path in paths:
            if not self._is_ordinary_non_symlink(item_path, directory=False):
                continue
            if remaining <= 0:
                contents.append({
                    "path": item_path.relative_to(checkout).as_posix(),
                    "text": "",
                    "truncated": True,
                })
                continue
            cap = min(INSTRUCTION_FILE_MAX_BYTES, remaining)
            read_result = self._read_instruction_file(checkout, item_path, cap)
            if read_result is None:
                continue
            entry, used_bytes = read_result
            contents.append(entry)
            remaining -= used_bytes
        return paths, contents

    @classmethod
    def _read_git_branch_fast(cls, repo_dir: Path) -> str:
        git_entry = repo_dir / ".git"
        try:
            marker_info = git_entry.lstat()
        except OSError:
            return "(unknown)"
        if stat.S_ISLNK(marker_info.st_mode):
            return "(unknown)"
        if os.name == "nt" and getattr(marker_info, "st_file_attributes", 0) & 0x400:
            return "(unknown)"

        head_file: Path | None = None
        if stat.S_ISDIR(marker_info.st_mode):
            head_file = git_entry / "HEAD"
        elif stat.S_ISREG(marker_info.st_mode):
            try:
                fd = open_read(git_entry)
                with os.fdopen(fd, "rb") as stream:
                    raw = stream.read(512)
                text = raw.decode("utf-8", errors="replace").strip()
                if text.startswith("gitdir:"):
                    gitdir_raw = text[7:].strip()
                    gitdir_path = Path(gitdir_raw)
                    if not gitdir_path.is_absolute():
                        gitdir_path = repo_dir / gitdir_path
                    if not gitdir_path.is_symlink():
                        head_file = gitdir_path / "HEAD"
            except (OSError, PermissionError, ValueError):
                return "(unknown)"

        if head_file is None or not cls._is_ordinary_non_symlink(head_file, directory=False):
            return "(unknown)"
        try:
            fd = open_read(head_file)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return "(unknown)"
                raw = stream.read(512)
        except (OSError, PermissionError, ValueError):
            return "(unknown)"
        head_text = raw.decode("utf-8", errors="replace").strip()
        if not head_text:
            return "(unknown)"
        if head_text.startswith("ref:"):
            ref_target = head_text[4:].strip()
            if ref_target.startswith("refs/heads/"):
                return ref_target[len("refs/heads/"):] or "(detached)"
            return "(detached)"
        return "(detached)"

    def _discover_subrepos(self, checkout: Path, limit: int = 32) -> list[dict]:
        if (checkout / ".git").exists():
            return []
        try:
            with os.scandir(checkout) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return []
        subrepos: list[dict] = []
        for entry in entries:
            if entry.name.casefold() == ".git":
                continue
            child_raw = Path(entry.path)
            if not self._is_ordinary_non_symlink(child_raw, directory=True):
                continue
            git_marker = child_raw / ".git"
            try:
                marker_info = git_marker.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(marker_info.st_mode):
                continue
            if os.name == "nt" and getattr(marker_info, "st_file_attributes", 0) & 0x400:
                continue
            try:
                child = self.path(checkout, entry.name)
            except (OSError, PermissionError, ValueError):
                continue
            branch = self._read_git_branch_fast(child)
            subrepos.append({"path": entry.name, "branch": branch})
            if len(subrepos) >= limit:
                break
        return subrepos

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
        instruction_paths, instruction_contents = self._discover_instructions(path, spec["instructions"])
        subrepos = self._discover_subrepos(path)
        return {"project": name, "registered_projects": list(self.config["projects"]),
                "checkout": str(path), "default_checkout": spec["root"], "branch": branch, "head": head,
                "changes": changes[:80], "change_count": len(changes),
                "subrepos": subrepos,
                "worktrees": [{"path": str(p), "branch": b} for p, b in list(trees.items())[:64]],
                "worktree_count": len(trees),
                "instructions": [str(p) for p in instruction_paths],
                "instruction_contents": instruction_contents,
                "tasks": {k: {"timeout_seconds": v["timeout"]} for k, v in spec["tasks"].items()},
                "path_rule": "read_lines/apply_patch use this checkout for relative paths. "
                             "Pass the same explicit worktree to each project tool; selection is not shared."}
