"""插件与技能市场 CLI（本地离线，只报告/推荐不自动变更）。

用法：
  py tools/marketplace.py inventory
  py tools/marketplace.py check-updates [--manifest <离线清单.json>]
  py tools/marketplace.py matrix [--manifest <离线清单.json>]
  py tools/marketplace.py resolve [skill:|plugin:]text_analysis>=1.0.0,<2.0.0
  py tools/marketplace.py usage
  py tools/marketplace.py recommend [--query 文本] [--limit 5]
离线清单默认读 data/marketplace_updates.json（不存在则用已装
同版本样本口径；存在但为 FIFO/目录/符号链接等异常一律显式
报错，不静默当无清单）。离线清单未经签名验证，输出标注来源
可信度；更新/推荐永不自动安装或启用；数据源降级
（inventory_errors/usage_errors）在各命令结果中透传打印；
外部字符串打印前转义控制字符/bidi，防终端注入。不启动
Listener/SCM，不发真实请求。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.marketplace import (  # noqa: E402
    MANIFEST_FILENAME, MANIFEST_NOTICE, MarketplaceError,
    available_from_manifest, check_updates, collect_inventory,
    collect_usage, compatibility_matrix, load_manifest_document,
    parse_manifest, parse_requirement, recommend,
    resolve_dependencies, sample_manifest)

_BIDI_CHARS = frozenset(
    "\u202a\u202b\u202c\u202d\u202e"
    "\u2066\u2067\u2068\u2069\u200e\u200f\u061c\ufeff")


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _safe_text(value) -> str:
    """外部字符串打印转义：控制字符/DEL/C1/bidi 显示为 \\uXXXX。"""
    text = str(value)
    return "".join(
        f"\\u{ord(ch):04x}"
        if ord(ch) < 32 or 127 <= ord(ch) <= 159
        or ch in _BIDI_CHARS else ch
        for ch in text)


def _safe_json(result: dict) -> str:
    """JSON 输出同样转义危险字符（只出现在字符串内，仍合法）。"""
    text = json.dumps(result, ensure_ascii=False, indent=2,
                      allow_nan=False)
    return "".join(
        f"\\u{ord(ch):04x}"
        if ord(ch) == 127 or 128 <= ord(ch) <= 159
        or ch in _BIDI_CHARS else ch
        for ch in text)


def _load_packages(args, inventory, data_dir):
    """返回 (包清单, 来源, generated_at, 是否样本)。

    默认清单路径只要存在（lexists，含 FIFO/目录/断链）就必须
    显式校验，异常报错退出，绝不静默当无清单用样本掩盖。
    """
    if args.manifest:
        packages, generated = load_manifest_document(
            Path(args.manifest))
        return packages, args.manifest, generated, False
    default = data_dir / MANIFEST_FILENAME
    if os.path.lexists(default):
        packages, generated = load_manifest_document(default)
        return packages, str(default), generated, False
    return parse_manifest(sample_manifest(inventory)), \
        "已装同版本样本（无离线清单）", "", True


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-dir", default=None)
    parser.add_argument("--plugins-dir", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inventory")
    for command in ("check-updates", "matrix"):
        child = sub.add_parser(command)
        child.add_argument("--manifest", default=None)
    resolve = sub.add_parser("resolve")
    resolve.add_argument("requirements", nargs="+")
    resolve.add_argument("--manifest", default=None)
    sub.add_parser("usage")
    rec = sub.add_parser("recommend")
    rec.add_argument("--query", default="")
    rec.add_argument("--limit", type=int, default=5)
    rec.add_argument("--manifest", default=None)
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    skills_dir = Path(args.skills_dir) if args.skills_dir else None
    plugins_dir = Path(args.plugins_dir) if args.plugins_dir else None
    try:
        inventory_data = collect_inventory(
            skills_dir=skills_dir, plugins_dir=plugins_dir,
            data_dir=data_dir)
        inventory = inventory_data["packages"]
        inventory_errors = inventory_data["errors"]
        if args.command == "inventory":
            result = inventory_data
        elif args.command == "usage":
            result = collect_usage(data_dir=data_dir)
            result["inventory_errors"] = inventory_errors
        else:
            packages, source, generated, is_sample = _load_packages(
                args, inventory, data_dir)
            usage = collect_usage(data_dir=data_dir)
            usage_errors = usage["usage_errors"]
            if args.command == "check-updates":
                result = check_updates(
                    inventory, packages,
                    inventory_errors=inventory_errors,
                    usage_errors=usage_errors)
            elif args.command == "matrix":
                result = compatibility_matrix(
                    inventory, packages,
                    inventory_errors=inventory_errors,
                    usage_errors=usage_errors)
            elif args.command == "resolve":
                requirements = [parse_requirement(text)
                                for text in args.requirements]
                result = resolve_dependencies(
                    requirements,
                    available_from_manifest(packages, inventory),
                    installed=inventory,
                    inventory_errors=inventory_errors,
                    usage_errors=usage_errors)
            else:  # recommend
                updates = check_updates(
                    inventory, packages,
                    inventory_errors=inventory_errors,
                    usage_errors=usage_errors)
                result = recommend(
                    inventory, usage, updates=updates,
                    query=args.query, limit=args.limit,
                    inventory_errors=inventory_errors)
            result["manifest_source"] = source
            result["manifest_generated_at"] = generated
            result["manifest_is_sample"] = is_sample
            if is_sample:
                result["manifest_trust"] = "installed_sample"
                result["manifest_notice"] = (
                    "无离线清单，使用已装同版本样本口径"
                    "（非外部清单）")
            else:
                result["manifest_notice"] = MANIFEST_NOTICE
    except MarketplaceError as exc:
        print(f"市场清单/约束校验失败：{_safe_text(exc)}")
        return 2
    if args.json:
        print(_safe_json(result))
    else:
        _print_text(args.command, result)
    if args.command == "resolve" and result["status"] != "resolved":
        return 1
    if args.command == "matrix" and not result["compatible"]:
        return 1
    return 0


def _print_degradation(result: dict) -> None:
    for error in result.get("inventory_errors", []):
        print(f"数据源降级（已装清单）：{_safe_text(error)}")
    for error in result.get("usage_errors", []):
        print(f"数据源降级（使用统计）：{_safe_text(error)}")


def _print_manifest_header(result: dict, title: str) -> None:
    generated = result.get("manifest_generated_at") or "-"
    print(f"{title}（离线清单："
          f"{_safe_text(result.get('manifest_source', '-'))}；"
          f"generated_at={_safe_text(generated)}；"
          f"{_safe_text(result.get('manifest_notice', ''))}）：")
    _print_degradation(result)


def _print_text(command: str, result: dict) -> None:
    if command == "inventory":
        print(f"已装包 {len(result['packages'])} 个"
              f"（平台 v{_safe_text(result['platform_version'])}）：")
        for row in result["packages"]:
            state = "已启用" if row["enabled"] else "未启用"
            print(f"{_safe_text(row['kind'])}:{_safe_text(row['name'])}"
                  f"\tv{_safe_text(row['version'])}"
                  f"\t{_safe_text(row['title'])}"
                  f"\t[{_safe_text(row['category'])}]"
                  f"\t评分 {row['rating']:.1f}\t{state}"
                  f"\t风险 {_safe_text(row.get('risk_level', ''))}")
        for error in result["errors"]:
            print(f"数据源降级：{_safe_text(error)}")
    elif command == "check-updates":
        summary = result["summary"]
        _print_manifest_header(result, "更新检查（不自动更新）")
        for row in result["packages"]:
            latest = row["latest_version"] or "-"
            target = row.get("target_version")
            line = (f"{_safe_text(row['kind'])}:"
                    f"{_safe_text(row['name'])}\t"
                    f"{_safe_text(row['installed_version'])} -> "
                    f"{_safe_text(latest)}\t{row['status']}")
            if target and target != latest:
                line += f"\t目标版本 {_safe_text(target)}（回退）"
            if row["update_kind"]:
                line += f"\t{row['update_kind']}"
            if row["breaking"]:
                line += "\t破坏性更新"
            print(line)
            for skipped in row.get("skipped_versions", []):
                print(f"  跳过版本 {_safe_text(skipped['version'])}"
                      f"：{_safe_text(skipped['reason'])}")
            for change in row.get("downgrades", []):
                print(f"  依赖降级 {_safe_text(change['kind'])}:"
                      f"{_safe_text(change['name'])} "
                      f"{_safe_text(change['installed_version'])} -> "
                      f"{_safe_text(change['planned_version'])}"
                      "（breaking）")
            for conflict in row.get("conflicts", []):
                print(f"  冲突：{_safe_text(conflict)}")
            if row.get("notes"):
                print(f"  备注：{_safe_text(row['notes'])}")
        for row in result["new_packages"]:
            unknown = row.get("installed_status") == \
                "unknown_inventory_degraded"
            label = "清单包（未装状态未知，已装清单降级）" \
                if unknown else "未装新包"
            target = row.get("target_version") or "-"
            print(f"{label} {_safe_text(row['kind'])}:"
                  f"{_safe_text(row['name'])}"
                  f"\t最新 v{_safe_text(row['latest_version'])}"
                  f"\t目标 v{_safe_text(target)}"
                  f"\t平台兼容={row['platform_compatible']}"
                  f"\t依赖 {row.get('dependency_status', '-')}")
            if row.get("notes"):
                print(f"  备注：{_safe_text(row['notes'])}")
        print(f"汇总：可更新 {summary['update_available']}，"
              f"已最新 {summary['up_to_date']}，"
              f"清单未收录 {summary['not_in_manifest']}，"
              f"平台不兼容 {summary['incompatible']}，"
              f"依赖冲突 {summary['conflict']}，"
              f"预算超限降级 {summary.get('budget_exceeded', 0)}，"
              f"含依赖降级 {summary.get('downgrade', 0)}")
    elif command == "matrix":
        _print_manifest_header(
            result,
            f"兼容性矩阵（平台 v"
            f"{_safe_text(result['platform_version'])}）")
        for cell in result["dependency_cells"]:
            print(f"{_safe_text(cell['package'])} -> "
                  f"{_safe_text(cell.get('depends_on_package', cell['depends_on']))}"
                  f"\t要求 {_safe_text(cell['constraint'])}"
                  f"\t已装 {_safe_text(cell['installed_version'] or '缺失/未知')}"
                  f"\t{cell['status']}")
        for cell in result["platform_cells"]:
            line = (f"{_safe_text(cell['package'])} "
                    f"v{_safe_text(cell['version'])}"
                    f"\t平台要求 "
                    f"{_safe_text(cell['platform_constraint'])}"
                    f"\t{cell['status']}")
            if cell.get("fallback_from_latest"):
                line += (f"\t回退可用版 "
                         f"v{_safe_text(cell['effective_version'])}")
            if cell.get("downgrade"):
                line += "\t低于已装（downgrade）"
            print(line)
        print(f"不兼容 {result['incompatible_count']} 项，"
              f"未知 {result.get('unknown_count', 0)} 项")
    elif command == "resolve":
        _print_manifest_header(result, "依赖求解")
        if result["status"] == "resolved":
            print("依赖求解成功（依赖先行顺序）：")
            selected = {f"{row['kind']}:{row['name']}": row["version"]
                        for row in result["selected_packages"]}
            for package in result["install_order_packages"]:
                print(f"{_safe_text(package)}\t"
                      f"v{_safe_text(selected[package])}")
            for change in result.get("downgrades", []):
                print(f"依赖降级 {_safe_text(change['kind'])}:"
                      f"{_safe_text(change['name'])} "
                      f"{_safe_text(change['installed_version'])} -> "
                      f"{_safe_text(change['planned_version'])}"
                      "（breaking）")
        else:
            print("依赖冲突，无可行版本组合：")
            for conflict in result["conflicts"]:
                print(f"- {_safe_text(conflict)}")
    elif command == "usage":
        _print_degradation(result)
        print("插件用量（本地聚合）：")
        if not result["plugins"]:
            print("暂无插件调用记录。")
        for name in sorted(result["plugins"]):
            row = result["plugins"][name]
            print(f"{_safe_text(name)}\t调用 {row['calls']}"
                  f"\t失败 {row['failures']}"
                  f"\t成功率 {row['success_rate']}"
                  f"\t活跃 {row['active_days']} 天")
        if result.get("dropped_plugin_names"):
            print(f"已丢弃非法包名用量条目 "
                  f"{result['dropped_plugin_names']} 条")
        print("技能运行（本地聚合）：")
        if not result["skills"]:
            print("暂无技能运行记录。")
        for name in sorted(result["skills"]):
            row = result["skills"][name]
            mark = "\t⚠ 待优化" if row["needs_optimization"] else ""
            print(f"{_safe_text(name)}\t运行 {row['runs']}"
                  f"\t成功 {row['successes']}"
                  f"\t成功率 {row['success_rate']}{mark}")
        for source, error in result["errors"].items():
            if error:
                print(f"数据源降级 {_safe_text(source)}："
                      f"{_safe_text(error)}")
    elif command == "recommend":
        _print_manifest_header(
            result, "本地推荐（只推荐，不自动启用/安装）")
        if not result["recommendations"]:
            print("无匹配推荐。")
        for row in result["recommendations"]:
            print(f"{_safe_text(row['kind'])}:{_safe_text(row['name'])}"
                  f"\t{_safe_text(row['title'])}"
                  f"\t分数 {row['score']}"
                  f"\t风险 {_safe_text(row.get('risk_level', ''))}"
                  f"\t{_safe_text(row['action'])}")
            print(f"  理由："
                  f"{_safe_text('；'.join(row['reasons']))}")


if __name__ == "__main__":
    raise SystemExit(main())
