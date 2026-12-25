"""离线 Provider 故障分类；默认不重试，避免不确定请求造成重复计费。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class FailureKind(str, Enum):
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate_limit"
    INVALID_REQUEST = "invalid_request"
    TIMEOUT = "timeout"
    SERVER = "server"
    TRANSPORT = "transport"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class FailureAssessment:
    kind: FailureKind
    retryable_in_principle: bool
    retry_allowed_now: bool = False
    attempts_allowed: int = 1


def classify_provider_failure(*, status_code: int | None = None,
                              exception_type: str | None = None) -> FailureAssessment:
    name = (exception_type or "").lower()
    if status_code in (401, 403):
        kind = FailureKind.AUTHENTICATION
    elif status_code == 429:
        kind = FailureKind.RATE_LIMIT
    elif status_code is not None and 400 <= status_code < 500:
        kind = FailureKind.INVALID_REQUEST
    elif status_code is not None and status_code >= 500:
        kind = FailureKind.SERVER
    elif "timeout" in name:
        kind = FailureKind.TIMEOUT
    elif any(token in name for token in ("connection", "network", "socket")):
        kind = FailureKind.TRANSPORT
    else:
        kind = FailureKind.UNKNOWN

    retryable = kind in {
        FailureKind.RATE_LIMIT, FailureKind.TIMEOUT,
        FailureKind.SERVER, FailureKind.TRANSPORT,
    }
    # 即使故障类型理论上可重试，本阶段仍关闭重试；先确认服务端是否已处理请求。
    return FailureAssessment(kind=kind, retryable_in_principle=retryable)
