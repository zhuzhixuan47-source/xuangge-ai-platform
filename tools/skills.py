"""技能管理 CLI：list/show/run + 本地技能市场雏形（零成本）。

用法：
  py tools/skills.py list                     # 技能+启用状态
  py tools/skills.py show project_inspection
  py tools/skills.py run document_summary --param path=README.md
  py tools/skills.py catalog                  # 目录（分类/版本/评分）
  py tools/skills.py search 巡检               # 目录检索
  py tools/skills.py install-local <包.json>   # 校验后入库（默认禁用）
  py tools/skills.py enable <名称>             # 显式启用新装技能
  py tools/skills.py disable <名称>
启用门：含内容读取步骤的高风险（elevated）技能默认禁用、须显式
enable；仅元数据的 standard 内置技能默认启用；install-local
新装技能一律默认禁用。enable 后才可匹配/执行。run 走 AgentChatService 复合任务服务（分解/审计/记忆），
不启动 Listener/SCM，不发真实请求。
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.skills import (  # noqa: E402
    SkillError, install_local_skill, load_catalog, load_skill_state,
    load_skills, search_catalog, set_skill_enabled, skill_enabled,
)


def _parse_params(items: list[str]) -> dict[str, str]:
    params = {}
    for item in items:
        if "=" not in item:
            raise SkillError(f"--param must be key=value: {item!r}")
        key, value = item.split("=", 1)
        params[key.strip()] = value
    return params


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-dir", default=None)
    parser.add_argument("--data-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    show = sub.add_parser("show")
    show.add_argument("name")
    run = sub.add_parser("run")
    run.add_argument("name")
    run.add_argument("--param", action="append", default=[])
    run.add_argument("--goal", default="")
    sub.add_parser("catalog")
    search = sub.add_parser("search")
    search.add_argument("query")
    install = sub.add_parser("install-local")
    install.add_argument("package")
    for command in ("enable", "disable"):
        item = sub.add_parser(command)
        item.add_argument("name")
    args = parser.parse_args(argv)
    skills_dir = Path(args.skills_dir) if args.skills_dir else None
    data_dir = Path(args.data_dir) if args.data_dir else ROOT / "data"
    try:
        if args.command == "catalog":
            entries = load_catalog(skills_dir, data_dir=data_dir)
            if not entries:
                print("技能目录为空。")
                return 0
            state = load_skill_state(data_dir)
            installed = load_skills(skills_dir)
            print(f"技能目录 {len(entries)} 个（本地市场雏形）：")
            for entry in entries:
                mark = "已启用" if skill_enabled(
                    entry.name, state, installed.get(entry.name)) \
                    else "未启用"
                origin = "内置" if entry.builtin else "本地安装"
                risk = "高风险" if entry.risk_level == "elevated" \
                    else "标准"
                print(f"{entry.name}\t{entry.title}\t[{entry.category}]"
                      f"\tv{entry.version}\t评分 {entry.rating:.1f}"
                      f"\t{origin}\t{risk}\t{mark}")
            return 0
        if args.command == "search":
            if len(args.query) > 200:
                raise SkillError("search query too long")
            hits = search_catalog(
                args.query, load_catalog(skills_dir, data_dir=data_dir))
            if not hits:
                print(f"目录中无匹配「{args.query}」的技能。")
                return 0
            for entry in hits:
                print(f"{entry.name}\t{entry.title}\t[{entry.category}]"
                      f"\tv{entry.version}\t评分 {entry.rating:.1f}"
                      f"\t{entry.description}")
            return 0
        if args.command == "install-local":
            skill = install_local_skill(
                Path(args.package), skills_dir=skills_dir,
                data_dir=data_dir)
            print(f"技能「{skill.title}」({skill.name}) 已校验入库"
                  f"（{skill.category} v{skill.version}），默认禁用；"
                  f"显式启用：py tools\\skills.py enable {skill.name}")
            return 0
        if args.command in ("enable", "disable"):
            skill = set_skill_enabled(
                args.name, args.command == "enable",
                skills_dir=skills_dir, data_dir=data_dir)
            state_text = "已启用" if args.command == "enable" else "已禁用"
            print(f"技能「{skill.title}」({skill.name}) {state_text}。")
            return 0
        skills = load_skills(skills_dir)
        state = load_skill_state(data_dir)
    except SkillError as exc:
        print(f"技能包校验失败：{exc}")
        return 2
    if args.command == "list":
        if not skills:
            print("暂无技能（skills/ 目录为空）。")
            return 0
        for skill in sorted(skills.values(), key=lambda s: s.name):
            mark = "已启用" if skill_enabled(skill.name, state, skill) \
                else "未启用"
            risk = "高风险" if skill.risk_level == "elevated" else "标准"
            print(f"{skill.name}\t{skill.title}\t[{skill.category}]"
                  f"\tv{skill.version}\t{risk}\t{mark}"
                  f"\t{len(skill.steps)} 步"
                  f"\t触发：{'/'.join(skill.triggers)}")
        return 0
    skill = skills.get(args.name)
    if skill is None:
        print(f"未知技能 {args.name!r}，用 list 查看。")
        return 2
    if args.command == "show":
        payload = skill.to_dict()
        payload["enabled"] = skill_enabled(skill.name, state, skill)
        payload["builtin"] = skill.name not in state["installed"]
        print(json.dumps(payload, ensure_ascii=False, indent=2,
                         allow_nan=False))
        return 0
    # run：启用门——未启用技能不执行（执行前新鲜重读复验，
    # SkillRunner 内另有启用判定注入双重 fail-closed）
    skills = load_skills(skills_dir)
    state = load_skill_state(data_dir)
    skill = skills.get(args.name)
    if skill is None:
        print(f"未知技能 {args.name!r}，用 list 查看。")
        return 2
    if not skill_enabled(skill.name, state, skill):
        reason = "高风险技能默认禁用" if not skill.default_enabled \
            else "未启用"
        print(f"技能「{skill.title}」({skill.name}) {reason}，不执行。"
              f"显式启用：py tools\\skills.py enable {skill.name}")
        return 2
    from xg_platform.agent_chat import AgentChatService
    service = AgentChatService(
        root=ROOT, data_dir=data_dir,
        registry_path=ROOT / "config" / "agents.json")
    if not service.session_executor_enabled:
        print("engineering 只读执行器未启用，技能不执行。")
        return 2
    if skills_dir is not None:
        # 自定义技能目录：runner 复验改绑该目录新鲜状态。
        from xg_platform.skills import skill_content_hash

        def _check(candidate, _dir=skills_dir, _data=data_dir):
            try:
                current = load_skills(_dir).get(candidate.name)
                if current is None or skill_content_hash(current) \
                        != skill_content_hash(candidate):
                    return False
                return skill_enabled(
                    candidate.name, load_skill_state(_data), current)
            except SkillError:
                return False

        service.skill_runner.enabled_check = _check
    try:
        params = _parse_params(args.param)
        result = service.skill_runner.run(
            skill, task_id=f"skill-{uuid.uuid4().hex[:12]}",
            goal=args.goal or f"运行技能「{skill.title}」",
            params=params)
    except SkillError as exc:
        print(f"技能参数不合法：{exc}")
        return 2
    print(result.summary)
    if result.output:
        print("--- 产出 ---")
        print(result.output[:6000])
    return 0 if result.status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
