#!/usr/bin/env python3
"""平台数据备份 / 恢复演练 / 数据清理 CLI（离线、零成本）。

    py tools\\backup.py create [--keep 7]     一键备份（HMAC 签名）+ 轮转
    py tools\\backup.py create --encrypt      口令加密导出（默认关）
    py tools\\backup.py list                  备份清单
    py tools\\backup.py verify <zip>          清单哈希 + 强制验签
    py tools\\backup.py drill <zip> [--to 目录]  恢复演练（不碰现网）
    py tools\\backup.py restore <zip> --force 真实恢复（先自动备份当前）
    py tools\\backup.py cleanup               清理计划（dry-run 默认）
    py tools\\backup.py cleanup --apply       执行清理

备份含 data/ 关键库 + config + skills，排除 .env/密钥/token。
签名密钥只存本机 data/.backup-signing-key.json，绝不入包；
旧版无签名备份恢复须显式 --allow-unsigned-legacy。
加密口令经环境变量 XG_BACKUP_PASSPHRASE 或交互输入，
绝不走命令行参数（会进进程列表/历史）。口令丢失不可恢复。
不启动 Listener/SCM，不发网络请求。
真实恢复前请停平台进程，避免运行中换库。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.data_backup import (  # noqa: E402
    PASSPHRASE_ENV, BackupError, apply_cleanup, create_backup,
    is_encrypted_backup, list_backups, plan_restore, restore_backup,
    restore_drill, verify_backup)


def _passphrase_for(path: Path | None, *, confirm: bool = False):
    """口令来源：环境变量优先，否则交互输入；永不回显/落盘。"""
    env_value = os.environ.get(PASSPHRASE_ENV)
    if env_value:
        return env_value
    if path is not None and not is_encrypted_backup(path):
        return None
    if not sys.stdin.isatty():
        return None
    value = getpass.getpass("备份口令：")
    if confirm and value != getpass.getpass("再次输入备份口令："):
        raise BackupError("两次口令不一致，拒绝")
    return value or None


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _safe_echo(value) -> str:
    """文件名/条目名回显净化：控制字符替换，防终端注入。"""
    return "".join(
        ch if ch.isprintable() else "�"
        for ch in str(value))[:200]


def _name_list(names) -> str:
    return ", ".join(_safe_echo(name) for name in names) or "（无）"


def _print(data, as_json: bool, text: str) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2)
          if as_json else text)


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None,
                        help="平台根目录（默认仓库根）")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command")
    create = sub.add_parser("create", help="一键备份（HMAC 签名）")
    create.add_argument("--keep", type=int, default=7)
    create.add_argument("--backup-dir", default=None)
    create.add_argument("--encrypt", action="store_true",
                        help="口令加密导出（默认关，口令经环境变量"
                             " XG_BACKUP_PASSPHRASE 或交互输入）")
    sub.add_parser("list", help="备份清单")
    verify = sub.add_parser("verify", help="清单哈希 + 强制验签")
    verify.add_argument("zip")
    verify.add_argument("--allow-unsigned-legacy",
                        action="store_true",
                        help="放行旧版无签名备份（知情确认来源后）")
    drill = sub.add_parser("drill", help="恢复演练（不碰现网）")
    drill.add_argument("zip")
    drill.add_argument("--to", default=None)
    drill.add_argument("--allow-unsigned-legacy",
                       action="store_true")
    restore = sub.add_parser("restore", help="真实恢复")
    restore.add_argument("zip")
    restore.add_argument("--force", action="store_true",
                         help="显式确认覆盖现网（先自动备份当前）")
    restore.add_argument("--confirm", default=None,
                         help="恢复确认码（先不带 --confirm 运行看清单）")
    restore.add_argument("--allow-unsigned-legacy",
                         action="store_true",
                         help="放行旧版无签名备份（知情确认来源后）")
    cleanup = sub.add_parser("cleanup", help="数据清理（dry-run 默认）")
    cleanup.add_argument("--apply", action="store_true",
                         help="真正执行（默认只出计划）")
    cleanup.add_argument("--audit-days", type=int, default=180)
    cleanup.add_argument("--alert-days", type=int, default=90)
    cleanup.add_argument("--temp-days", type=int, default=7)
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else ROOT
    command = args.command or "create"

    try:
        if command == "create":
            keep = getattr(args, "keep", 7)
            backup_dir = getattr(args, "backup_dir", None)
            encrypt = getattr(args, "encrypt", False)
            passphrase = _passphrase_for(
                None, confirm=True) if encrypt else None
            if encrypt and not passphrase:
                raise BackupError(
                    "加密导出需要口令：设置环境变量 "
                    f"{PASSPHRASE_ENV} 或交互输入")
            result = create_backup(
                root, Path(backup_dir) if backup_dir else None,
                keep=keep, encrypt=encrypt, passphrase=passphrase)
            manifest = result["manifest"]
            _print(result, args.json,
                   f"备份完成：{_safe_echo(result['path'])}\n"
                   f"文件 {manifest['file_count']} 个 / "
                   f"{manifest['total_bytes']} 字节"
                   f"（HMAC 签名 key_id={result['key_id']}，"
                   + ("口令加密，口令丢失不可恢复"
                      if result["encrypted"] else "明文保管")
                   + "，密钥未入包）"
                   + (f"；轮转删除 {result['rotated_removed']}"
                      if result["rotated_removed"] else ""))
            return 0
        if command == "list":
            folder = root / "data" / "backups"
            items = [{"name": p.name,
                      "size_bytes": p.stat().st_size,
                      "encrypted": is_encrypted_backup(p),
                      "path": str(p)} for p in list_backups(folder)]
            _print({"backups": items}, args.json,
                   "\n".join(
                       f"- {_safe_echo(i['name'])}（{i['size_bytes']} 字节"
                       + ("，口令加密" if i["encrypted"] else "")
                       + "）" for i in items)
                   or "尚无备份（py tools\\backup.py create 生成）。")
            return 0
        if command == "verify":
            result = verify_backup(
                Path(args.zip), root=root,
                passphrase=_passphrase_for(Path(args.zip)),
                allow_unsigned_legacy=args.allow_unsigned_legacy)
            _print(result, args.json,
                   ("✅ 校验通过：" if result["ok"] else "❌ 校验失败：")
                   + f"{args.zip}，文件 {len(result['files'])} 个"
                   + ("，签名已验" if result["signature_verified"]
                      else "")
                   + ("；" + "；".join(result["issues"])
                      if result["issues"] else "，清单哈希全对")
                   + ("；警告：" + "；".join(result["warnings"])
                      if result.get("warnings") else ""))
            return 0 if result["ok"] else 1
        if command == "drill":
            result = restore_drill(
                Path(args.zip),
                Path(args.to) if args.to else None,
                root=root,
                passphrase=_passphrase_for(Path(args.zip)),
                allow_unsigned_legacy=args.allow_unsigned_legacy)
            chains = result["audit_chains"]
            _print(result, args.json,
                   ("✅ 恢复演练通过：" if result["ok"]
                    else "❌ 恢复演练未通过：")
                   + f"解压到 {result['drill_dir']}（未碰现网）；"
                   f"SQLite 完整性 {len(result['integrity'])} 库 ok；"
                   f"审计链 {sum(1 for c in chains if c['ok'])}/"
                   f"{len(chains)} 完整"
                   + ("；" + "；".join(result["issues"])
                      if result["issues"] else ""))
            return 0 if result["ok"] else 1
        if command == "restore":
            passphrase = _passphrase_for(Path(args.zip))
            plan = plan_restore(
                Path(args.zip), root, passphrase=passphrase,
                allow_unsigned_legacy=args.allow_unsigned_legacy)
            if not args.confirm:
                # 预览打印 overwrite/new 全名单（R4 M10），
                # 不只报数量，确认码绑定清单摘要。
                _print(plan, args.json,
                       "恢复预览（未执行）：覆盖 "
                       f"{len(plan['overwrite'])} / 新增 "
                       f"{len(plan['new'])} / 不变 "
                       f"{len(plan['unchanged'])}\n"
                       f"覆盖文件：{_name_list(plan['overwrite'])}\n"
                       f"新增文件：{_name_list(plan['new'])}\n"
                       f"敏感文件：{_name_list(plan['sensitive'])}；"
                       + ("签名已验" if plan["signature_verified"]
                          else "无签名旧备份（已显式放行）")
                       + ("，口令加密" if plan["encrypted"] else "")
                       + "\n确认无误后加 --force --confirm "
                       f"{plan['confirm_code']} 执行。")
                return 2  # preview only; nothing restored
            result = restore_backup(
                Path(args.zip), root,
                confirm_digest=args.confirm, force=args.force,
                passphrase=passphrase,
                allow_unsigned_legacy=args.allow_unsigned_legacy)
            _print(result, args.json,
                   f"✅ 真实恢复完成：覆盖 {len(result['restored'])} "
                   f"个文件；恢复前自动备份 {result['pre_restore_backup']}")
            return 0
        if command == "cleanup":
            result = apply_cleanup(
                root, dry_run=not args.apply,
                audit_retention_days=args.audit_days,
                alert_retention_days=args.alert_days,
                temp_retention_days=args.temp_days)
            plan = result["plan"]
            mode = "执行" if args.apply else "dry-run 计划（未改动）"
            _print(result, args.json,
                   f"数据清理 {mode}：过期记忆 "
                   f"{plan['expired_memories']} 条；旧审计待归档 "
                   f"{plan['audit_rows_to_archive']}；已确认旧告警 "
                   f"{plan['acknowledged_alerts_to_delete']} 条；"
                   f"临时文件 {len(plan['temp_files'])} 个"
                   f"（{plan['temp_bytes']} 字节）"
                   + (f"；已执行 {result['applied']}" if args.apply
                      else "。执行加 --apply"))
            return 0
    except BackupError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
