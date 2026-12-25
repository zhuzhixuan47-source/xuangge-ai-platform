"""Bounded, project-root-only read handlers for the isolated Tool Worker."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAX_TEXT_BYTES = 256 * 1024
MAX_OUTPUT_CHARS = 64 * 1024
MAX_DIRECTORY_ENTRIES = 100
_FORBIDDEN = {".git", ".venv", "venv", "node_modules", "__pycache__", ".env", "secrets", "credentials"}
_ALLOWED_TEXT_SUFFIXES = {".txt", ".md", ".py", ".json", ".toml", ".yaml", ".yml", ".ini", ".log", ".xml", ".csv"}


class ReadOnlyHandlerError(ValueError):
    """Safe, non-sensitive failure for an invalid read request."""


def _is_reparse_point(info: os.stat_result) -> bool:
    attrs = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _resolve_project_path(relative_path: str, *, root: Path | None = None) -> Path:
    if not isinstance(relative_path, str) or "\\x00" in relative_path:
        raise ReadOnlyHandlerError("invalid relative path")
    if len(relative_path) > 512 or relative_path.startswith(("/", "\\")) or ":" in relative_path:
        raise ReadOnlyHandlerError("absolute or oversized path is not allowed")
    normalized = relative_path.replace("\\", "/")
    parts = [] if normalized in ("", ".") else normalized.split("/")
    for part in parts:
        # Win32 strips trailing dots/spaces during path resolution. Reject these
        # aliases before checking the denylist so e.g. "secrets." cannot alias
        # the protected "secrets" directory.
        if (part in ("", ".", "..") or part.endswith((".", " "))
                or part.rstrip(" .").casefold() in _FORBIDDEN
                or part.startswith(".")):
            raise ReadOnlyHandlerError("path component is not allowed")
    root = PROJECT_ROOT if root is None else root
    base = root.resolve(strict=True)
    current = base
    for part in parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            raise ReadOnlyHandlerError("requested path does not exist") from None
        if _is_reparse_point(info):
            raise ReadOnlyHandlerError("reparse points and symbolic links are not allowed")
    try:
        current.resolve(strict=True).relative_to(base)
    except (OSError, ValueError):
        raise ReadOnlyHandlerError("path escapes the trusted project root") from None
    return current


def _json(value: object) -> str:
    output = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(output) > MAX_OUTPUT_CHARS:
        raise ReadOnlyHandlerError("result exceeds output limit")
    return output


def list_directory(arguments: dict) -> str:
    if set(arguments) - {"path"}:
        raise ReadOnlyHandlerError("unsupported arguments")
    relative_path = arguments.get("path", "")
    if relative_path == ".":
        relative_path = ""
    path = _resolve_project_path(relative_path)
    if not path.is_dir():
        raise ReadOnlyHandlerError("requested path is not a directory")
    entries = []
    with os.scandir(path) as scan:
        for entry in scan:
            if len(entries) >= MAX_DIRECTORY_ENTRIES:
                raise ReadOnlyHandlerError("directory entry limit exceeded")
            if entry.name.startswith(".") or entry.name.casefold() in _FORBIDDEN:
                continue
            item = _resolve_project_path("/".join(filter(None, [relative_path, entry.name])), root=PROJECT_ROOT)
            is_dir = item.is_dir()
            if not is_dir and item.suffix.lower() not in _ALLOWED_TEXT_SUFFIXES:
                continue
            entries.append({"name": entry.name, "type": "directory" if is_dir else "file",
                            "size_bytes": None if is_dir else item.stat().st_size})
    entries.sort(key=lambda item: (item["type"] != "directory", item["name"].casefold()))
    return _json({"path": relative_path, "entries": entries})


def _read_file(relative_path: str, *, test_result: bool) -> str:
    path = _resolve_project_path(relative_path)
    if not path.is_file() or path.suffix.lower() not in _ALLOWED_TEXT_SUFFIXES:
        raise ReadOnlyHandlerError("requested file type is not allowed")
    if test_result:
        parts = [part.casefold() for part in Path(relative_path.replace("\\", "/")).parts]
        if not any(parts[i:i+2] == ["artifacts", "test-results"] for i in range(max(0, len(parts)-1))):
            if not (parts and parts[0] == "test-results"):
                raise ReadOnlyHandlerError("file is outside the test-results area")

    # Revalidate the opened object and bound the read itself. A pre-open stat
    # alone is insufficient because a concurrently replaced/growing file could
    # otherwise bypass the byte limit between stat() and read_text().
    try:
        before_open = path.lstat()
        if _is_reparse_point(before_open):
            raise ReadOnlyHandlerError("reparse points and symbolic links are not allowed")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if _is_reparse_point(opened) or not stat.S_ISREG(opened.st_mode):
                raise ReadOnlyHandlerError("requested file is not a regular file")
            before_identity = (before_open.st_dev, before_open.st_ino)
            opened_identity = (opened.st_dev, opened.st_ino)
            if all(before_identity) and before_identity != opened_identity:
                raise ReadOnlyHandlerError("file changed during safe-open validation")
            if opened.st_size > MAX_TEXT_BYTES:
                raise ReadOnlyHandlerError("file exceeds read limit")
            raw = stream.read(MAX_TEXT_BYTES + 1)
            if len(raw) > MAX_TEXT_BYTES:
                raise ReadOnlyHandlerError("file exceeds read limit")
        content = raw.decode("utf-8")
    except ReadOnlyHandlerError:
        raise
    except (UnicodeError, OSError):
        raise ReadOnlyHandlerError("file is not readable UTF-8 text") from None
    if len(content) > MAX_OUTPUT_CHARS - 256:
        raise ReadOnlyHandlerError("file exceeds output limit")
    return _json({"path": relative_path, "size_bytes": len(raw), "content": content})


def read_text(arguments: dict) -> str:
    if set(arguments) != {"path"}:
        raise ReadOnlyHandlerError("path is required")
    return _read_file(arguments["path"], test_result=False)


def read_test_result(arguments: dict) -> str:
    if set(arguments) != {"path"}:
        raise ReadOnlyHandlerError("path is required")
    return _read_file(arguments["path"], test_result=True)
