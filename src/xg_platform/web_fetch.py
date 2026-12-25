"""网页只读抓取工具 ``web.fetch``（默认禁用，SSRF 防护，零成本）。

安全模型（与 OKX 只读骨架同风格，三层门控）：
- 闭环层：``enable_web_fetch=True`` 才放行，网关注册同步显式开启；
- handler 层：transport 默认禁用，需环境变量 ``XG_ENABLE_WEB_FETCH=1``
  或 ``config/web_fetch.json`` 中 ``enabled: true`` 显式开启，
  未开启时校验 URL 后 fail-closed 返回 ``not_enabled``，不发请求；
- 抓取层：仅 HTTPS GET、域名 allowlist（默认公开文档站）、
  禁止 userinfo/非 443 端口/IP 字面量、DNS 解析后逐 IP 拒绝
  私网/环回/链路本地/保留/组播地址（SSRF 防护）、重定向逐跳
  重新校验、响应大小与超时上限、仅文本类 Content-Type。

残余风险：DNS 校验与实际连接之间存在 TOCTOU 窗口（rebinding），
allowlist 限定为公开文档站域名以收窄暴露面；开启 transport 是
单独显式决定。transport 与 resolver 均可注入，测试全离线 Mock。
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urljoin, urlsplit
from urllib.request import (
    HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = ROOT / "config" / "web_fetch.json"
ENABLE_ENV = "XG_ENABLE_WEB_FETCH"
DEFAULT_ALLOWED_DOMAINS = frozenset({
    "docs.python.org",
    "www.okx.com",
    "developer.mozilla.org",
})
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_TEXT_CONTENT_TYPES = frozenset({
    "text/html", "text/plain", "text/markdown", "application/json",
    "application/xhtml+xml",
})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class WebFetchDeniedError(PermissionError):
    """URL 不在 allowlist 或命中 SSRF 防护，请求前拒绝。"""


class WebFetchNotEnabledError(RuntimeError):
    """transport 未显式开启，fail-closed，未发请求。"""


class WebFetchError(RuntimeError):
    """脱敏后的抓取失败（只带状态/类型，不带响应体）。"""


@dataclass(frozen=True)
class WebFetchConfig:
    allowed_domains: frozenset[str] = DEFAULT_ALLOWED_DOMAINS
    transport_enabled: bool = False
    max_bytes: int = 512 * 1024
    timeout_seconds: float = 10.0
    max_redirects: int = 3
    max_text_chars: int = 20_000

    def __post_init__(self) -> None:
        # An explicitly empty allowlist is a valid, fail-closed
        # configuration (nothing may be fetched); it must never be
        # "helpfully" replaced with the defaults.
        if isinstance(self.allowed_domains, (str, bytes)) \
                or self.allowed_domains is None:
            raise ValueError("allowed_domains must be a set of domains")
        try:
            domains = frozenset(
                str(d).strip().casefold() for d in self.allowed_domains)
        except TypeError:
            raise ValueError(
                "allowed_domains must be a set of domains") from None
        if any(not _DOMAIN_RE.match(d) for d in domains):
            raise ValueError("allowed_domains must be valid domain names")
        object.__setattr__(self, "allowed_domains", domains)
        if not 1024 <= self.max_bytes <= 4 * 1024 * 1024:
            raise ValueError("max_bytes out of bounds")
        if not 0 < self.timeout_seconds <= 30:
            raise ValueError("timeout_seconds out of bounds")
        if not 0 <= self.max_redirects <= 5:
            raise ValueError("max_redirects out of bounds")
        if not 1000 <= self.max_text_chars <= 100_000:
            raise ValueError("max_text_chars out of bounds")

    @classmethod
    def from_file(cls, path: Path | None = None) -> "WebFetchConfig":
        """读 config/web_fetch.json；缺失=默认禁用，损坏=空 allowlist 禁用。

        ``allowed_domains: []`` 是显式空集（什么都不许抓），绝不回退
        到默认域名；字段类型错误/域名非法同样收紧为空集，而不是
        静默恢复默认 allowlist 后再被环境变量开启 transport。
        """
        path = Path(path) if path else DEFAULT_CONFIG_PATH
        if not path.is_file():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls(allowed_domains=frozenset())
        if not isinstance(data, dict):
            return cls(allowed_domains=frozenset())
        kwargs: dict[str, Any] = {
            "transport_enabled": data.get("enabled") is True,
        }
        if "allowed_domains" in data:
            domains = data.get("allowed_domains")
            if not isinstance(domains, list) or not all(
                    isinstance(d, str) for d in domains):
                return cls(allowed_domains=frozenset())
            kwargs["allowed_domains"] = frozenset(domains)
        try:
            return cls(**kwargs)
        except ValueError:
            return cls(allowed_domains=frozenset())


@dataclass(frozen=True)
class WebResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


# transport(url, timeout_seconds, max_bytes) -> WebResponse（仅 GET，
# 不跟随重定向，重定向由 WebFetcher 逐跳校验后处理）。
Transport = Callable[[str, float, int], WebResponse]
# resolver(hostname) -> IP 字符串列表。
Resolver = Callable[[str], list[str]]


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: str
    title: str
    text: str
    summary: str
    content_type: str
    status: int
    fetched_at: str
    truncated: bool = False

    def to_dict(self) -> dict:
        return {
            "url": self.url, "final_url": self.final_url,
            "title": self.title, "summary": self.summary,
            "text": self.text, "content_type": self.content_type,
            "status": self.status, "fetched_at": self.fetched_at,
            "truncated": self.truncated,
        }


def _default_resolver(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 交给 WebFetcher 逐跳校验


def _urllib_transport(url: str, timeout: float,
                      max_bytes: int) -> WebResponse:
    request = Request(url, method="GET", headers={
        "User-Agent": "XGPlatform-WebFetch/1.0 (readonly)",
        "Accept": "text/html, text/plain, application/json",
    })
    # ProxyHandler({}) disables environment proxies (http_proxy /
    # HTTPS_PROXY ...): a proxy from the environment must not be able
    # to reroute an allowlisted/SSRF-checked request elsewhere.
    opener = build_opener(_NoRedirect, ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            return WebResponse(
                int(response.status),
                {k.casefold(): v for k, v in response.headers.items()},
                body)
    except Exception as exc:
        # HTTPError 携带状态码与响应头（重定向走这里）。
        status = getattr(exc, "code", None)
        headers = getattr(exc, "headers", None)
        if isinstance(status, int) and headers is not None:
            try:
                body = exc.read(max_bytes + 1)  # type: ignore[attr-defined]
            except Exception:
                body = b""
            return WebResponse(
                status,
                {k.casefold(): v for k, v in headers.items()}, body)
        raise WebFetchError(
            f"transport failure: {type(exc).__name__}") from None


class _TextExtractor(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript", "svg", "iframe"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.parts: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        elif data.strip():
            self.parts.append(data.strip())


def html_to_text(html: str) -> tuple[str, str]:
    """HTML -> (title, 纯文本)；脚本/样式内容一律丢弃。"""
    parser = _TextExtractor()
    try:
        parser.feed(html)
    except Exception:
        pass  # 残缺 HTML 尽力提取，不崩溃
    title = " ".join("".join(parser.title_parts).split())[:300]
    lines = [" ".join(line.split())
             for line in "\n".join(parser.parts).splitlines()]
    text = "\n".join(line for line in lines if line)
    return title, text


class WebFetcher:
    """allowlist + SSRF 防护的只读抓取器；transport 默认禁用。"""

    def __init__(self, config: WebFetchConfig | None = None, *,
                 transport: Transport | None = None,
                 resolver: Resolver | None = None):
        self.config = config or WebFetchConfig()
        self.transport = transport
        self.resolver = resolver or _default_resolver

    # ---------------------------------------------------------- 校验
    def validate_url(self, url: str, *, resolve: bool = True) -> str:
        """校验并返回规范化 URL；不合规抛 WebFetchDeniedError。

        resolve=False 时只做 scheme/allowlist 等静态校验（transport
        禁用、不发请求时用，避免无谓 DNS）；真正抓取必 resolve。
        """
        if not isinstance(url, str) or not url.strip() \
                or len(url) > 2048:
            raise WebFetchDeniedError("url is empty or too long")
        parts = urlsplit(url.strip())
        if parts.scheme != "https":
            raise WebFetchDeniedError(
                "only https URLs are allowed (http/file/ftp refused)")
        if parts.username or parts.password:
            raise WebFetchDeniedError("URLs with userinfo are refused")
        try:
            port = parts.port
        except ValueError:
            raise WebFetchDeniedError("invalid port") from None
        if port not in (None, 443):
            raise WebFetchDeniedError("only port 443 is allowed")
        host = (parts.hostname or "").casefold()
        if not host:
            raise WebFetchDeniedError("url has no host")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise WebFetchDeniedError(
                "IP-literal hosts are refused (SSRF protection)")
        if host in ("localhost",) or host.endswith(
                (".localhost", ".local", ".internal", ".lan", ".home")):
            raise WebFetchDeniedError(
                "local/internal hostnames are refused")
        if host not in self.config.allowed_domains:
            raise WebFetchDeniedError(
                f"domain {host} is not on the web.fetch allowlist "
                f"{sorted(self.config.allowed_domains)}")
        if resolve:
            self._check_resolved_ips(host)
        return url.strip()

    def _check_resolved_ips(self, host: str) -> None:
        try:
            addresses = self.resolver(host)
        except Exception:
            raise WebFetchDeniedError(
                f"DNS resolution failed for {host}") from None
        if not addresses:
            raise WebFetchDeniedError(f"DNS returned no address for {host}")
        for raw in addresses:
            try:
                ip = ipaddress.ip_address(raw)
            except ValueError:
                raise WebFetchDeniedError(
                    "DNS returned an invalid address") from None
            if not ip.is_global or ip.is_private or ip.is_loopback \
                    or ip.is_link_local or ip.is_reserved \
                    or ip.is_multicast or ip.is_unspecified:
                raise WebFetchDeniedError(
                    f"{host} resolves to a non-public address; "
                    "refused (SSRF protection)")

    # ---------------------------------------------------------- 抓取
    def fetch(self, url: str) -> FetchResult:
        current = self.validate_url(url)  # allowlist/SSRF 先行
        if not self.config.transport_enabled:
            raise WebFetchNotEnabledError(
                "web.fetch transport is disabled by default; enable via "
                f"{ENABLE_ENV}=1 or config/web_fetch.json after explicit "
                "approval. No request was sent.")
        transport = self.transport or _urllib_transport
        for hop in range(self.config.max_redirects + 1):
            try:
                response = transport(
                    current, self.config.timeout_seconds,
                    self.config.max_bytes)
            except WebFetchError:
                raise
            except Exception as exc:
                raise WebFetchError(
                    f"transport failure: {type(exc).__name__}") from None
            if response.status in _REDIRECT_STATUSES:
                location = ""
                for key, value in response.headers.items():
                    if key.casefold() == "location":
                        location = value
                        break
                if not location or hop == self.config.max_redirects:
                    raise WebFetchError(
                        f"redirect limit exceeded or missing Location "
                        f"(HTTP {response.status})")
                # 逐跳重新校验：重定向不能逃出 allowlist/SSRF 防护。
                current = self.validate_url(urljoin(current, location))
                continue
            if response.status != 200:
                raise WebFetchError(f"HTTP {response.status}")
            return self._parse(url, current, response)
        raise WebFetchError("redirect limit exceeded")  # pragma: no cover

    def _parse(self, url: str, final_url: str,
               response: WebResponse) -> FetchResult:
        content_type = ""
        for key, value in response.headers.items():
            if key.casefold() == "content-type":
                content_type = value.split(";")[0].strip().casefold()
                break
        if content_type and content_type not in _TEXT_CONTENT_TYPES:
            raise WebFetchError(
                f"content type {content_type} is not text; refused")
        truncated = len(response.body) > self.config.max_bytes
        body = response.body[:self.config.max_bytes]
        charset = "utf-8"
        for key, value in response.headers.items():
            if key.casefold() == "content-type" and "charset=" in value:
                charset = value.split("charset=")[-1].strip().strip('"') \
                    or "utf-8"
        try:
            raw = body.decode(charset, errors="replace")
        except (LookupError, ValueError):
            raw = body.decode("utf-8", errors="replace")
        if content_type in ("text/html", "application/xhtml+xml", ""):
            title, text = html_to_text(raw)
            if not text and content_type == "":
                text = raw.strip()
        else:
            title, text = "", raw.strip()
        if len(text) > self.config.max_text_chars:
            text = text[:self.config.max_text_chars]
            truncated = True
        summary = " ".join(text.split())[:1000]
        return FetchResult(
            url=url, final_url=final_url, title=title, text=text,
            summary=summary, content_type=content_type or "text/html",
            status=response.status,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            truncated=truncated)


def _handler_fetcher() -> WebFetcher:
    config = WebFetchConfig.from_file()
    if os.environ.get(ENABLE_ENV) == "1" and not config.transport_enabled:
        config = WebFetchConfig(
            allowed_domains=config.allowed_domains,
            transport_enabled=True,
            max_bytes=config.max_bytes,
            timeout_seconds=config.timeout_seconds,
            max_redirects=config.max_redirects,
            max_text_chars=config.max_text_chars)
    return WebFetcher(config)


def web_fetch(arguments: dict[str, Any]) -> str:
    """工具 handler（能力 ``web.read``）：默认禁用，fail-closed。

    先校验 URL（allowlist/SSRF 在任何请求前执行）；transport 未
    显式开启时返回结构化 ``not_enabled``，不发请求。
    """
    url = arguments.get("url")
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    fetcher = _handler_fetcher()
    validated = fetcher.validate_url(
        url, resolve=fetcher.config.transport_enabled)
    if not fetcher.config.transport_enabled:
        return json.dumps({
            "status": "not_enabled",
            "url": validated,
            "detail": "web.fetch transport is disabled by default; "
                      "no request was sent. Enable explicitly via "
                      f"{ENABLE_ENV}=1 or config/web_fetch.json.",
        }, ensure_ascii=False)
    result = fetcher.fetch(validated)
    payload = result.to_dict()
    payload["status"] = "fetched"
    return json.dumps(payload, ensure_ascii=False)
