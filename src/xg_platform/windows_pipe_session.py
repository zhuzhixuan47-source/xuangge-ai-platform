"""Correlated, PID-bound Gateway/Worker Named Pipe handshake orchestration.

This module composes existing pipe, identity and challenge primitives. It does
not create services, install ACLs, start workers, or execute tool handlers.
"""
from __future__ import annotations

from typing import Any

from .windows_named_pipe import (
    HandshakeRegistry, NamedPipeError, PipeChannel,
    authenticate_gateway_server, authenticate_worker_client,
    validate_gateway_response, validate_worker_request,
)


def _validate_challenge(message: Any) -> tuple[str, str]:
    if not isinstance(message, dict) or set(message) != {"request_id", "challenge", "status"}:
        raise NamedPipeError("Gateway handshake challenge has an invalid field set")
    request_id, challenge = message["request_id"], message["challenge"]
    if (not isinstance(request_id, str) or len(request_id) != 32
            or any(c not in "0123456789abcdef" for c in request_id)):
        raise NamedPipeError("Gateway handshake request ID is invalid")
    if (not isinstance(challenge, str) or len(challenge) != 64
            or any(c not in "0123456789abcdef" for c in challenge)):
        raise NamedPipeError("Gateway handshake challenge is invalid")
    if message["status"] != "challenge":
        raise NamedPipeError("Gateway handshake status is invalid")
    return request_id, challenge


def gateway_worker_handshake(*, pipe_handle: int, expected_worker_pid: int,
                             gateway_pid: int, service_sid: str,
                             pipe_api, identity_api, registry: HandshakeRegistry,
                             channel: PipeChannel, timeout_seconds: float = 5.0) -> str:
    """Authenticate the connected Worker client and consume a one-use challenge.

    Caller must create the protected session pipe and complete ConnectNamedPipe
    before invoking this function. On any failure, the caller must quarantine the
    pipe/worker handles until kernel I/O and process termination are resolved.
    """
    if type(gateway_pid) is not int or gateway_pid <= 0:
        raise NamedPipeError("Gateway PID is invalid")
    authenticate_worker_client(pipe_handle, expected_worker_pid, pipe_api)
    challenge = registry.issue(expected_worker_pid)
    channel.send({"request_id": challenge.request_id,
                  "challenge": challenge.challenge, "status": "challenge"},
                 timeout_seconds=timeout_seconds)
    request = channel.receive(timeout_seconds=timeout_seconds)
    validate_worker_request(request, expected_worker_pid)
    if request["request_id"] != challenge.request_id:
        raise NamedPipeError("Worker handshake request ID mismatch")
    registry.consume(request["request_id"], request["challenge"], request["worker_pid"])
    channel.send({"request_id": challenge.request_id, "status": "accepted", "result": {}},
                 timeout_seconds=timeout_seconds)
    return challenge.request_id


def worker_gateway_handshake(*, pipe_handle: int, worker_pid: int,
                             expected_gateway_pid: int, service_sid: str,
                             pipe_api, identity_api, channel: PipeChannel,
                             timeout_seconds: float = 5.0) -> str:
    """Authenticate the Gateway server identity and complete its challenge."""
    if type(worker_pid) is not int or worker_pid <= 0:
        raise NamedPipeError("Worker PID is invalid")
    authenticate_gateway_server(pipe_handle, expected_gateway_pid, service_sid,
                                pipe_api, identity_api)
    request_id, challenge = _validate_challenge(channel.receive(timeout_seconds=timeout_seconds))
    channel.send({"request_id": request_id, "challenge": challenge,
                  "worker_pid": worker_pid, "payload": {}},
                 timeout_seconds=timeout_seconds)
    response = channel.receive(timeout_seconds=timeout_seconds)
    validate_gateway_response(response, request_id)
    if response["status"] != "accepted" or response["result"] != {}:
        raise NamedPipeError("Gateway did not accept the Worker handshake")
    return request_id
