"""可移植发布包导出：核心代码 zip + 校验清单（不执行安装）。

白名单打包，默认什么都不进：只有列明的目录/扩展名才入包，
``data/``（运行数据/数据库/备份/报告）、隐藏文件、符号链接、
缓存、日志、密钥类文件（.env*、私钥/证书、.local_token 等）、
含密钥值的 JSON，以及 .py/.md/.toml 等文本内命中高置信密钥
形态（长 sk-/AKIA/ghp_/私钥块/Bearer 长串/高熵赋值等）的文件
一律排除并在清单中计数，使 ``secrets_included=false`` 如实。包内附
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
import stat
import tempfile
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

# 文本内高置信密钥形态（R8 H1）：.py/.md/.toml 等此前不扫描，
# 密钥值写进源码/文档即可让 secrets_included=false 为假。
# 模式刻意收窄以免误伤真实仓库（已扫真实树 512 个入包文件）：
# 测试夹具里的短假密钥（sk- 后 <24 字符、Bearer 16 字符、
# AKIA...EXAMPLE 官方示例、无密钥体的私钥头、JWT 短签名段）
# 不命中；真实密钥（sk- 48+/sk-proj- 更长、ghp_ 36、PEM 带
# base64 密钥体、Bearer/JWT 长串）命中。残余：短于阈值的
# 真实密钥或无形态特征的低熵口令仍可能漏检，不宣称完备。
_SECRET_VALUE_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-)?[A-Za-z0-9_-]{24,}"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_"
               r"[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9-])xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(?:sk|rk)_live_[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_-])glpat-[A-Za-z0-9_-]{16,}"),
    # 私钥块：须带 base64 密钥体（裸头多为文档/夹具提及）。
    re.compile(r"-{3,}\s*BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?\s*-{3,}"
               r"[\s\S]{0,200}?[A-Za-z0-9+/]{40,}={0,2}"),
    # Bearer 长串：词前不得紧贴标识符字符（防函数名误伤）。
    re.compile(r"(?i)(?<![A-Za-z0-9_])Bearer\s*[:=]?\s*"
               r"[A-Za-z0-9._~+/=-]{24,}"),
    # JWT：签名段须足够长（夹具短签名不命中）。
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\."
               r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{32,}"),
)
# 赋值形：api_key/secret/password/token = <高熵值>。熵判据
# （大小写+数字齐全，或 >=32 字符且 distinct>=20 且含数字）
# 使真实树夹具（test-secret- 重复串等）零误报。
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret(?:[_-]?key)?|password|passwd|"
    r"access[_-]?token|auth[_-]?token|private[_-]?key)"
    r"\s*[:=]\s*[\"']?([A-Za-z0-9._~+/=-]{16,})")
# AWS 官方文档示例键不算真实密钥。
_PLACEHOLDER_MARKERS = ("EXAMPLE",)
_TEXT_SCAN_SUFFIXES = frozenset(
    {".py", ".md", ".toml", ".json", ".txt", ".cfg", ".ini",
     ".yaml", ".yml", ""})


def _text_contains_secret_value(text: str) -> bool:
    """文本是否含高置信密钥形态（见上方收窄说明）。"""
    for pattern in _SECRET_VALUE_PATTERNS:
        for match in pattern.finditer(text):
            if not any(marker in match.group(0)
                       for marker in _PLACEHOLDER_MARKERS):
                return True
    for match in _SECRET_ASSIGN_RE.finditer(text):
        value = match.group(1)
        has_digit = any(c.isdigit() for c in value)
        if not has_digit:
            continue
        if any(c.isupper() for c in value) \
                and any(c.islower() for c in value):
            return True
        if len(value) >= 32 and len(set(value)) >= 20:
            return True
    return False


def _file_contains_secret_value(path: Path) -> bool:
    """有界读入（调用方已限 MAX_FILE_BYTES）后扫描；读失败 fail-closed。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return True
    return _text_contains_secret_value(
        raw.decode("utf-8", "replace"))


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
                "secret_text_value": 0,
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
        # .py/.md/.toml 等文本内高置信密钥形态同样排除（R8 H1），
        # 不再只有 JSON 值扫描。
        if path.suffix.lower() in _TEXT_SCAN_SUFFIXES \
                and _file_contains_secret_value(path):
            excluded["secret_text_value"] += 1
            return
        files.append(path)

    for relative in _INCLUDE_FILES:
        path = root / relative
        if path.is_file():
            # .gitignore 是显式白名单文件，绕过隐藏名检查
            if relative == ".gitignore":
                if path.is_symlink():
                    excluded["hidden_or_link"] += 1
                elif _file_contains_secret_value(path):
                    excluded["secret_text_value"] += 1
                else:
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


def _is_link_or_reparse(path: Path) -> bool:
    """符号链接/junction/重解析点判定（lstat，不跟随）。"""
    try:
        info = path.lstat()
    except OSError:
        return False
    attrs = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(
        attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    """O_EXCL 唯一临时名 + replace；目标是链接/重解析点则拒绝。

    旧实现 sidecar write_text 跟随符号链接覆写目标、tmp 名可
    预测可被预置链接劫持（R8 H1）。mkstemp 以 O_EXCL 建唯一
    名文件，replace 只替换目录项本身、不跟随链接；目标为链接
    时仍 fail-closed 拒绝，不静默替换链接。
    """
    if _is_link_or_reparse(target):
        raise ReleasePackageError(
            f"refusing to write through link/reparse point: "
            f"{target.name}")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.",
        suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if _is_link_or_reparse(target):
            raise ReleasePackageError(
                f"refusing to write through link/reparse point: "
                f"{target.name}")
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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
    sidecar = resolved_out / f"{prefix}.zip.sha256"
    # sidecar/zip 目标预置链接先行拒绝，避免写完包才失败或
    # 跟随链接覆写包外文件（R8 H1）。
    for target in (zip_path, sidecar):
        if _is_link_or_reparse(target):
            raise ReleasePackageError(
                f"refusing to write through link/reparse point: "
                f"{target.name}")
    # O_EXCL 唯一临时名（mkstemp），不再用可预测 tmp 名。
    fd, tmp_name = tempfile.mkstemp(
        dir=str(resolved_out), prefix=f".{prefix}.",
        suffix=".zip.tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream, zipfile.ZipFile(
                stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, entry in zip(files, entries):
                archive.write(path, f"{prefix}/{entry['path']}")
            archive.writestr(
                f"{prefix}/{MANIFEST_NAME}",
                json.dumps(manifest, ensure_ascii=False, indent=2))
        if _is_link_or_reparse(zip_path):
            raise ReleasePackageError(
                f"refusing to write through link/reparse point: "
                f"{zip_path.name}")
        os.replace(tmp_path, zip_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    zip_sha256 = _sha256_file(zip_path)
    _atomic_write_bytes(
        sidecar, f"{zip_sha256}  {zip_path.name}\n".encode("utf-8"))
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
    """校验发布包：清单哈希逐文件核对 + 排除口径复查。只读。

    zip-bomb 防护（R8 M8）：先查 ZipInfo.file_size（单文件/
    总解压上限）再流式哈希，重复条目拒绝，清单本身亦限长
    流式读；不再 archive.read 整条目无界入内存。
    """
    zip_path = Path(zip_path)
    issues: list[str] = []
    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        return {"ok": False, "zip_path": str(zip_path),
                "issues": [f"无法打开 zip：{type(exc).__name__}"]}
    with archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if len(names) > MAX_PACKAGE_FILES + 1:
            issues.append("包内文件数超上限")
        # 重复条目：后写覆盖先写可藏匿内容，一律拒绝。
        seen_names: set[str] = set()
        for name in names:
            if name in seen_names:
                issues.append(f"重复条目：{name}")
            seen_names.add(name)
        # 解压总量上限（清单另有单文件上限，计入总量亦可）。
        total_size = sum(max(0, info.file_size) for info in infos)
        if total_size > MAX_PACKAGE_TOTAL_BYTES + MAX_FILE_BYTES:
            issues.append("包内解压总大小超上限")
        manifest_infos = [info for info in infos
                          if PurePosixPath(info.filename).name
                          == MANIFEST_NAME]
        if len(manifest_infos) != 1:
            return {"ok": False, "zip_path": str(zip_path),
                    "issues": issues + ["清单缺失或不唯一"]}
        manifest_info = manifest_infos[0]
        manifest_name = manifest_info.filename
        prefix = manifest_name[: -len(MANIFEST_NAME)].rstrip("/")
        if manifest_info.file_size > MAX_FILE_BYTES:
            return {"ok": False, "zip_path": str(zip_path),
                    "issues": issues + ["清单大小超上限"]}
        try:
            chunks = []
            read_total = 0
            with archive.open(manifest_info) as stream:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    read_total += len(chunk)
                    if read_total > MAX_FILE_BYTES:
                        raise ValueError("manifest too large")
                    chunks.append(chunk)
            manifest = json.loads(
                b"".join(chunks).decode("utf-8"))
        except (KeyError, UnicodeDecodeError, ValueError,
                zipfile.BadZipFile, RuntimeError,
                NotImplementedError):
            return {"ok": False, "zip_path": str(zip_path),
                    "issues": issues + ["清单不可解析"]}
        if not isinstance(manifest, dict):
            return {"ok": False, "zip_path": str(zip_path),
                    "issues": issues + ["清单不可解析"]}
        if manifest.get("secrets_included") is not False:
            issues.append("清单未声明 secrets_included=false")
        if manifest.get("data_included") is not False:
            issues.append("清单未声明 data_included=false")
        listed = {}
        files_field = manifest.get("files", [])
        if not isinstance(files_field, list):
            issues.append("清单 files 字段非法")
            files_field = []
        for entry in files_field:
            if isinstance(entry, dict) and isinstance(
                    entry.get("path"), str):
                if entry["path"] in listed:
                    issues.append(
                        f"清单重复登记：{entry['path']}")
                listed[entry["path"]] = entry
        seen = set()
        processed: set[str] = set()
        for info in infos:
            name = info.filename
            if name in processed:
                continue  # 重复条目已报，不重复处理
            processed.add(name)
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
            # 先查声明大小再读：超限条目不解压（zip bomb）。
            if info.file_size > MAX_FILE_BYTES:
                issues.append(f"条目大小超上限：{relative}")
                continue
            digest = hashlib.sha256()
            size = 0
            content = bytearray()
            try:
                with archive.open(info) as stream:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            break
                        digest.update(chunk)
                        content.extend(chunk)
            except (zipfile.BadZipFile, RuntimeError, OSError,
                    NotImplementedError):
                issues.append(f"条目不可读：{relative}")
                continue
            if size > MAX_FILE_BYTES:
                issues.append(f"条目大小超上限：{relative}")
                continue
            if size != entry.get("size"):
                issues.append(f"大小不符：{relative}")
            if digest.hexdigest() != entry.get("sha256"):
                issues.append(f"哈希不符：{relative}")
            # 包内文本密钥形态复查，与导出排除口径一致（H1）。
            if pure.suffix.lower() in _TEXT_SCAN_SUFFIXES and \
                    _text_contains_secret_value(
                        bytes(content).decode("utf-8", "replace")):
                issues.append(f"含密钥形态文本：{relative}")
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
