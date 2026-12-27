"""Extended bounded read-only handlers: search, grep, git status, system info.

All handlers are confined to the project root via
project_readonly_handlers._resolve_project_path; hidden/forbidden
components, symlinks and path escapes are refused. No network, no shell:
git status uses a fixed argv with hooks/fsmonitor disabled, or reports
unavailable when git or a repository is absent.
"""
from __future__ import annotations

import fnmatch
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from .project_readonly_handlers import (
    _ALLOWED_TEXT_SUFFIXES, _FORBIDDEN, MAX_OUTPUT_CHARS,
    ReadOnlyHandlerError, _is_reparse_point, _is_secret_component,
    _json, _resolve_project_path, project_root_from_env,
)

# R8 H2: same import-time env binding as project_readonly_handlers
# (XG_PROJECT_READ_ROOT set by the executor from the service root;
# sandbox during acceptance/drill, real root otherwise). Walk
# relative paths and system_info disk usage follow this root, and
# _resolve_project_path defaults to the identical root.
PROJECT_ROOT = project_root_from_env()

MAX_SEARCH_RESULTS = 200
MAX_GREP_MATCHES = 200
MAX_SCAN_FILES = 2000
MAX_SCAN_BYTES = 256 * 1024


def _is_link_or_junction(path: Path) -> bool:
    """Symlink, Windows junction, or any reparse point (lstat-based)."""
    try:
        info = path.lstat()
    except OSError:
        return True  # unreadable entry: never descend/read it
    if _is_reparse_point(info):
        return True
    is_junction = getattr(os.path, "isjunction", None)
    return bool(is_junction and is_junction(path))


def _walk_files(base: Path):
    """Yield (relative_posix, path) for allowed files under base, bounded.

    Never descends into a symlinked/junction subdirectory (os.walk
    alone would follow a Windows junction), never yields a
    symlinked/reparse file, and skips hidden/forbidden/secret-like
    components at every level so grep/search cannot leak them.
    """
    count = 0
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        kept_dirs = []
        for dirname in sorted(dirnames):
            if dirname.startswith(".") \
                    or dirname.casefold() in _FORBIDDEN \
                    or _is_secret_component(dirname):
                continue
            if _is_link_or_junction(Path(dirpath) / dirname):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name.startswith(".") or name.casefold() in _FORBIDDEN \
                    or _is_secret_component(name):
                continue
            path = Path(dirpath) / name
            if path.suffix.lower() not in _ALLOWED_TEXT_SUFFIXES:
                continue
            if _is_link_or_junction(path) or not path.is_file():
                continue
            count += 1
            if count > MAX_SCAN_FILES:
                raise ReadOnlyHandlerError("scan file limit exceeded")
            yield path.relative_to(PROJECT_ROOT).as_posix(), path


def _validate_pattern(pattern: str) -> str:
    if not isinstance(pattern, str) or not pattern or len(pattern) > 256:
        raise ReadOnlyHandlerError("invalid search pattern")
    normalized = pattern.replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized \
            or any(part in ("..", "") for part in normalized.split("/")):
        raise ReadOnlyHandlerError("search pattern escapes the project root")
    if any(part.startswith(".") for part in normalized.split("/")):
        raise ReadOnlyHandlerError("hidden path components are not allowed")
    return normalized


def search_files(arguments: dict) -> str:
    if set(arguments) != {"pattern", "path"}:
        raise ReadOnlyHandlerError("pattern and path are required")
    pattern = _validate_pattern(arguments["pattern"])
    base = _resolve_project_path(arguments["path"])
    if not base.is_dir():
        raise ReadOnlyHandlerError("requested path is not a directory")
    matches = []
    for relative, path in _walk_files(base):
        if fnmatch.fnmatch(relative, pattern) \
                or fnmatch.fnmatch(path.name, pattern):
            matches.append({"path": relative,
                            "size_bytes": path.stat().st_size})
            if len(matches) > MAX_SEARCH_RESULTS:
                raise ReadOnlyHandlerError("search result limit exceeded")
    return _json({"pattern": pattern, "matches": matches})


def grep_files(arguments: dict) -> str:
    if set(arguments) != {"query", "path"}:
        raise ReadOnlyHandlerError("query and path are required")
    query = arguments["query"]
    if not isinstance(query, str) or not query or len(query) > 256 \
            or "\n" in query or "\x00" in query:
        raise ReadOnlyHandlerError("invalid grep query")
    base = _resolve_project_path(arguments["path"])
    if not base.is_dir():
        raise ReadOnlyHandlerError("requested path is not a directory")
    matches = []
    for relative, path in _walk_files(base):
        try:
            if _is_link_or_junction(path) \
                    or path.stat().st_size > MAX_SCAN_BYTES:
                continue
            with path.open("rb") as stream:
                raw = stream.read(MAX_SCAN_BYTES + 1)
            if len(raw) > MAX_SCAN_BYTES:
                continue
            text = raw.decode("utf-8", errors="strict")
        except (OSError, UnicodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if query in line:
                matches.append({"path": relative, "line": lineno,
                                "text": line.strip()[:200]})
                if len(matches) > MAX_GREP_MATCHES:
                    raise ReadOnlyHandlerError("grep match limit exceeded")
    return _json({"query": query, "matches": matches})


def git_status(arguments: dict) -> str:
    if set(arguments) != {"path"}:
        raise ReadOnlyHandlerError("path is required")
    base = _resolve_project_path(arguments["path"])
    if not base.is_dir():
        raise ReadOnlyHandlerError("requested path is not a directory")
    git = shutil.which("git")
    if git is None or not (base / ".git").exists():
        return _json({"available": False,
                      "reason": "git executable or repository not present",
                      "branch": None, "entries": []})
    env = {k: os.environ[k] for k in
           ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP", "HOME")
           if k in os.environ}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            [git, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=",
             "-C", str(base), "status", "--porcelain=v1", "-b"],
            capture_output=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return _json({"available": False, "reason": "git status failed",
                      "branch": None, "entries": []})
    if proc.returncode != 0:
        return _json({"available": False, "reason": "git status failed",
                      "branch": None, "entries": []})
    lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
    branch = lines[0][3:] if lines and lines[0].startswith("## ") else None
    entries = [line[:200] for line in lines[1:MAX_SEARCH_RESULTS + 1]]
    return _json({"available": True, "branch": branch, "entries": entries})


def system_info(arguments: dict) -> str:
    if set(arguments):
        raise ReadOnlyHandlerError("unsupported arguments")
    usage = shutil.disk_usage(PROJECT_ROOT)
    return _json({
        "platform": platform.system(),
        "platform_release": platform.release(),
        "machine": platform.machine(),
        "python_version": sys.version.split()[0],
        "cpu_count": os.cpu_count(),
        "project_disk_total_bytes": usage.total,
        "project_disk_free_bytes": usage.free,
    })
