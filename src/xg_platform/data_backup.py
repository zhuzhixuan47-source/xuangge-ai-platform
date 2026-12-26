"""平台数据备份 / 恢复演练 / 数据清理（零成本、离线）。

一键备份：data/ 关键库（*.sqlite3 一致性快照、tasks.json、
paper_trading/*.json、plugin_state.json、skill_state.json）+ config/*.json +
skills/*.json + plugins/*.json + pipelines/*.json 打包 zip，
带清单（manifest.json：逐文件 sha256/大小/类型）与哈希校验，
保留最近 N 份轮转。密钥类文件（.env*、*secret*、*token*、*.key、
*.pem、credentials*、隐藏文件、符号链接、锁/WAL 侧车）硬排除，
绝不入包。SQLite 用 backup API 取一致性快照并 integrity_check；
各组件分别一致，非跨库原子事务（与 runtime_backup 同口径）。

恢复演练：校验清单哈希后解压到全新临时目录，逐库
integrity_check + 三条审计哈希链校验 + config/skills JSON 解析，
不触碰现网数据。真实恢复必须显式 force=True，且恢复前先自动
备份当前数据（pre-restore 备份），逐文件原子替换；恢复为覆盖式
（备份外现网文件不删除）。恢复前应停平台进程，避免运行中换库。

数据清理：过期记忆删除、旧审计归档导出、已确认旧告警删除、
临时文件清理。dry-run 为默认（只报告不改动）。审计行只导出
归档不删除——删除会断审计哈希链、毁掉防篡改证据。

不启动 Listener/SCM，不发网络请求，不读凭据值。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as _stat
import tempfile
import uuid
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

BACKUP_VERSION = 1
MANIFEST_NAME = "manifest.json"
BACKUP_PREFIX = "xg-backup-"
DEFAULT_KEEP = 7
MAX_KEEP = 100
MAX_BACKUP_ENTRIES = 1_000
MAX_BACKUP_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
_ALLOWED_TOP = ("data", "config", "skills", "plugins", "pipelines")

_SECRET_NAME = re.compile(
    r"(\.env($|\.)|secret|token|credential|passwd|password|"
    r"api[_-]?key|apikey|auth|bearer|session|cookie|"
    r"id_(rsa|ed25519|ecdsa)|private[_-]?key|"
    r"\.key$|\.pem$|\.p12$|\.pfx$|^\.local_token$)",
    re.IGNORECASE)
_SECRET_JSON_KEY = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|credential|"
    r"private[_-]?key|bearer)", re.IGNORECASE)


def _json_contains_secret_value(path: Path) -> bool:
    """True if a JSON file holds a non-empty secret-looking value
    (``*_env`` variable-name references and nulls are exempt)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    stack = [data]
    seen = 0
    while stack and seen < 10000:
        seen += 1
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if isinstance(key, str) and _SECRET_JSON_KEY.search(key) \
                        and not key.lower().endswith("_env") \
                        and isinstance(value, str) and value.strip():
                    return True
                stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)
    return False
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class BackupError(ValueError):
    """备份/恢复/清理的 fail-closed 错误。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_secret_name(name: str) -> bool:
    return bool(_SECRET_NAME.search(name)) or name.startswith(".")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_snapshot(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(str(source), timeout=10)) as src:
        with closing(sqlite3.connect(str(target), timeout=10)) as dst:
            src.backup(dst)
            dst.commit()
    _sqlite_integrity(target)


def _sqlite_integrity(path: Path) -> str:
    try:
        with closing(sqlite3.connect(
                f"file:{path}?mode=ro", uri=True, timeout=10)) as db:
            row = db.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error as exc:
        raise BackupError(
            f"SQLite 完整性检查失败 {path.name}: {type(exc).__name__}"
        ) from exc
    if not row or row[0] != "ok":
        raise BackupError(f"SQLite 完整性检查未通过 {path.name}")
    return "ok"


def collect_backup_sources(root: Path) -> list[tuple[Path, str, str]]:
    """(源路径, 包内 arcname, kind)；密钥/隐藏/链接/侧车一律排除。"""
    root = Path(root)
    found: list[tuple[Path, str, str]] = []

    def consider(path: Path, arcname: str, kind: str) -> None:
        if path.is_symlink() or not path.is_file():
            return
        if is_secret_name(path.name):
            return
        if kind == "json" and _json_contains_secret_value(path):
            return  # secret value inside JSON: never pack plaintext
        if path.name.endswith(_SIDECAR_SUFFIXES) or \
                path.name.endswith(".lock"):
            return
        found.append((path, arcname, kind))

    data_dir = root / "data"
    if data_dir.is_dir():
        for path in sorted(data_dir.glob("*.sqlite3")):
            consider(path, f"data/{path.name}", "sqlite")
        consider(data_dir / "tasks.json", "data/tasks.json", "json")
        consider(data_dir / "plugin_state.json",
                 "data/plugin_state.json", "json")
        consider(data_dir / "plugin_usage.json",
                 "data/plugin_usage.json", "json")
        consider(data_dir / "skill_state.json",
                 "data/skill_state.json", "json")
        paper = data_dir / "paper_trading"
        if paper.is_dir():
            for path in sorted(paper.glob("*.json")):
                consider(path, f"data/paper_trading/{path.name}", "json")
    for top in ("config", "skills", "plugins", "pipelines"):
        folder = root / top
        if folder.is_dir():
            for path in sorted(folder.glob("*.json")):
                consider(path, f"{top}/{path.name}", "json")
    return found


def list_backups(backup_dir: Path) -> list[Path]:
    """按文件名（时间戳）升序的备份 zip 列表。"""
    backup_dir = Path(backup_dir)
    if not backup_dir.is_dir():
        return []
    return sorted(
        p for p in backup_dir.glob(f"{BACKUP_PREFIX}*.zip")
        if p.is_file() and not p.is_symlink())


def _rotate(backup_dir: Path, keep: int) -> list[str]:
    backups = list_backups(backup_dir)
    removed = []
    for path in backups[:-keep] if len(backups) > keep else []:
        path.unlink()
        removed.append(path.name)
    return removed


def create_backup(root: Path, backup_dir: Path | None = None, *,
                  keep: int = DEFAULT_KEEP,
                  now: datetime | None = None) -> dict:
    """一键备份到 zip 并轮转；返回路径/清单/轮转结果。"""
    root = Path(root)
    if not root.is_dir():
        raise BackupError("平台根目录不存在")
    if type(keep) is not int or not 1 <= keep <= MAX_KEEP:
        raise BackupError(f"keep 须在 1..{MAX_KEEP}")
    backup_dir = Path(backup_dir) if backup_dir else root / "data" / "backups"
    if backup_dir.is_symlink():
        raise BackupError("备份目录不能是符号链接")
    backup_dir.mkdir(parents=True, exist_ok=True)
    moment = now or _now()
    stamp = moment.strftime("%Y%m%d-%H%M%S-%f")
    name = f"{BACKUP_PREFIX}{stamp}-{uuid.uuid4().hex[:6]}.zip"
    destination = backup_dir / name
    sources = collect_backup_sources(root)
    folded = [arcname.casefold() for _src, arcname, _kind in sources]
    if len(folded) != len(set(folded)):
        raise BackupError("备份源含大小写碰撞路径，拒绝打包")

    staging = Path(tempfile.mkdtemp(prefix=".xg-backup-", dir=backup_dir))
    try:
        entries = []
        for source, arcname, kind in sources:
            staged = staging / arcname
            staged.parent.mkdir(parents=True, exist_ok=True)
            if kind == "sqlite":
                _sqlite_snapshot(source, staged)
            else:
                shutil.copyfile(source, staged)
            entries.append({
                "arcname": arcname, "kind": kind,
                "size_bytes": staged.stat().st_size,
                "sha256": _sha256_file(staged)})
        manifest = {
            "backup_version": BACKUP_VERSION,
            "created_at": moment.isoformat(),
            "consistency": "component_consistent_not_cross_store_atomic",
            "secrets_included": False,
            "encryption": "none",
            "warning": "明文备份（含记忆/审批内容），请按明文保管",
            "files": entries,
            "file_count": len(entries),
            "total_bytes": sum(e["size_bytes"] for e in entries),
        }
        tmp_zip = staging / "backup.zip.tmp"
        with zipfile.ZipFile(tmp_zip, "w",
                             zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                MANIFEST_NAME,
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
            for entry in entries:
                archive.write(staging / entry["arcname"],
                              entry["arcname"])
        os.replace(tmp_zip, destination)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    removed = _rotate(backup_dir, int(keep))
    return {"path": str(destination), "name": name,
            "manifest": manifest, "rotated_removed": removed,
            "backup_dir": str(backup_dir), "keep": int(keep)}


def _validate_arcname(arcname: str) -> None:
    if not isinstance(arcname, str) or not arcname:
        raise BackupError(f"备份内路径不合法或属密钥类：{arcname!r}")
    pure = PurePosixPath(arcname)
    # Colon (drive/ADS), trailing dot/space (Win32 aliasing), empty or
    # dot components and control chars are all refused per component.
    bad_component = any(
        part in ("", ".", "..") or part.endswith((".", " "))
        or ":" in part
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in part)
        for part in arcname.split("/"))
    if (arcname.startswith("/") or "\\" in arcname or bad_component
            or not pure.parts or pure.parts[0] not in _ALLOWED_TOP
            or len(pure.parts) < 2 or is_secret_name(pure.name)):
        raise BackupError(f"备份内路径不合法或属密钥类：{arcname!r}")


def _is_link_or_junction(path: Path) -> bool:
    """Symlink, Windows junction, or other reparse point."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if _stat.S_ISLNK(info.st_mode):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    if attrs & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _check_parent_chain(base: Path, parts) -> None:
    """Existing ancestors under base must be real directories."""
    current = Path(base)
    for part in parts:
        current = current / part
        if _is_link_or_junction(current):
            raise BackupError(
                f"恢复父目录是符号链接/junction，拒绝：{current}")
        if current.exists() and not current.is_dir():
            raise BackupError(f"恢复父路径不是目录，拒绝：{current}")


def _check_archive_caps(archive: zipfile.ZipFile) -> None:
    """Zip-bomb guard from the central directory, before any read."""
    infos = archive.infolist()
    if len(infos) > MAX_BACKUP_ENTRIES:
        raise BackupError(
            f"备份条目数超上限（{len(infos)} > {MAX_BACKUP_ENTRIES}）")
    total = sum(info.file_size for info in infos)
    if total > MAX_BACKUP_TOTAL_BYTES:
        raise BackupError(
            f"备份总解压字节超上限（{total} > "
            f"{MAX_BACKUP_TOTAL_BYTES}）")
    names = [info.filename for info in infos]
    if len(names) != len(set(names)):
        raise BackupError("备份 zip 含重复条目")
    folded = [name.casefold() for name in names]
    if len(folded) != len(set(folded)):
        raise BackupError("备份 zip 含大小写碰撞条目")


def _read_entry_bounded(archive: zipfile.ZipFile, name: str,
                        limit: int) -> bytes:
    info = archive.getinfo(name)
    if info.file_size > limit:
        raise BackupError(f"备份条目超大小上限：{name}")
    with archive.open(info) as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise BackupError(f"备份条目超大小上限：{name}")
    return raw


def _read_manifest(archive: zipfile.ZipFile) -> dict:
    _check_archive_caps(archive)
    names = archive.namelist()
    if MANIFEST_NAME not in names:
        raise BackupError("备份缺少 manifest.json 清单")
    try:
        manifest = json.loads(
            _read_entry_bounded(
                archive, MANIFEST_NAME, MAX_MANIFEST_BYTES)
            .decode("utf-8"))
    except BackupError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError,
            RecursionError) as exc:
        raise BackupError("备份清单损坏") from exc
    if (not isinstance(manifest, dict)
            or manifest.get("backup_version") != BACKUP_VERSION
            or manifest.get("secrets_included") is not False
            or not isinstance(manifest.get("files"), list)):
        raise BackupError("备份清单版本/字段不合法")
    if len(manifest["files"]) > MAX_BACKUP_ENTRIES:
        raise BackupError("备份清单条目数超上限")
    total = 0
    for entry in manifest["files"]:
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("arcname"), str)
                or entry.get("kind") not in ("sqlite", "json")
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                or type(entry.get("size_bytes")) is not int
                or entry["size_bytes"] < 0):
            raise BackupError("备份清单文件条目不合法")
        _validate_arcname(entry["arcname"])
        total += entry["size_bytes"]
        if total > MAX_BACKUP_TOTAL_BYTES:
            raise BackupError("备份清单总字节超上限")
    listed = {e["arcname"] for e in manifest["files"]}
    if len(listed) != len(manifest["files"]):
        raise BackupError("备份清单含重复文件")
    folded = [name.casefold() for name in listed]
    if len(folded) != len(set(folded)):
        raise BackupError("备份清单含大小写碰撞文件")
    extra = set(names) - listed - {MANIFEST_NAME}
    if extra:
        raise BackupError(
            f"备份含清单外文件：{sorted(extra)[:5]}")
    missing = listed - set(names)
    if missing:
        raise BackupError(f"备份缺失清单文件：{sorted(missing)[:5]}")
    return manifest


def verify_backup(zip_path: Path) -> dict:
    """校验 zip 清单哈希/大小/密钥排除；不解压到现网。"""
    zip_path = Path(zip_path)
    issues: list[str] = []
    if zip_path.is_symlink() or not zip_path.is_file():
        return {"ok": False, "path": str(zip_path), "files": [],
                "issues": ["备份文件不存在或为符号链接"]}
    try:
        with zipfile.ZipFile(zip_path) as archive:
            # Caps first: testzip/read must never inflate a zip bomb.
            manifest = _read_manifest(archive)
            bad = archive.testzip()
            if bad:
                issues.append(f"zip CRC 损坏：{bad}")
            for entry in manifest["files"]:
                # Stream-hash: a tampered (larger) entry is reported
                # as size/sha mismatch without loading it whole; the
                # archive caps already bound total inflated bytes.
                digest = hashlib.sha256()
                size = 0
                with archive.open(entry["arcname"]) as handle:
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_BACKUP_TOTAL_BYTES:
                            raise BackupError(
                                "备份条目解压字节超上限："
                                f"{entry['arcname']}")
                        digest.update(chunk)
                if size != entry["size_bytes"]:
                    issues.append(f"{entry['arcname']} 大小不匹配")
                if digest.hexdigest() != entry["sha256"]:
                    issues.append(f"{entry['arcname']} sha256 不匹配")
    except (zipfile.BadZipFile, BackupError, OSError,
            RuntimeError) as exc:
        return {"ok": False, "path": str(zip_path), "files": [],
                "issues": [str(exc)]}
    return {"ok": not issues, "path": str(zip_path),
            "manifest": manifest, "files": manifest["files"],
            "issues": issues}


def _extract_verified(zip_path: Path, target: Path) -> dict:
    """校验后安全解压到 target（逐条目防穿越），返回清单。"""
    report = verify_backup(zip_path)
    if not report["ok"]:
        raise BackupError(
            "备份校验未通过，拒绝解压：" + "；".join(report["issues"]))
    target = Path(target)
    with zipfile.ZipFile(zip_path) as archive:
        for entry in report["manifest"]["files"]:
            _validate_arcname(entry["arcname"])
            parts = PurePosixPath(entry["arcname"]).parts
            _check_parent_chain(target, parts[:-1])
            dest = target.joinpath(*parts)
            if _is_link_or_junction(dest):
                raise BackupError(
                    f"解压目标是符号链接/junction，拒绝："
                    f"{entry['arcname']}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            _check_parent_chain(target, parts[:-1])
            raw = _read_entry_bounded(
                archive, entry["arcname"], entry["size_bytes"])
            with dest.open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
    return report["manifest"]


def _check_extracted(target: Path, manifest: dict) -> dict:
    """对解压结果逐库 integrity + 审计链 + JSON 解析校验。"""
    from .observability import verify_audit_chains
    integrity = []
    json_ok = []
    issues: list[str] = []
    for entry in manifest["files"]:
        path = target.joinpath(*PurePosixPath(entry["arcname"]).parts)
        if entry["kind"] == "sqlite":
            try:
                _sqlite_integrity(path)
                integrity.append({"arcname": entry["arcname"],
                                  "integrity": "ok"})
            except BackupError as exc:
                issues.append(str(exc))
        else:
            try:
                json.loads(path.read_text(encoding="utf-8"))
                json_ok.append(entry["arcname"])
            except (OSError, UnicodeDecodeError,
                    json.JSONDecodeError, RecursionError) as exc:
                issues.append(
                    f"{entry['arcname']} JSON 解析失败 "
                    f"{type(exc).__name__}")
    chains = verify_audit_chains(target / "data")
    for chain in chains:
        if not chain["ok"]:
            issues.append(
                f"审计链 {chain['table']} 校验失败："
                + "；".join(chain["issues"]))
    return {"integrity": integrity, "json_files": json_ok,
            "audit_chains": chains, "issues": issues}


def restore_drill(zip_path: Path,
                  target_dir: Path | None = None) -> dict:
    """恢复演练：解压到全新目录并全量校验，绝不触碰现网。"""
    if target_dir is None:
        target = Path(tempfile.mkdtemp(prefix="xg-restore-drill-"))
        # mkdtemp 已建目录；演练要求空目录即可
    else:
        target = Path(target_dir)
        if _is_link_or_junction(target):
            raise BackupError("演练目录不能是符号链接/junction")
        if target.exists() and any(target.iterdir()):
            raise BackupError("演练目录必须不存在或为空目录")
        target.mkdir(parents=True, exist_ok=True)
    manifest = _extract_verified(Path(zip_path), target)
    checks = _check_extracted(target, manifest)
    return {"ok": not checks["issues"], "drill_dir": str(target),
            "manifest": manifest, **checks}


def plan_restore(zip_path: Path, root: Path) -> dict:
    """Preview a restore: classify overwrite/new/unchanged and
    flag sensitive files; returns manifest digest for confirmation.
    A forged-but-valid zip passes hash checks (no signature), so
    this preview + digest confirmation is the informed-consent
    gate; it does not authenticate the source."""
    root = Path(root)
    verify = verify_backup(Path(zip_path))
    if not verify["ok"]:
        raise BackupError(
            "备份校验未通过：" + "；".join(verify["issues"]))
    manifest = verify["manifest"]
    digest = _sha256_bytes(json.dumps(
        manifest, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    overwrite, new, unchanged, sensitive = [], [], [], []
    for entry in manifest["files"]:
        arc = entry["arcname"]
        dest = root.joinpath(*PurePosixPath(arc).parts)
        if arc.startswith(("config/", "skills/", "plugins/",
                           "pipelines/")) or arc.endswith(".sqlite3"):
            sensitive.append(arc)
        if not dest.is_file():
            new.append(arc)
        elif _sha256_file(dest) == entry["sha256"]:
            unchanged.append(arc)
        else:
            overwrite.append(arc)
    return {"manifest_digest": digest,
            "confirm_code": digest[:12],
            "overwrite": overwrite, "new": new,
            "unchanged": unchanged, "sensitive": sensitive,
            "file_count": manifest.get("file_count")}


def restore_backup(zip_path: Path, root: Path, *,
                   force: bool = False,
                   confirm_digest: str | None = None,
                   backup_dir: Path | None = None,
                   keep: int = DEFAULT_KEEP) -> dict:
    """真实恢复：须 force=True，先自动备份当前，再逐文件原子覆盖。"""
    if not force:
        raise BackupError(
            "真实恢复须显式 force=True（CLI --force）；"
            "先做恢复演练 drill 确认备份可用")
    root = Path(root)
    if not root.is_dir():
        raise BackupError("平台根目录不存在")
    verify = verify_backup(Path(zip_path))
    if not verify["ok"]:
        raise BackupError(
            "备份校验未通过，拒绝恢复：" + "；".join(verify["issues"]))
    if confirm_digest is not None:
        plan = plan_restore(Path(zip_path), root)
        if confirm_digest not in (plan["manifest_digest"],
                                  plan["confirm_code"]):
            raise BackupError(
                "恢复确认码与备份清单不一致（预览后包可能已被换），"
                "拒绝恢复；请重新 plan 后确认")
    pre = create_backup(root, backup_dir, keep=keep)
    staging = Path(tempfile.mkdtemp(prefix=".xg-restore-", dir=root))
    try:
        manifest = _extract_verified(Path(zip_path), staging)
        checks = _check_extracted(staging, manifest)
        if checks["issues"]:
            raise BackupError(
                "恢复前校验未通过，拒绝覆盖现网："
                + "；".join(checks["issues"]))
        restored = []
        for entry in manifest["files"]:
            parts = PurePosixPath(entry["arcname"]).parts
            source = staging.joinpath(*parts)
            dest = root.joinpath(*parts)
            # Parent chain first: a symlinked/junction parent would
            # redirect the write outside the project root.
            _check_parent_chain(root, parts[:-1])
            if _is_link_or_junction(dest):
                raise BackupError(
                    f"恢复目标是符号链接/junction，拒绝："
                    f"{entry['arcname']}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            _check_parent_chain(root, parts[:-1])
            if entry["kind"] == "sqlite":
                for suffix in _SIDECAR_SUFFIXES:
                    sidecar = dest.with_name(dest.name + suffix)
                    if _is_link_or_junction(sidecar):
                        raise BackupError(
                            f"恢复目标侧车是符号链接/junction，"
                            f"拒绝：{sidecar.name}")
                    if sidecar.is_file():
                        sidecar.unlink()
            tmp = dest.with_name(f".{dest.name}.restore-{uuid.uuid4().hex[:8]}")
            shutil.copyfile(source, tmp)
            os.replace(tmp, dest)
            restored.append(entry["arcname"])
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"ok": True, "restored": restored,
            "pre_restore_backup": pre["path"],
            "manifest": manifest}


# ------------------------------------------------------------ 数据清理
_AUDIT_TABLES = {
    "tool_audit": "tool_audit.sqlite3",
    "coordination_audit": "coordination_audit.sqlite3",
    "write_audit": "approvals.sqlite3",
}
_TEMP_PATTERNS = ("*.tmp", "*.temp", "*.bak", "*~")


def _db_rows(db_path: Path, query: str, params: tuple = ()) -> list:
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(query, params).fetchall()
    except sqlite3.Error:
        return []


def _table_exists(db_path: Path, table: str) -> bool:
    rows = _db_rows(
        db_path,
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,))
    return bool(rows)


def plan_cleanup(root: Path, *, now: datetime | None = None,
                 audit_retention_days: int = 180,
                 alert_retention_days: int = 90,
                 temp_retention_days: int = 7) -> dict:
    """清理计划（只读统计）：过期记忆/旧审计/旧告警/临时文件。"""
    for name, days in (
            ("audit_retention_days", audit_retention_days),
            ("alert_retention_days", alert_retention_days),
            ("temp_retention_days", temp_retention_days)):
        if type(days) is not int or not 0 <= days <= 36_500:
            raise BackupError(
                f"{name} 须为 0..36500 的整数天数（负保留期拒绝）")
    root = Path(root)
    data_dir = root / "data"
    moment = now or _now()
    audit_cutoff = (moment - timedelta(
        days=audit_retention_days)).isoformat()
    alert_cutoff = (moment - timedelta(
        days=alert_retention_days)).isoformat()
    temp_cutoff = (moment - timedelta(
        days=temp_retention_days)).timestamp()

    expired = 0
    memory_db = data_dir / "agent_memory.sqlite3"
    if _table_exists(memory_db, "agent_memories"):
        rows = _db_rows(
            memory_db,
            "SELECT COUNT(*) AS n FROM agent_memories "
            "WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (moment.isoformat(),))
        expired = int(rows[0]["n"]) if rows else 0

    audit_old: dict[str, int] = {}
    for table, filename in _AUDIT_TABLES.items():
        db_path = data_dir / filename
        if _table_exists(db_path, table):
            rows = _db_rows(
                db_path,
                f"SELECT COUNT(*) AS n FROM {table} WHERE at < ?",
                (audit_cutoff,))
            audit_old[table] = int(rows[0]["n"]) if rows else 0

    old_alerts = 0
    state_db = data_dir / "agent_state.sqlite3"
    if _table_exists(state_db, "platform_alerts"):
        rows = _db_rows(
            state_db,
            "SELECT COUNT(*) AS n FROM platform_alerts "
            "WHERE acknowledged=1 AND ack_at IS NOT NULL AND ack_at < ?",
            (alert_cutoff,))
        old_alerts = int(rows[0]["n"]) if rows else 0

    temp_files: list[dict] = []
    if data_dir.is_dir():
        seen: set[Path] = set()
        for pattern in _TEMP_PATTERNS:
            for path in data_dir.rglob(pattern):
                if path in seen or path.is_symlink() \
                        or not path.is_file():
                    continue
                if "backups" in path.relative_to(data_dir).parts:
                    continue
                seen.add(path)
                stat = path.stat()
                if stat.st_mtime < temp_cutoff:
                    temp_files.append({
                        "path": str(path.relative_to(root)),
                        "size_bytes": stat.st_size})
        # 孤儿 SQLite 侧车：主库已不存在才算临时垃圾
        for suffix in _SIDECAR_SUFFIXES:
            for path in data_dir.glob(f"*.sqlite3{suffix}"):
                main = data_dir / path.name[: -len(suffix)]
                if not main.exists() and path.is_file() \
                        and not path.is_symlink():
                    temp_files.append({
                        "path": str(path.relative_to(root)),
                        "size_bytes": path.stat().st_size})

    return {
        "generated_at": moment.isoformat(),
        "policy": {
            "audit_retention_days": audit_retention_days,
            "alert_retention_days": alert_retention_days,
            "temp_retention_days": temp_retention_days},
        "expired_memories": expired,
        "audit_rows_to_archive": audit_old,
        "acknowledged_alerts_to_delete": old_alerts,
        "temp_files": temp_files,
        "temp_bytes": sum(f["size_bytes"] for f in temp_files),
    }


def apply_cleanup(root: Path, *, dry_run: bool = True,
                  now: datetime | None = None,
                  audit_retention_days: int = 180,
                  alert_retention_days: int = 90,
                  temp_retention_days: int = 7) -> dict:
    """执行清理；dry_run=True（默认）只出计划、零改动。

    旧审计只导出归档 JSONL（data/archive/）不删行，保哈希链。
    """
    root = Path(root)
    plan = plan_cleanup(
        root, now=now, audit_retention_days=audit_retention_days,
        alert_retention_days=alert_retention_days,
        temp_retention_days=temp_retention_days)
    result = {"dry_run": dry_run, "plan": plan, "applied": {}}
    if dry_run:
        return result
    data_dir = root / "data"
    moment = now or _now()
    applied: dict = {}

    memory_db = data_dir / "agent_memory.sqlite3"
    if plan["expired_memories"] and _table_exists(
            memory_db, "agent_memories"):
        with closing(sqlite3.connect(memory_db, timeout=10)) as db:
            cursor = db.execute(
                "DELETE FROM agent_memories WHERE expires_at IS NOT NULL "
                "AND expires_at <= ?", (moment.isoformat(),))
            db.commit()
            applied["expired_memories_deleted"] = cursor.rowcount

    total_audit = sum(plan["audit_rows_to_archive"].values())
    if total_audit:
        archive_dir = data_dir / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = moment.strftime("%Y%m%d-%H%M%S")
        archive_path = archive_dir / f"audit-archive-{stamp}.jsonl"
        cutoff = (moment - timedelta(
            days=audit_retention_days)).isoformat()
        written = 0
        with archive_path.open("x", encoding="utf-8") as handle:
            for table, filename in _AUDIT_TABLES.items():
                db_path = data_dir / filename
                if not _table_exists(db_path, table):
                    continue
                for row in _db_rows(
                        db_path,
                        f"SELECT * FROM {table} WHERE at < ? "
                        "ORDER BY at", (cutoff,)):
                    record = {"table": table, **dict(row)}
                    handle.write(json.dumps(
                        record, ensure_ascii=False, default=str) + "\n")
                    written += 1
        applied["audit_archive"] = {
            "path": str(archive_path.relative_to(root)),
            "rows": written,
            "sha256": _sha256_file(archive_path),
            "note": "审计行仅归档导出不删除，保哈希链完整"}

    state_db = data_dir / "agent_state.sqlite3"
    if plan["acknowledged_alerts_to_delete"] and _table_exists(
            state_db, "platform_alerts"):
        cutoff = (moment - timedelta(
            days=alert_retention_days)).isoformat()
        with closing(sqlite3.connect(state_db, timeout=10)) as db:
            cursor = db.execute(
                "DELETE FROM platform_alerts WHERE acknowledged=1 "
                "AND ack_at IS NOT NULL AND ack_at < ?", (cutoff,))
            db.commit()
            applied["acknowledged_alerts_deleted"] = cursor.rowcount

    removed_files = []
    for item in plan["temp_files"]:
        path = root / item["path"]
        # 复核仍在 data/ 内、非链接、仍是计划内文件
        try:
            path.resolve().relative_to(data_dir.resolve())
        except (ValueError, OSError):
            continue
        if path.is_file() and not path.is_symlink():
            path.unlink()
            removed_files.append(item["path"])
    applied["temp_files_removed"] = removed_files
    result["applied"] = applied
    return result


def collect_backups(data_dir: Path) -> dict:
    """仪表盘用：备份清单摘要，缺失/损坏降级。"""
    folder = Path(data_dir) / "backups"
    items = []
    try:
        for path in list_backups(folder):
            stat = path.stat()
            items.append({
                "name": path.name, "size_bytes": stat.st_size,
                "modified": datetime.fromtimestamp(
                    stat.st_mtime).astimezone().strftime(
                        "%Y-%m-%d %H:%M:%S")})
    except OSError as exc:
        return {"backups": [], "error": type(exc).__name__}
    items.reverse()
    return {"backups": items[:20], "total": len(items),
            "latest": items[0]["name"] if items else None}
