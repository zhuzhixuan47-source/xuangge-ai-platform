"""保守的本地安全策略；只做判定，不执行动作。"""

HIGH_RISK_ACTIONS = frozenset({
    "delete_data",
    "real_trade",
    "transfer_funds",
    "payment",
    "account_change",
    "credential_change",
    "public_deploy",
    "open_public_port",
    "security_setting_change",
})


def evaluate_action(action: str, *, explicit_approval: bool = False) -> dict:
    if action in HIGH_RISK_ACTIONS:
        return {
            "allowed": bool(explicit_approval),
            "requires_approval": True,
            "reason": "explicit_user_approval_required",
        }
    if action in {"read_project", "offline_test", "create_backup", "edit_project"}:
        return {
            "allowed": True,
            "requires_approval": False,
            "reason": "within_low_risk_project_scope",
        }
    return {
        "allowed": False,
        "requires_approval": True,
        "reason": "unknown_action_denied_by_default",
    }
