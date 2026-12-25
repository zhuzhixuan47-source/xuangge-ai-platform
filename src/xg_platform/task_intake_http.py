"""Fail-closed WSGI transport adapter for task proposals.

This module does not create or start an HTTP server. The default peer policy
accepts loopback only; deployment and network exposure are separate decisions.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
from collections import deque
from http import HTTPStatus
from typing import Callable, Mapping

from .task_intake import MAX_BODY_BYTES, TaskIntakeService


ENDPOINT_PATH = "/api/v1/task-proposals"
_KEY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


class SlidingWindowRateLimiter:
    """Small bounded in-process sliding-window limiter; use an edge limiter for multi-worker deployments."""

    def __init__(self, *, max_requests: int = 30, window_seconds: int = 60,
                 max_clients: int = 1024, clock: Callable[[], float] = time.monotonic):
        if type(max_requests) is not int or max_requests < 1:
            raise ValueError("max_requests must be a positive integer")
        if type(window_seconds) is not int or window_seconds < 1:
            raise ValueError("window_seconds must be a positive integer")
        if type(max_clients) is not int or max_clients < 1:
            raise ValueError("max_clients must be a positive integer")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._clock = clock
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, client: str) -> bool:
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            stale = [key for key, events in self._events.items()
                     if not events or events[-1] <= cutoff]
            for key in stale:
                self._events.pop(key, None)
            events = self._events.get(client)
            if events is None:
                if len(self._events) >= self.max_clients:
                    return False
                events = deque()
                self._events[client] = events
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= self.max_requests:
                return False
            events.append(now)
            return True


class TaskIntakeWSGIApp:
    """Expose TaskIntakeService through a bounded, loopback-only WSGI callable."""

    def __init__(self, service: TaskIntakeService, *,
                 allowed_peers: tuple[str, ...] = ("127.0.0.1", "::1"),
                 rate_limiter: SlidingWindowRateLimiter | None = None):
        if not allowed_peers:
            raise ValueError("allowed_peers must not be empty")
        self.service = service
        self.allowed_peers = frozenset(ipaddress.ip_address(item) for item in allowed_peers)
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter()

    @staticmethod
    def _response(start_response, code: int, payload: dict, extra_headers=()):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        headers.extend(extra_headers)
        start_response(f"{code} {HTTPStatus(code).phrase}", headers)
        return [body]

    def __call__(self, environ: Mapping[str, object], start_response):
        if environ.get("PATH_INFO") != ENDPOINT_PATH:
            return self._response(start_response, 404, {"status": "rejected", "reason": "not_found"})
        if environ.get("REQUEST_METHOD") != "POST":
            return self._response(start_response, 405,
                                  {"status": "rejected", "reason": "method_not_allowed"},
                                  (("Allow", "POST"),))

        remote_addr = environ.get("REMOTE_ADDR")
        try:
            peer = ipaddress.ip_address(str(remote_addr))
        except ValueError:
            peer = None
        if peer not in self.allowed_peers:
            return self._response(start_response, 403, {"status": "rejected", "reason": "peer_not_allowed"})
        if not self.rate_limiter.allow(str(peer)):
            return self._response(start_response, 429, {"status": "rejected", "reason": "rate_limited"})

        content_type = str(environ.get("CONTENT_TYPE", "")).strip().lower()
        if content_type not in {"application/json", "application/json; charset=utf-8"}:
            return self._response(start_response, 415, {"status": "rejected", "reason": "unsupported_media_type"})
        if environ.get("HTTP_TRANSFER_ENCODING"):
            return self._response(start_response, 400, {"status": "rejected", "reason": "transfer_encoding_not_supported"})
        content_encoding = str(environ.get("HTTP_CONTENT_ENCODING", "identity")).strip().lower()
        if content_encoding not in {"", "identity"}:
            return self._response(start_response, 400, {"status": "rejected", "reason": "content_encoding_not_supported"})

        raw_length = environ.get("CONTENT_LENGTH")
        if raw_length is None or str(raw_length) == "":
            return self._response(start_response, 411, {"status": "rejected", "reason": "content_length_required"})
        if not re.fullmatch(r"[0-9]{1,8}", str(raw_length)):
            return self._response(start_response, 400, {"status": "rejected", "reason": "invalid_content_length"})
        length = int(str(raw_length))
        if length > MAX_BODY_BYTES:
            return self._response(start_response, 413, {"status": "rejected", "reason": "body_too_large"})
        if length == 0:
            return self._response(start_response, 400, {"status": "rejected", "reason": "empty_body"})

        stream = environ.get("wsgi.input")
        if stream is None or not callable(getattr(stream, "read", None)):
            return self._response(start_response, 400, {"status": "rejected", "reason": "request_body_unavailable"})
        try:
            raw_body = stream.read(length)
        except Exception:
            return self._response(start_response, 400, {"status": "rejected", "reason": "request_body_unreadable"})
        if not isinstance(raw_body, bytes) or len(raw_body) != length:
            return self._response(start_response, 400, {"status": "rejected", "reason": "incomplete_request_body"})

        headers = {
            "X-XG-Key-Id": str(environ.get("HTTP_X_XG_KEY_ID", "")),
            "X-XG-Timestamp": str(environ.get("HTTP_X_XG_TIMESTAMP", "")),
            "X-XG-Nonce": str(environ.get("HTTP_X_XG_NONCE", "")),
            "X-XG-Signature": str(environ.get("HTTP_X_XG_SIGNATURE", "")),
        }
        try:
            result = self.service.submit(raw_body, headers)
            if not isinstance(result, dict):
                raise TypeError("invalid intake service response")
            code = int(result.get("http_status", 503))
            if code not in {200, 202, 400, 401, 409, 413, 422, 503}:
                raise ValueError("unsupported intake response status")
        except Exception:
            return self._response(start_response, 503,
                                  {"status": "rejected", "reason": "intake_service_unavailable"})
        return self._response(start_response, code, result)


def load_keyring_from_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Load explicitly injected HMAC keys without logging or persisting their values.

    Set XG_TASK_INTAKE_KEY_IDS to comma-separated IDs and provide each secret as
    XG_TASK_INTAKE_HMAC_KEY_<ID>. The caller must protect the process environment.
    """
    source = os.environ if environ is None else environ
    raw_ids = source.get("XG_TASK_INTAKE_KEY_IDS", "")
    key_ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
    if not key_ids or len(key_ids) != len(set(key_ids)):
        raise RuntimeError("task intake key identifiers are missing or duplicated")
    keyring: dict[str, str] = {}
    for key_id in key_ids:
        if not _KEY_ID_RE.fullmatch(key_id):
            raise RuntimeError("task intake key identifier is invalid")
        secret = source.get(f"XG_TASK_INTAKE_HMAC_KEY_{key_id}")
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
            raise RuntimeError(f"task intake key is missing or too short for key id: {key_id}")
        keyring[key_id] = secret
    return keyring
