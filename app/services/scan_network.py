"""Network admission, preflight, redirect control, and bounded HTTP collection."""

from __future__ import annotations

import hashlib
import socket
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from html.parser import HTMLParser
from http.cookiejar import CookieJar, DefaultCookiePolicy
from ipaddress import IPv4Address, IPv6Address, ip_address
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

from app.core.errors import InputValidationError, TargetPolicyError
from app.core.settings import Settings
from app.schemas.scan import DiscoveredAsset, FetchResult, ScanOptions

MAX_RESPONSE_BYTES = 256 * 1024
TRANSIENT_STATUS_CODES = {502, 503, 504}
TRANSIENT_EXCEPTIONS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.RemoteProtocolError,
)


@dataclass(frozen=True)
class NetworkPreflight:
    normalized_url: str
    resolved_addresses: tuple[str, ...]
    proxy_enabled: bool
    policy: str


class FetchError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        url: str,
        retryable: bool = False,
        attempts: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.url = url
        self.retryable = retryable
        self.attempts = attempts


class TargetNetworkPolicy:
    """Resolve and classify every destination before a connection is attempted."""

    def __init__(
        self,
        settings: Settings,
        *,
        resolver: Callable[..., list[tuple]] = socket.getaddrinfo,
    ) -> None:
        self.settings = settings
        self.resolver = resolver

    def normalize_url(self, raw_url: str) -> str:
        value = raw_url.strip()
        if not value:
            raise InputValidationError("URL cannot be blank.")
        try:
            parsed = urlparse(value)
            port = parsed.port
        except ValueError as error:
            raise InputValidationError("URL contains an invalid port.") from error
        if parsed.scheme.lower() not in {"http", "https"}:
            raise InputValidationError("URL scheme must be http or https.")
        if not parsed.hostname:
            raise InputValidationError("URL must include a hostname.")
        if parsed.username is not None or parsed.password is not None:
            raise InputValidationError("Credentials must not be embedded in the URL.")
        host = parsed.hostname.lower().rstrip(".")
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as error:
            raise InputValidationError("URL hostname is invalid.") from error
        if port is not None and not 1 <= port <= 65535:
            raise InputValidationError("URL port must be between 1 and 65535.")
        host_display = f"[{host}]" if ":" in host else host
        netloc = f"{host_display}:{port}" if port is not None else host_display
        path = parsed.path or "/"
        return urlunparse((parsed.scheme.lower(), netloc, path, "", parsed.query, ""))

    def preflight(self, raw_url: str) -> NetworkPreflight:
        normalized = self.normalize_url(raw_url)
        addresses = self.ensure_destination_allowed(normalized)
        proxy_enabled = bool(self._proxy_for_url(normalized))
        return NetworkPreflight(
            normalized_url=normalized,
            resolved_addresses=tuple(str(address) for address in addresses),
            proxy_enabled=proxy_enabled,
            policy=self.policy_name,
        )

    def ensure_destination_allowed(self, url: str) -> list[IPv4Address | IPv6Address]:
        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            raise TargetPolicyError("Destination does not include a hostname.")
        addresses = self._resolve(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        self.ensure_addresses_allowed(addresses)
        return addresses

    def ensure_addresses_allowed(self, addresses: list[IPv4Address | IPv6Address]) -> None:
        denied = [address for address in addresses if not self.address_allowed(address)]
        if denied:
            rendered = ", ".join(str(address) for address in denied)
            raise TargetPolicyError(
                f"Destination resolves to addresses blocked by {self.policy_name}: {rendered}."
            )

    @property
    def policy_name(self) -> str:
        if self.settings.allow_private_targets and self.settings.allow_non_local_targets:
            return "authorized-private-and-public"
        if self.settings.allow_private_targets:
            return "authorized-private-and-local"
        if self.settings.allow_non_local_targets:
            return "public-and-local"
        return "local-only"

    def proxy_for_url(self, url: str) -> str | None:
        return self._proxy_for_url(url)

    def _resolve(self, host: str, port: int) -> list[IPv4Address | IPv6Address]:
        try:
            return [ip_address(host)]
        except ValueError:
            return self.resolve_hostname(host, port)

    def resolve_hostname(self, host: str, port: int) -> list[IPv4Address | IPv6Address]:
        try:
            records = self.resolver(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            raise TargetPolicyError(f"DNS preflight failed for '{host}': {error}.") from error
        values = {record[4][0] for record in records if record[4]}
        if not values:
            raise TargetPolicyError(f"DNS preflight returned no addresses for '{host}'.")
        return sorted({ip_address(value) for value in values}, key=str)

    def ensure_address_allowed(self, address: IPv4Address | IPv6Address) -> None:
        if not self.address_allowed(address):
            raise TargetPolicyError(f"Destination is blocked by {self.policy_name}: {address}.")

    def address_allowed(self, address: IPv4Address | IPv6Address) -> bool:
        if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.is_unspecified or address.is_multicast or address.is_link_local:
            return False
        if address.is_loopback:
            return True
        if address.is_private:
            return self.settings.allow_private_targets
        if not address.is_global:
            return False
        return self.settings.allow_non_local_targets

    def _proxy_for_url(self, url: str) -> str | None:
        proxy = self.settings.scan_proxy_url
        if not proxy:
            return None
        parsed_proxy = urlparse(proxy)
        if parsed_proxy.scheme not in {"http", "https", "socks5", "socks5h"}:
            raise InputValidationError("GARDEN_SCAN_PROXY_URL uses an unsupported scheme.")
        host = (urlparse(url).hostname or "").lower()
        bypass = [item.strip().lower() for item in self.settings.scan_no_proxy.split(",")]
        if any(self._host_matches(host, item) for item in bypass if item):
            return None
        return proxy

    def _host_matches(self, host: str, rule: str) -> bool:
        normalized = rule.lstrip(".")
        return host == normalized or host.endswith(f".{normalized}")


class _HTMLMetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.title_parts: list[str] = []
        self.in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered == "title":
            self.in_title = True
        if lowered not in {"a", "link", "script", "img", "iframe"}:
            return
        lookup = {key.lower(): value for key, value in attrs}
        candidate = lookup.get("href") or lookup.get("src")
        if candidate:
            asset_type = "page"
            if lowered == "link":
                rel = (lookup.get("rel") or "").lower().split()
                resource_as = (lookup.get("as") or "").lower()
                if "stylesheet" in rel or resource_as == "style":
                    asset_type = "stylesheet"
                elif "icon" in rel or resource_as == "image":
                    asset_type = "image"
                elif resource_as == "script":
                    asset_type = "script"
            elif lowered == "script":
                asset_type = "script"
            elif lowered == "img":
                asset_type = "image"
            self.links.append((candidate, asset_type))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data.strip())


class _AnonymousCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


class HttpScanGateway:
    """A passive HTTP gateway with explicit redirects and one bounded retry by default."""

    def __init__(
        self,
        policy: TargetNetworkPolicy,
        *,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.policy = policy
        self.transport = transport
        self.sleeper = sleeper
        self._task = ContextVar("http_task", default=None)

    @contextmanager
    def task_scope(self, identity="anonymous"):
        clients, lock = {}, threading.Lock()
        token = self._task.set((identity, clients, lock, {"request": 0.0, "parse": 0.0}))
        try:
            yield
        finally:
            self._task.reset(token)
            for client in clients.values():
                client.close()

    def task_timings(self):
        return dict(self._task.get()[3])

    def _time(self, phase, started):
        task = self._task.get()
        if task is not None:
            with task[2]:
                task[3][phase] += time.perf_counter() - started

    @contextmanager
    def _client(self, proxy):
        task = self._task.get()
        if task is None:
            with self.task_scope():
                with self._client(proxy) as client:
                    yield client
            return
        identity, clients, lock, timings = task
        with lock:
            key = (identity, proxy)
            if key not in clients:
                clients[key] = httpx.Client(
                    follow_redirects=False,
                    trust_env=False,
                    proxy=proxy,
                    transport=self.transport,
                    cookies=CookieJar(policy=_AnonymousCookies()),
                )
            client = clients[key]
        yield client

    def fetch(
        self,
        url: str,
        options: ScanOptions,
        *,
        expected_origin: tuple[str, str, int] | None = None,
        before_request: Callable[[], None] | None = None,
        on_request_attempt: Callable[[str], None] | None = None,
        on_http_response: Callable | None = None,
        method: str = "GET",
    ) -> FetchResult:
        started = time.monotonic()
        current = self.policy.normalize_url(url)
        redirects: list[str] = []
        total_attempts = 0
        for redirect_index in range(options.max_redirects + 1):
            self.policy.ensure_destination_allowed(current)
            response, body, attempts, body_truncated = self._request_once_with_retry(
                current,
                options,
                before_request=before_request,
                on_request_attempt=on_request_attempt,
                on_http_response=on_http_response,
                method=method,
            )
            total_attempts += attempts
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise FetchError(
                        "redirect_without_location",
                        f"HTTP {response.status_code} response omitted Location.",
                        url=current,
                        attempts=total_attempts,
                    )
                if redirect_index >= options.max_redirects:
                    raise FetchError(
                        "redirect_limit_exceeded",
                        f"Redirect limit of {options.max_redirects} was exceeded.",
                        url=current,
                        attempts=total_attempts,
                    )
                next_url = self.policy.normalize_url(urljoin(current, location))
                if expected_origin is not None and self._origin(next_url) != expected_origin:
                    raise FetchError(
                        "cross_origin_redirect_blocked",
                        "Redirect left the configured same-origin collection boundary.",
                        url=next_url,
                        attempts=total_attempts,
                    )
                self.policy.ensure_destination_allowed(next_url)
                current = next_url
                redirects.append(current)
                continue
            content_type = response.headers.get("content-type")
            body_is_text = self._is_text_body(content_type, body)
            text = self._decode(body, response.encoding) if body_is_text else ""
            tick = time.perf_counter()
            title, discovered_assets = self._parse_html(current, text, content_type)
            self._time("parse", tick)
            return FetchResult(
                requested_url=url,
                final_url=current,
                method=method,
                status_code=response.status_code,
                headers=self._normalize_headers(response.headers),
                content_type=content_type,
                body_text=text,
                body_size_bytes=len(body),
                body_is_text=body_is_text,
                title=title,
                discovered_urls=[item.url for item in discovered_assets],
                discovered_assets=discovered_assets,
                body_sha256=hashlib.sha256(body).hexdigest(),
                body_truncated=body_truncated,
                redirects=redirects,
                attempts=total_attempts,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        raise AssertionError("unreachable redirect state")

    def _request_once_with_retry(
        self,
        url: str,
        options: ScanOptions,
        *,
        before_request: Callable[[], None] | None,
        on_request_attempt: Callable[[str], None] | None = None,
        on_http_response: Callable | None = None,
        method: str = "GET",
    ) -> tuple[httpx.Response, bytes, int, bool]:
        retries = options.retry_attempts or 0
        proxy = self.policy.proxy_for_url(url)
        timeout = options.request_timeout_seconds or 5.0
        for attempt in range(1, retries + 2):
            try:
                with self._client(proxy) as client:
                    if before_request is not None:
                        before_request()
                    if on_request_attempt is not None:
                        on_request_attempt(url)
                    tick = time.perf_counter()
                    with client.stream(
                        method,
                        url,
                        timeout=timeout,
                        headers={"User-Agent": options.user_agent, "Accept": "*/*"},
                    ) as response:
                        chunks: list[bytes] = []
                        size = 0
                        body_truncated = False
                        for chunk in response.iter_bytes():
                            remaining = MAX_RESPONSE_BYTES - size
                            if remaining <= 0:
                                body_truncated = True
                                break
                            if len(chunk) > remaining:
                                body_truncated = True
                            chunks.append(chunk[:remaining])
                            size += min(len(chunk), remaining)
                            if body_truncated:
                                break
                        body = b"".join(chunks)
                        content_length = response.headers.get("content-length")
                        if content_length and content_length.isdigit():
                            body_truncated = body_truncated or int(content_length) > len(body)
                self._time("request", tick)
                if on_http_response is not None:
                    on_http_response(response.status_code, response.headers.get("retry-after"))
                if response.status_code not in TRANSIENT_STATUS_CODES:
                    return response, body, attempt, body_truncated
                if attempt > retries:
                    raise FetchError(
                        "transient_http_exhausted",
                        f"HTTP {response.status_code} persisted after {attempt} attempt(s).",
                        url=url,
                        retryable=True,
                        attempts=attempt,
                    )
            except ImportError as error:
                if proxy and proxy.startswith(("socks5:", "socks5h:")):
                    raise FetchError(
                        "proxy_dependency_missing",
                        "SOCKS 支持未安装，请重新安装或升级 Garden。",
                        url=url,
                    ) from error
                raise
            except httpx.ProxyError as error:
                raise FetchError(
                    "proxy_unavailable", "代理不可用，请检查显式代理配置。", url=url
                ) from error
            except TRANSIENT_EXCEPTIONS as error:
                if attempt > retries:
                    raise FetchError(
                        "network_retry_exhausted",
                        f"Network request failed after {attempt} attempt(s): {error}",
                        url=url,
                        retryable=True,
                        attempts=attempt,
                    ) from error
            if attempt <= retries:
                self.sleeper(0.2 * (2 ** (attempt - 1)))
        raise AssertionError("unreachable retry state")

    def _origin(self, url: str) -> tuple[str, str, int]:
        parsed = urlparse(url)
        effective_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return parsed.scheme, parsed.hostname or "", effective_port

    def _decode(self, body: bytes, encoding: str | None) -> str:
        return body.decode(encoding or "utf-8", errors="replace")

    def _is_text_body(self, content_type: str | None, body: bytes) -> bool:
        media_type = (content_type or "").split(";", 1)[0].strip().lower()
        if media_type:
            return media_type.startswith("text/") or any(
                marker in media_type
                for marker in ("json", "xml", "javascript", "x-www-form-urlencoded")
            )
        return b"\x00" not in body

    def _parse_html(
        self, base_url: str, text: str, content_type: str | None
    ) -> tuple[str | None, list[DiscoveredAsset]]:
        if "html" not in (content_type or "").lower():
            return None, []
        from app.services.discovery_html import parse_html

        title, items = parse_html(base_url, text, limit=10001)
        return title, [DiscoveredAsset.model_validate(item) for item in items]

    def _normalize_headers(self, headers: httpx.Headers) -> dict[str, str]:
        normalized: dict[str, str] = {}
        aliases = {"frame-options": "x-frame-options"}
        deduplicated_headers = {"x-frame-options", "x-content-type-options"}
        for raw_key, raw_value in headers.multi_items():
            key = aliases.get(raw_key.lower(), raw_key.lower())
            values = [part.strip() for part in raw_value.split(",")]
            if key in deduplicated_headers:
                existing = [part.strip() for part in normalized.get(key, "").split(",")]
                unique = [part for part in existing if part]
                for value in values:
                    if value and value.lower() not in {item.lower() for item in unique}:
                        unique.append(value)
                normalized[key] = ", ".join(unique)
            elif key in normalized:
                normalized[key] = f"{normalized[key]}, {raw_value}"
            else:
                normalized[key] = raw_value
        return normalized


_DOCUMENT_EXTENSIONS = {
    ".csv",
    ".doc",
    ".docx",
    ".epub",
    ".odf",
    ".ods",
    ".odt",
    ".pdf",
    ".ppt",
    ".pptx",
    ".rtf",
    ".txt",
    ".xls",
    ".xlsx",
}
_IMAGE_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".ico",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".webp",
}


def classify_asset_type(
    url: str,
    content_type: str | None = None,
    *,
    hint: str | None = None,
) -> str:
    """Classify a fetched or discovered URL into report-facing asset types."""

    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type:
        if media_type in {"text/css"}:
            return "stylesheet"
        if "javascript" in media_type or media_type in {"application/ecmascript"}:
            return "script"
        if media_type.startswith("image/"):
            return "image"
        if "html" in media_type:
            return "page"
        return "document"

    path = urlparse(url).path.lower()
    suffix = "." + path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    if suffix == ".css":
        return "stylesheet"
    if suffix in {".js", ".mjs", ".cjs"}:
        return "script"
    if suffix in _IMAGE_EXTENSIONS:
        return "image"
    if suffix in _DOCUMENT_EXTENSIONS:
        return "document"
    return hint or "page"
