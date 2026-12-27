"""Bounded, project-root-only read handlers for the isolated Tool Worker.

Secret-like path components (secrets*/credentials*/token*/*.env* and
kin, security audit A) are refused for read/list and skipped by
search/grep walks, so a stray ``credentials.json`` or ``token.txt``
inside the project can never be read back through the agent tools.
Matching is per-component and case-insensitive; ordinary source/docs
names that merely mention credentials/tokens mid-name (e.g.
``credential_store.py``, ``..._TOKEN_....md``) stay readable.
"""
from __future__ import annotations

import fnmatch
import json
import os
import stat
import time
from pathlib import Path

_DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]
# R8 H2: the read root is bound by the constructing side, not
# hardcoded to the real project. The offline executor passes the
# service root (sandbox root during acceptance/drill, real root in
# normal runs) via XG_PROJECT_READ_ROOT to the worker child; the
# handler modules read it once at import. Only an existing
# directory is honoured -- anything else falls back to the real
# project root, so a stray/garbage value never widens reads.
PROJECT_READ_ROOT_ENV = "XG_PROJECT_READ_ROOT"


def project_root_from_env() -> Path:
    raw = os.environ.get(PROJECT_READ_ROOT_ENV)
    if raw:
        candidate = Path(raw)
        try:
            if candidate.is_dir():
                return candidate.resolve()
        except OSError:
            pass
    return _DEFAULT_PROJECT_ROOT


PROJECT_ROOT = project_root_from_env()
MAX_TEXT_BYTES = 256 * 1024
MAX_OUTPUT_CHARS = 64 * 1024
MAX_DIRECTORY_ENTRIES = 100
_FORBIDDEN = {".git", ".venv", "venv", "node_modules", "__pycache__", ".env", "secrets", "credentials"}
_ALLOWED_TEXT_SUFFIXES = {".txt", ".md", ".py", ".json", ".toml", ".yaml", ".yml", ".ini", ".log", ".xml", ".csv"}
# Secret-like component patterns (casefolded, trailing dot/space
# stripped for Win32 aliases). Prefix forms catch secrets.txt,
# credentials.json, token_store/, password.txt, api_key.txt...;
# suffix forms catch access_token.txt / my_secret.json; *.env*
# catches prod.env / app.env.local. Deliberately NOT "*token*" /
# "credential*": design docs and credential_store.py source are
# legitimate project reads.
_SECRET_COMPONENT_PATTERNS = (
    "secret*", "credentials*", "token*", "password*", "passwd*",
    "apikey*", "api_key*", "api-key*", "private_key*", "private-key*",
    "id_rsa*", "id_ed25519*", "id_ecdsa*",
    ".env*", "*.env", "*.env.*",
    "*_token", "*_token.*", "*-token", "*-token.*",
    "*_secret", "*_secret.*", "*-secret", "*-secret.*",
    "*_credentials", "*_credentials.*",
    "*_password", "*_password.*",
)


def _is_secret_component(name: str) -> bool:
    folded = name.rstrip(" .").casefold()
    return any(fnmatch.fnmatchcase(folded, pattern)
               for pattern in _SECRET_COMPONENT_PATTERNS)


class ReadOnlyHandlerError(ValueError):
    """Safe, non-sensitive failure for an invalid read request."""


def _is_reparse_point(info: os.stat_result) -> bool:
    attrs = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _open_binary_with_retry(path: Path, *, opener=None,
                            attempts: int = 10, delay: float = 0.3):
    """Open *path* for binary reading, retrying transient locks.

    On Windows a freshly written/synced file can be briefly held
    exclusively by antivirus scanning or a transfer process, making
    open() raise PermissionError (sharing violation) for a file that
    is otherwise a legitimate project read. Retry a bounded number
    of times; every other check (reparse point, identity, size,
    UTF-8) still runs on the opened object exactly as before, so
    this never widens what may be read.
    """
    open_fn = opener or (lambda p: p.open("rb"))
    last_error: PermissionError | None = None
    for attempt in range(max(1, attempts)):
        try:
            return open_fn(path)
        except PermissionError as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(delay)
    raise last_error  # type: ignore[misc]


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
                or part.startswith(".")
                or _is_secret_component(part)):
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
            if entry.name.startswith(".") \
                    or entry.name.casefold() in _FORBIDDEN \
                    or _is_secret_component(entry.name):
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
        with _open_binary_with_retry(path) as stream:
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
