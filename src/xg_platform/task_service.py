"""总指挥任务入口：策略检查、路由、任务登记；不执行实际动作。"""
from pathlib import Path

from .orchestrator import Orchestrator
from .policy import evaluate_action
from .task_store import TaskStore


class TaskService:
    def __init__(self, registry_path: str | Path, task_store: TaskStore):
        self.orchestrator = Orchestrator(registry_path)
        self.store = task_store

    def submit(self, goal: str, *, domain: str = "general",
               action: str = "read_project",
               explicit_approval: bool = False,
               created_by: str = "user") -> dict:
        plan = self.orchestrator.plan(goal, domain)
        policy = evaluate_action(action, explicit_approval=explicit_approval)
        task = self.store.create(goal, created_by=created_by, metadata={
            "domain": domain,
            "agent_id": plan["agent_id"],
            "action": action,
            "policy": policy,
            "routing_status": plan["status"],
        })

        if not policy["allowed"]:
            if policy["reason"] == "unknown_action_denied_by_default":
                task = self.store.transition(
                    task["id"], "blocked", actor="safety_supervisor",
                    result=policy["reason"],
                )
                status = "blocked"
            else:
                status = "awaiting_explicit_approval"
        elif plan["status"] != "ready_for_assignment":
            task = self.store.transition(
                task["id"], "blocked", actor="safety_supervisor",
                result=plan["reason"],
            )
            status = "blocked_agent_disabled"
        else:
            task = self.store.transition(
                task["id"], "approved", actor="policy_engine",
                result="approved_for_planning_only",
            )
            status = "approved_not_executed"

        return {
            "task": task,
            "plan": plan,
            "policy": policy,
            "status": status,
            "execution_started": False,
        }

    def approve(self, task_id: str, *, explicit_user_confirmation: bool,
                approver: str = "user") -> dict:
        if approver != "user" or explicit_user_confirmation is not True:
            raise PermissionError("Explicit user confirmation is required")
        task = self.store.get(task_id)
        policy = task.get("metadata", {}).get("policy", {})
        if not policy.get("requires_approval"):
            raise ValueError("This task is not awaiting high-risk approval")
        if task["state"] != "pending":
            raise ValueError("Only pending tasks can be approved")
        return self.store.transition(
            task_id, "approved", actor="user",
            result="explicitly_approved_for_planning_only",
        )

    def reject(self, task_id: str, *, approver: str = "user",
               reason: str = "rejected_by_user") -> dict:
        if approver != "user":
            raise PermissionError("Only the user can reject a pending task")
        task = self.store.get(task_id)
        if task["state"] != "pending":
            raise ValueError("Only pending tasks can be rejected")
        return self.store.transition(
            task_id, "blocked", actor="user", result=reason,
        )
