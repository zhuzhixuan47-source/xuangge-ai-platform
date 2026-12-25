"""技能管理 CLI：list / show / run（本地只读执行，零成本）。

用法：
  py tools/skills.py list
  py tools/skills.py show project_inspection
  py tools/skills.py run document_summary --param path=README.md
run 走 AgentChatService 复合任务服务（分解/审计/记忆），不启动
Listener/SCM，不发真实请求。
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.skills import SkillError, load_skills  # noqa: E402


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
    args = parser.parse_args(argv)
    try:
        skills = load_skills(
            Path(args.skills_dir) if args.skills_dir else None)
    except SkillError as exc:
        print(f"技能包校验失败：{exc}")
        return 2
    if args.command == "list":
        if not skills:
            print("暂无技能（skills/ 目录为空）。")
            return 0
        for skill in sorted(skills.values(), key=lambda s: s.name):
            print(f"{skill.name}\t{skill.title}\t"
                  f"{len(skill.steps)} 步\t触发："
                  f"{'/'.join(skill.triggers)}")
        return 0
    skill = skills.get(args.name)
    if skill is None:
        print(f"未知技能 {args.name!r}，用 list 查看。")
        return 2
    if args.command == "show":
        print(json.dumps(skill.to_dict(), ensure_ascii=False, indent=2))
        return 0
    # run
    from xg_platform.agent_chat import AgentChatService
    service = AgentChatService(
        root=ROOT,
        data_dir=Path(args.data_dir) if args.data_dir
        else ROOT / "data",
        registry_path=ROOT / "config" / "agents.json")
    if not service.session_executor_enabled:
        print("engineering 只读执行器未启用，技能不执行。")
        return 2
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
