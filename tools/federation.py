#!/usr/bin/env python3
"""协作网络（联邦）骨架 CLI（离线、零成本、默认不信任）。

用法（仓库根目录）：
  py tools\\federation.py status [--json]
  py tools\\federation.py identity [--init] [--name 名称] [--json]
  py tools\\federation.py advertise [--json]
  py tools\\federation.py delegate --to xg-... --task "巡检" \\
      --accept src --capability project.read [--json]
  py tools\\federation.py share-check --to xg-... \\
      --namespace shared [--json]

不启动网络服务、不发请求：identity 在 data/federation/ 生成本机
身份（密钥只存本机、0600 落盘，切勿外发）；advertise/delegate
只生成本地签名清单/信封 JSON；外部实例默认不信任，记忆默认
不共享。HMAC 无法核验对端签名，委托受理永不 acceptable，
一律 needs_confirmation 人工确认（fail-closed）。委托/共享等
决策写入 federation_audit 哈希链+DB 外检查点锚点留痕
（audit-list/audit-verify 查看与校验，任务原文/记忆内容/密钥
永不入链）。status/audit-list/audit-verify 真只读，不建库；
identity 初始化先审计后落盘，已有身份无审计行时补记。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.federation import (  # noqa: E402
    FEDERATION_AUDIT_DB, FederationAuditLog, FederationError,
    MemorySharePolicy, build_capability_advertisement,
    build_delegation_envelope, create_identity, federation_status,
    load_identity, save_identity)

DEFAULT_DATA_DIR = ROOT / "data"


def _identity_path(data_dir: Path) -> Path:
    return data_dir / "federation" / "identity.json"


def _audit(data_dir: Path) -> FederationAuditLog:
    return FederationAuditLog.for_data_dir(data_dir)


def _record(data_dir: Path, event: str, **kwargs) -> None:
    """决策留痕；审计写入失败 fail-closed（不静默放行）。"""
    try:
        _audit(data_dir).record(event, **kwargs)
    except Exception as exc:
        raise FederationError(
            f"联邦审计链写入失败（{type(exc).__name__}），"
            "决策未执行") from exc


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _load_or_none(data_dir: Path):
    path = _identity_path(data_dir)
    # 链接（含断链）也走 load_identity 拒绝，不静默当未初始化。
    if path.is_symlink() or path.exists():
        return load_identity(path)
    return None


def _audit_summary(data_dir: Path) -> dict:
    # 真只读：构造不建库；DB 缺失按检查点联动口径（检查点残留
    # = 删库 ok=False，全无文件 = 未初始化 ok=True）。
    return FederationAuditLog(data_dir / FEDERATION_AUDIT_DB).verify()


def _cmd_status(data_dir: Path, as_json: bool) -> int:
    status = federation_status(_load_or_none(data_dir))
    status["audit_chain_status"] = _audit_summary(data_dir)
    if as_json:
        _print_json(status)
    else:
        print("协作网络（联邦）骨架状态（离线准备层，零成本）：")
        print(f"- 网络服务：未启动（{status['network_service']}）")
        print(f"- 本机实例：{status['instance_id'] or '未初始化'}")
        print(f"- 可委托能力（只读）："
              f"{', '.join(status['delegable_capabilities'])}")
        print("- 信任默认：untrusted（外部实例默认不信任）")
        print("- 记忆共享默认：deny（显式白名单才共享）")
        print("- 受理上限：needs_confirmation（HMAC 无法核验"
              "对端签名，永不 acceptable）")
        chain = status["audit_chain_status"]
        print(f"- 审计链：federation_audit {chain['rows']} 行，"
              f"{'完整' if chain['ok'] else '异常 ' + str(chain['issues'])}")
        print(f"- 安全：{status['note']}")
    return 0


def _cmd_identity(data_dir: Path, args) -> int:
    identity = _load_or_none(data_dir)
    if identity is None:
        if not args.init:
            print("本机实例未初始化。运行 identity --init 生成"
                  "（密钥只存 data/federation/，切勿外发）。")
            return 2
        identity = create_identity(args.name)
        # M1 fail-closed：先审计后落盘。审计失败则身份文件
        # 不落盘；落盘失败则审计行留痕未持久化身份，下次
        # --init 生成新身份并再记一行，绝不出现无审计身份。
        _record(data_dir, "identity_initialized", decision="recorded",
                peer_instance=identity.instance_id,
                detail="identity=initialized")
        save_identity(identity, _identity_path(data_dir))
    elif not _audit(data_dir).has_event(
            "identity_initialized", identity.instance_id):
        # 已存在身份无审计行（旧版先落盘后审计的残留/审计库
        # 丢失）：补记一行再放行，补记失败 fail-closed。
        _record(data_dir, "identity_initialized", decision="recorded",
                peer_instance=identity.instance_id,
                detail="identity=backfilled")
    payload = {"instance_id": identity.instance_id,
               "display_name": identity.display_name,
               "created_at": identity.created_at,
               "key_fingerprint": identity.key_fingerprint,
               "identity_file": str(_identity_path(data_dir))}
    if args.json:
        _print_json(payload)
    else:
        print(f"实例 ID：{payload['instance_id']}")
        print(f"名称：{payload['display_name']}，"
              f"密钥指纹：{payload['key_fingerprint']}")
        print("密钥只存本机 data/federation/identity.json"
              "（0600），切勿外发。")
    return 0


def _require_identity(data_dir: Path):
    identity = _load_or_none(data_dir)
    if identity is None:
        raise FederationError("先运行 identity --init 初始化本机实例")
    return identity


def _cmd_advertise(data_dir: Path, as_json: bool) -> int:
    identity = _require_identity(data_dir)
    manifest = build_capability_advertisement(identity)
    _record(data_dir, "advertisement_built", decision="recorded",
            peer_instance=identity.instance_id,
            detail="advertisement=built")
    _print_json(manifest)
    if not as_json:
        print("（本地签名能力广告，未发送；对端默认不信任本实例）")
    return 0


def _cmd_delegate(data_dir: Path, args) -> int:
    envelope = build_delegation_envelope(
        _require_identity(data_dir), to_instance=args.to,
        task=args.task, acceptance_criteria=args.accept,
        capability=args.capability, budget_usd=args.budget)
    _record(data_dir, "delegation_built", decision="recorded",
            peer_instance=args.to,
            detail=(f"delegation={envelope.get('delegation_id', '')} "
                    f"capability={args.capability} "
                    f"budget_usd={args.budget}"))
    _print_json(envelope)
    if not args.json:
        print("（委托信封已本地签名，未发送；对端默认不信任，"
              "且 HMAC 签名无法被对端核验，受理上限 "
              "needs_confirmation，仍走其本地安全门）")
    return 0


def _cmd_share_check(data_dir: Path, args) -> int:
    verdict = MemorySharePolicy().evaluate(args.to, args.namespace)
    try:
        _audit(data_dir).record_share_evaluation(
            args.to, args.namespace, verdict)
    except Exception as exc:
        raise FederationError(
            f"联邦审计链写入失败（{type(exc).__name__}），"
            "决策未执行") from exc
    if args.json:
        _print_json(verdict)
    else:
        print(f"记忆共享判定：{'允许' if verdict['allowed'] else '拒绝'}"
              f"——{verdict['reason']}")
    return 0 if verdict["allowed"] else 2


def _cmd_audit_list(data_dir: Path, args) -> int:
    # 真只读：DB 缺失 list 返回 []，不建库。
    rows = FederationAuditLog(
        data_dir / FEDERATION_AUDIT_DB).list(args.limit)
    if args.json:
        _print_json({"rows": rows})
    elif not rows:
        print("联邦审计链暂无记录。")
    else:
        for row in rows:
            print(f"#{row['chain_seq']}\t{row['at'][:19]}\t"
                  f"{row['event']}\t{row['decision']}\t"
                  f"{row['peer_instance'] or '-'}\t"
                  f"{row['detail_preview']}")
    return 0


def _cmd_audit_verify(data_dir: Path, args) -> int:
    result = _audit_summary(data_dir)
    if args.json:
        _print_json(result)
    else:
        print(f"联邦审计链 federation_audit：{result['rows']} 行，"
              + ("哈希链完整" if result["ok"]
                 else "异常：" + "；".join(result["issues"])))
    return 0 if result["ok"] else 2


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description="协作网络联邦骨架（离线）")
    parser.add_argument("--data-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("identity")
    p.add_argument("--init", action="store_true")
    p.add_argument("--name", default="轩哥AI智能体平台")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("advertise")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("delegate")
    p.add_argument("--to", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--accept", action="append", required=True)
    p.add_argument("--capability", default="project.read")
    p.add_argument("--budget", type=float, default=0.0)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("share-check")
    p.add_argument("--to", required=True)
    p.add_argument("--namespace", default="shared")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("audit-list")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("audit-verify")
    p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else DEFAULT_DATA_DIR
    try:
        if args.command == "status":
            return _cmd_status(data_dir, args.json)
        if args.command == "identity":
            return _cmd_identity(data_dir, args)
        if args.command == "advertise":
            return _cmd_advertise(data_dir, args.json)
        if args.command == "delegate":
            return _cmd_delegate(data_dir, args)
        if args.command == "share-check":
            return _cmd_share_check(data_dir, args)
        if args.command == "audit-list":
            return _cmd_audit_list(data_dir, args)
        return _cmd_audit_verify(data_dir, args)
    except FederationError as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
