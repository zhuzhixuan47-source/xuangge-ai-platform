"""OKX read-only connector skeleton (offline, fail-closed, zero-cost).

Prepared for Cameron's long-term automated-trading aim, staged path:
read-only API first -> simulation/paper -> small live only after explicit
approval. This module implements ONLY the read-only stage:

- Signing per OKX official spec: HMAC-SHA256 over
  ``timestamp + method + requestPath (+ "?" + query) + body``, base64,
  sent as OK-ACCESS-KEY / OK-ACCESS-SIGN / OK-ACCESS-TIMESTAMP /
  OK-ACCESS-PASSPHRASE. Timestamp is ISO8601 UTC with milliseconds.
- Endpoint allowlist is GET-only (balance / positions / order queries /
  market data). Trade, cancel, amend, transfer and withdrawal endpoints
  are hard-denied in code before any signing or transport, and there is
  no code path that can construct a non-GET request.
- Credentials are read from environment variables at call time only
  (``OKX_API_KEY`` / ``OKX_API_SECRET`` / ``OKX_PASSPHRASE`` by default);
  they are never stored on the config, written to disk, included in
  reprs, or echoed in errors/logs. Withdrawal permission must never be
  enabled on the key itself (account-side setting, Cameron's step).
- ``transport_enabled=False`` by default: requests can be prepared and
  signed-vector-tested with an injected mock transport, but nothing is
  sent. Enabling real transport is a separate explicit decision.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlencode, urlsplit

ALLOWED_BASE_URLS = frozenset({"https://www.okx.com"})
DEFAULT_BASE_URL = "https://www.okx.com"
DEFAULT_API_KEY_ENV = "OKX_API_KEY"
DEFAULT_API_SECRET_ENV = "OKX_API_SECRET"
DEFAULT_PASSPHRASE_ENV = "OKX_PASSPHRASE"
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
_PARAM_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._,\-]{0,63}$")


class OkxNotEnabledError(RuntimeError):
    """Transport disabled or credentials absent; fail-closed, nothing sent."""


class OkxEndpointDeniedError(PermissionError):
    """Non-allowlisted / write endpoint refused before signing or transport."""


class OkxCallError(RuntimeError):
    """Sanitized OKX failure; carries status/code only, never secrets/body."""


@dataclass(frozen=True)
class OkxEndpoint:
    name: str
    path: str
    auth_required: bool
    allowed_params: frozenset[str]
    required_params: frozenset[str] = frozenset()


# GET-only allowlist. Anything not listed here cannot be constructed.
READONLY_ENDPOINTS: Mapping[str, OkxEndpoint] = {
    ep.name: ep for ep in (
        OkxEndpoint("account_balance", "/api/v5/account/balance", True,
                    frozenset({"ccy"})),
        OkxEndpoint("account_positions", "/api/v5/account/positions", True,
                    frozenset({"instType", "instId", "posId"})),
        OkxEndpoint("trade_orders_pending", "/api/v5/trade/orders-pending",
                    True, frozenset({"instType", "instId", "ordType",
                                     "state", "after", "before", "limit"})),
        OkxEndpoint("trade_orders_history", "/api/v5/trade/orders-history",
                    True, frozenset({"instType", "instId", "ordType",
                                     "state", "after", "before", "limit"}),
                    frozenset({"instType"})),
        OkxEndpoint("trade_order_detail", "/api/v5/trade/order", True,
                    frozenset({"instId", "ordId", "clOrdId"}),
                    frozenset({"instId"})),
        OkxEndpoint("market_ticker", "/api/v5/market/ticker", False,
                    frozenset({"instId"}), frozenset({"instId"})),
        OkxEndpoint("market_candles", "/api/v5/market/candles", False,
                    frozenset({"instId", "bar", "after", "before", "limit"}),
                    frozenset({"instId"})),
        OkxEndpoint("public_instruments", "/api/v5/public/instruments",
                    False, frozenset({"instType", "instId", "uly"}),
                    frozenset({"instType"})),
    )
}

# Explicit write-surface denylist (defense in depth; the allowlist already
# excludes these, but naming them makes refusal reasons auditable).
DENIED_PATH_FRAGMENTS = (
    "/trade/cancel", "/trade/amend", "/trade/batch-orders",
    "/trade/close-position", "/trade/order-algo", "/asset/withdrawal",
    "/asset/transfer", "/asset/deposit", "/account/set-leverage",
    "/account/position-mode", "/account/set-position-mode",
    "/finance/", "/funding/", "/users/subaccount",
)


def _validate_endpoint_request(method: str, path: str) -> OkxEndpoint:
    if not isinstance(method, str) or method.upper() != "GET":
        raise OkxEndpointDeniedError(
            "only GET requests exist in the read-only connector; "
            f"method {method!r} refused")
    if not isinstance(path, str) or not path.startswith("/api/v5/"):
        raise OkxEndpointDeniedError("path outside OKX v5 API refused")
    bare = path.split("?", 1)[0]
    for endpoint in READONLY_ENDPOINTS.values():
        if bare == endpoint.path:
            return endpoint
    raise OkxEndpointDeniedError(
        "endpoint is not on the read-only allowlist; trade/withdrawal/"
        "transfer surface is hard-denied in code")


def okx_timestamp(now: datetime | None = None) -> str:
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    stamp = stamp.astimezone(timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{stamp.microsecond // 1000:03d}Z"


def okx_sign(secret: str, timestamp: str, method: str,
             request_path: str, body: str = "") -> str:
    """OKX official signature: base64(HMAC-SHA256(secret, prehash))."""
    if method.upper() != "GET":
        raise OkxEndpointDeniedError("signing non-GET requests is refused")
    prehash = f"{timestamp}{method.upper()}{request_path}{body}"
    digest = hmac.new(secret.encode("utf-8"), prehash.encode("utf-8"),
                      hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


@dataclass(frozen=True)
class OkxReadOnlyConfig:
    base_url: str = DEFAULT_BASE_URL
    api_key_env: str = DEFAULT_API_KEY_ENV
    api_secret_env: str = DEFAULT_API_SECRET_ENV
    passphrase_env: str = DEFAULT_PASSPHRASE_ENV
    transport_enabled: bool = False
    simulated_trading: bool = False  # x-simulated-trading: 1 header
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.base_url not in ALLOWED_BASE_URLS:
            raise ValueError(
                "base_url must be an allowlisted OKX origin: "
                + ", ".join(sorted(ALLOWED_BASE_URLS)))
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            raise ValueError("base_url must be plain https without credentials")
        for name in (self.api_key_env, self.api_secret_env,
                     self.passphrase_env):
            if not isinstance(name, str) or not _ENV_NAME.match(name):
                raise ValueError("credential env settings must be NAMES")
        if type(self.transport_enabled) is not bool \
                or type(self.simulated_trading) is not bool:
            raise ValueError("transport/simulated flags must be bool")
        if not 0 < self.timeout_seconds <= 60:
            raise ValueError("timeout_seconds must be between 0 and 60")


@dataclass(frozen=True)
class PreparedOkxRequest:
    """Request plan without credentials; safe to log or audit."""
    method: str
    url: str
    request_path: str  # path + "?" + query, exactly as signed
    endpoint: str
    auth_required: bool
    timeout_seconds: float


# transport(method, url, headers, body, timeout) -> (status, body_text)
Transport = Callable[[str, str, Mapping[str, str], str, float],
                     tuple[int, str]]
# Hard cap on a response body; anything larger is refused unread
# beyond the cap (a hostile/broken endpoint must not exhaust memory).
MAX_RESPONSE_BYTES = 1024 * 1024


def _urllib_transport(method, url, headers, body, timeout):
    import urllib.request  # local import: no network surface unless enabled
    if method != "GET":
        raise OkxEndpointDeniedError("only GET transport exists")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "www.okx.com" \
            or parsed.username or parsed.password \
            or parsed.port not in (None, 443):
        raise OkxEndpointDeniedError(
            "transport URL outside the allowlisted OKX origin refused")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            # Never follow a redirect: urllib would otherwise re-send
            # the OK-ACCESS-* credential headers to the redirect
            # target. A 3xx surfaces as a plain HTTP status instead.
            return None

    request = urllib.request.Request(
        url, data=None, method=method, headers=dict(headers))
    # ProxyHandler({}) disables environment proxies so credentials
    # and signed requests cannot be rerouted through http_proxy etc.
    opener = urllib.request.build_opener(
        _NoRedirect(), urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise OkxCallError("OKX response exceeds size cap")
            return response.status, raw.decode("utf-8", "replace")
    except OkxCallError:
        raise
    except Exception as exc:
        status = getattr(exc, "code", None)
        if isinstance(status, int):
            # Includes 3xx: redirect not followed, body not read.
            return status, ""
        raise OkxCallError(
            f"transport failure: {type(exc).__name__}") from None


@dataclass
class OkxReadOnlyClient:
    config: OkxReadOnlyConfig = field(default_factory=OkxReadOnlyConfig)
    transport: Transport | None = None
    environ: Mapping[str, str] | None = None  # injectable for tests

    # -- request construction (no credentials, no network) -------------
    def prepare(self, endpoint_name: str,
                params: Mapping[str, str] | None = None) -> PreparedOkxRequest:
        endpoint = READONLY_ENDPOINTS.get(endpoint_name)
        if endpoint is None:
            raise OkxEndpointDeniedError(
                f"endpoint {endpoint_name!r} is not on the read-only "
                "allowlist; trade/withdrawal surface is hard-denied")
        params = dict(params or {})
        unknown = set(params) - endpoint.allowed_params
        if unknown:
            raise OkxEndpointDeniedError(
                f"params {sorted(unknown)} not allowed for {endpoint_name}")
        missing = endpoint.required_params - set(params)
        if missing:
            raise ValueError(
                f"missing required params for {endpoint_name}: "
                f"{sorted(missing)}")
        for key, value in params.items():
            if not isinstance(value, str) or not _PARAM_VALUE.match(value):
                raise ValueError(f"param {key} has an invalid value")
        query = urlencode(sorted(params.items()))
        request_path = endpoint.path + (f"?{query}" if query else "")
        return PreparedOkxRequest(
            method="GET",
            url=self.config.base_url + request_path,
            request_path=request_path,
            endpoint=endpoint.name,
            auth_required=endpoint.auth_required,
            timeout_seconds=self.config.timeout_seconds)

    def prepare_raw(self, method: str, path: str) -> PreparedOkxRequest:
        """Raw entry point kept only to prove write paths are refused."""
        endpoint = _validate_endpoint_request(method, path)
        return self.prepare(endpoint.name)

    # -- execution (disabled by default) --------------------------------
    def _credential(self, env_name: str) -> str:
        env = os.environ if self.environ is None else self.environ
        value = env.get(env_name, "")
        if not isinstance(value, str) or not value.strip():
            raise OkxNotEnabledError(
                f"credential environment variable {env_name} is not set; "
                "nothing was sent")
        return value.strip()

    def call(self, endpoint_name: str,
             params: Mapping[str, str] | None = None, *,
             now: datetime | None = None) -> list[dict[str, Any]]:
        plan = self.prepare(endpoint_name, params)  # allowlist first
        if not self.config.transport_enabled:
            raise OkxNotEnabledError(
                "transport_enabled is False; request was prepared but not "
                "sent. Enabling real OKX transport is a separate explicit "
                "decision (read-only key, withdrawal never enabled).")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.config.simulated_trading:
            headers["x-simulated-trading"] = "1"
        if plan.auth_required:
            timestamp = okx_timestamp(now)
            secret = self._credential(self.config.api_secret_env)
            headers["OK-ACCESS-KEY"] = self._credential(
                self.config.api_key_env)
            headers["OK-ACCESS-PASSPHRASE"] = self._credential(
                self.config.passphrase_env)
            headers["OK-ACCESS-TIMESTAMP"] = timestamp
            headers["OK-ACCESS-SIGN"] = okx_sign(
                secret, timestamp, plan.method, plan.request_path, "")
        transport = self.transport or _urllib_transport
        try:
            status, body_text = transport(
                plan.method, plan.url, headers, "", plan.timeout_seconds)
        except OkxCallError:
            raise
        except Exception as exc:
            raise OkxCallError(
                f"transport failure: {type(exc).__name__}") from None
        finally:
            for key in list(headers):
                if key.startswith("OK-ACCESS-"):
                    headers[key] = ""  # drop credential references ASAP
        if status != 200:
            raise OkxCallError(f"OKX returned HTTP {status}")
        if not isinstance(body_text, str) \
                or len(body_text.encode("utf-8", "replace")) \
                > MAX_RESPONSE_BYTES:
            raise OkxCallError("OKX response exceeds size cap")
        return self._parse(body_text)

    @staticmethod
    def _parse(body_text: str) -> list[dict[str, Any]]:
        try:
            payload = json.loads(body_text)
        except (TypeError, ValueError):
            raise OkxCallError("OKX returned non-JSON body") from None
        if not isinstance(payload, dict):
            raise OkxCallError("OKX returned unexpected payload")
        code = str(payload.get("code", ""))
        if code != "0":
            # Code only: msg text is not echoed (may carry account detail).
            raise OkxCallError(f"OKX error code {code or 'unknown'}")
        data = payload.get("data")
        if not isinstance(data, list) \
                or any(not isinstance(item, dict) for item in data):
            raise OkxCallError("OKX returned unexpected data shape")
        return data


def okx_readonly_query(arguments: dict[str, Any]) -> str:
    """Tool handler for the read-only loop (capability ``okx.readonly``).

    Runs with the default config: transport disabled, so it fail-closes
    with a structured refusal until Cameron explicitly enables real
    transport and provides a read-only key via environment variables.
    """
    endpoint = arguments.get("endpoint")
    if not isinstance(endpoint, str):
        raise ValueError("endpoint must be a string")
    params = {k: v for k, v in arguments.items()
              if k != "endpoint" and isinstance(v, str) and v}
    client = OkxReadOnlyClient()
    plan = client.prepare(endpoint, params)  # allowlist enforced here
    return json.dumps({
        "status": "not_enabled",
        "endpoint": plan.endpoint,
        "request_path": plan.request_path,
        "detail": "OKX read-only transport is disabled by default; "
                  "no request was sent.",
    }, ensure_ascii=False)
