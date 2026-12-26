"""可移植发布包导出：核心代码 zip + 校验清单（不执行安装）。

白名单打包，默认什么都不进：只有列明的目录/扩展名才入包，
``data/``（运行数据/数据库/备份/报告）、隐藏文件、符号链接、
缓存、日志、密钥类文件（.env*、私钥/证书、.local_token 等）
与含密钥值的 JSON 一律排除并在清单中计数。包内附
``RELEASE_MANIFEST.json``（逐文件 sha256+大小、版本、排除统计、
``secrets_included=false``/``data_included=false``），
``verify_package`` 可独立校验完整性与排除口径。

只生成文件到 ``data/releases/``（或 data/ 下指定目录），
不安装、不解压到系统、不启动 Listener/SCM、不发网络请求。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from . import __version__
from .data_backup import _json_contains_secret_value

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_NAME = "RELEASE_MANIFEST.json"
MAX_PACKAGE_FILES = 5000
MAX_PACKAGE_TOTAL_BYTES = 256 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024

# 白名单：(相对目录, 允许扩展名, 是否递归)
_INCLUDE_DIRS: tuple[tuple[str, frozenset[str], bool], ...] = (
    ("src", frozenset({".py"}), True),
    ("tools", frozenset({".py"}), True),
    ("tests", frozenset({".py"}), True),
    ("config", frozenset({".json"}), False),
    ("skills", frozenset({".json"}), False),
    ("plugins", frozenset({".json"}), False),
    ("pipelines", frozenset({".json"}), False),
    ("docs", frozenset({".md"}), False),
)
_INCLUDE_FILES = ("README.md", "CHANGELOG.md", "pyproject.toml",
                  ".gitignore")

# 强模式：真正的密钥载体，任何扩展名都拦。
_SECRET_FILE_STRONG = re.compile(
    r"(^\.env($|\.)|^\.local_token$|^id_(rsa|ed25519|ecdsa)($|\.)|"
    r"\.(key|pem|p12|pfx|keystore)$)",
    re.IGNORECASE)
# 弱模式：文件名带 secret/password/credential 等词。源码与文档
# （credential_store.py、CREDENTIAL_STORE_DESIGN.md）是正常文件，
# 只对配置/文本类扩展名生效，避免误伤核心代码与设计文档。
_SECRET_FILE_WEAK = re.compile(
    r"(^|[_.\-])(secret|secrets|passwd|password|credentials?)"
    r"([_.\-]|$)",
    re.IGNORECASE)
_WEAK_SUFFIXES = frozenset(
    {".json", ".txt", ".cfg", ".ini", ".yaml", ".yml", ".toml", ""})
_EXCLUDED_DIRS = frozenset({
    "data", "__pycache__", ".git", ".venv", "backups",
    "audit_inputs", "node_modules"})


class ReleasePackageError(ValueError):
    """打包/校验的 fail-closed 错误。"""


def package_name(version: str | None = None) -> str:
    return f"xuangge-ai-platform-{version or __version__}"


def _is_secret_file(name: str) -> bool:
    if _SECRET_FILE_STRONG.search(name):
        return True
    suffix = Path(name).suffix.lower()
    return suffix in _WEAK_SUFFIXES and bool(
        _SECRET_FILE_WEAK.search(name))


def _collect(root: Path) -> tuple[list[Path], dict[str, int]]:
    """按白名单收集入包文件；返回 (文件列表, 排除计数)。"""
    excluded = {"secret_file": 0, "secret_json_value": 0,
                "hidden_or_link": 0, "oversized": 0}
    files: list[Path] = []

    def consider(path: Path) -> None:
        if path.is_symlink() or any(
                part.startswith(".") and part not in (".", "..")
                for part in path.relative_to(root).parts):
            excluded["hidden_or_link"] += 1
            return
        if _is_secret_file(path.name):
            excluded["secret_file"] += 1
            return
        if path.suffix.lower() == ".json" \
                and _json_contains_secret_value(path):
            excluded["secret_json_value"] += 1
            return
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                excluded["oversized"] += 1
                return
        except OSError:
            excluded["hidden_or_link"] += 1
            return
        files.append(path)

    for relative in _INCLUDE_FILES:
        path = root / relative
        if path.is_file():
            # .gitignore 是显式白名单文件，绕过隐藏名检查
            if relative == ".gitignore":
                if not path.is_symlink():
                    files.append(path)
            else:
                consider(path)
    for relative, suffixes, recursive in _INCLUDE_DIRS:
        directory = root / relative
        if not directory.is_dir():
            continue
        candidates = directory.rglob("*") if recursive \
            else directory.glob("*")
        for path in sorted(candidates):
            if not path.is_file() and not path.is_symlink():
                continue
            rel_parts = path.relative_to(root).parts
            if any(part in _EXCLUDED_DIRS for part in rel_parts):
                continue
            # 密钥文件即使扩展名不在白名单也计数，让清单如实反映
            # 「发现并排除了多少密钥文件」，而不是静默跳过。
            if _is_secret_file(path.name):
                excluded["secret_file"] += 1
                continue
            if path.suffix.lower() not in suffixes:
                continue
            consider(path)
    files = sorted(set(files),
                   key=lambda p: p.relative_to(root).as_posix())
    if len(files) > MAX_PACKAGE_FILES:
        raise ReleasePackageError(
            f"package file count exceeds {MAX_PACKAGE_FILES}")
    total = sum(p.stat().st_size for p in files)
    if total > MAX_PACKAGE_TOTAL_BYTES:
        raise ReleasePackageError("package total size exceeds limit")
    return files, excluded


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export_package(root: Path | None = None,
                   output_dir: Path | None = None,
                   *, version: str | None = None) -> dict:
    """导出可移植 zip 到 data/releases/（原子写），返回清单摘要。

    输出目录必须位于 ``<root>/data/`` 内，防止误写项目外/覆盖源码。
    """
    root = Path(root) if root else ROOT
    version = version or __version__
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+([\-+][0-9A-Za-z.\-]+)?",
                        version):
        raise ReleasePackageError(f"invalid version: {version!r}")
    data_dir = (root / "data").resolve()
    output_dir = Path(output_dir) if output_dir \
        else root / "data" / "releases"
    resolved_out = output_dir.resolve()
    if resolved_out != data_dir and data_dir not in resolved_out.parents:
        raise ReleasePackageError(
            "output dir must be inside <root>/data/")
    files, excluded = _collect(root)
    if not files:
        raise ReleasePackageError("no files collected for package")
    prefix = package_name(version)
    entries = []
    for path in files:
        relative = path.relative_to(root).as_posix()
        entries.append({
            "path": relative,
            "sha256": _sha256_file(path),
            "size": path.stat().st_size,
        })
    manifest = {
        "name": "轩哥AI智能体平台",
        "version": version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "file_count": len(entries),
        "total_bytes": sum(e["size"] for e in entries),
        "secrets_included": False,
        "data_included": False,
        "excluded": excluded,
        "files": entries,
        "notes": ("可移植核心包：解压后 py tools\\quickstart.py 体检，"
                  "py tools\\doctor.py 自检；不含运行数据与任何密钥，"
                  "真实模型/交易/生产服务仍须 Cameron 单独批准。"),
    }
    resolved_out.mkdir(parents=True, exist_ok=True)
    zip_path = resolved_out / f"{prefix}.zip"
    tmp_path = resolved_out / f".{prefix}.zip.tmp"
    try:
        with zipfile.ZipFile(tmp_path, "w",
                             zipfile.ZIP_DEFLATED) as archive:
            for path, entry in zip(files, entries):
                archive.write(path, f"{prefix}/{entry['path']}")
            archive.writestr(
                f"{prefix}/{MANIFEST_NAME}",
                json.dumps(manifest, ensure_ascii=False, indent=2))
        os.replace(tmp_path, zip_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    zip_sha256 = _sha256_file(zip_path)
    sidecar = resolved_out / f"{prefix}.zip.sha256"
    sidecar.write_text(f"{zip_sha256}  {zip_path.name}\n",
                       encoding="utf-8")
    return {
        "zip_path": str(zip_path),
        "zip_sha256": zip_sha256,
        "sidecar_path": str(sidecar),
        "version": version,
        "file_count": manifest["file_count"],
        "total_bytes": manifest["total_bytes"],
        "zip_bytes": zip_path.stat().st_size,
        "excluded": excluded,
        "secrets_included": False,
        "data_included": False,
    }


def verify_package(zip_path: Path) -> dict:
    """校验发布包：清单哈希逐文件核对 + 排除口径复查。只读。"""
    zip_path = Path(zip_path)
    issues: list[str] = []
    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        return {"ok": False, "zip_path": str(zip_path),
                "issues": [f"无法打开 zip：{type(exc).__name__}"]}
    with archive:
        names = archive.namelist()
        if len(names) > MAX_PACKAGE_FILES + 1:
            issues.append("包内文件数超上限")
        manifest_names = [n for n in names
                          if PurePosixPath(n).name == MANIFEST_NAME]
        if len(manifest_names) != 1:
            return {"ok": False, "zip_path": str(zip_path),
                    "issues": issues + ["清单缺失或不唯一"]}
        manifest_name = manifest_names[0]
        prefix = manifest_name[: -len(MANIFEST_NAME)].rstrip("/")
        try:
            manifest = json.loads(
                archive.read(manifest_name).decode("utf-8"))
        except (KeyError, UnicodeDecodeError, ValueError):
            return {"ok": False, "zip_path": str(zip_path),
                    "issues": issues + ["清单不可解析"]}
        if manifest.get("secrets_included") is not False:
            issues.append("清单未声明 secrets_included=false")
        if manifest.get("data_included") is not False:
            issues.append("清单未声明 data_included=false")
        listed = {}
        for entry in manifest.get("files", []):
            if isinstance(entry, dict) and isinstance(
                    entry.get("path"), str):
                listed[entry["path"]] = entry
        seen = set()
        for name in names:
            pure = PurePosixPath(name)
            if name.endswith("/"):
                continue
            if pure.is_absolute() or ".." in pure.parts \
                    or "\\" in name:
                issues.append(f"非法路径：{name}")
                continue
            if not name.startswith(prefix + "/"):
                issues.append(f"包外条目：{name}")
                continue
            relative = name[len(prefix) + 1:]
            if relative == MANIFEST_NAME:
                continue
            seen.add(relative)
            if relative.split("/")[0] == "data":
                issues.append(f"含运行数据：{relative}")
            if _is_secret_file(pure.name) or (
                    pure.name.startswith(".")
                    and pure.name != ".gitignore"):
                issues.append(f"含密钥/隐藏文件：{relative}")
            entry = listed.get(relative)
            if entry is None:
                issues.append(f"清单未登记：{relative}")
                continue
            raw = archive.read(name)
            if len(raw) != entry.get("size"):
                issues.append(f"大小不符：{relative}")
            if hashlib.sha256(raw).hexdigest() != entry.get("sha256"):
                issues.append(f"哈希不符：{relative}")
        for relative in listed:
            if relative not in seen:
                issues.append(f"清单登记但包内缺失：{relative}")
    return {
        "ok": not issues,
        "zip_path": str(zip_path),
        "version": manifest.get("version"),
        "file_count": len(seen),
        "issues": issues,
    }
