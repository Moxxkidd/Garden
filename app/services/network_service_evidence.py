"""Bounded HTTP response and SSH identification observations on a connected socket."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from socket import socket

from app.redaction.display import redact_display_text
from app.schemas.network import ExpectedService, NetworkEndpointView, OSFamily

METADATA_LIMIT = 8192
SSH_IDENTIFICATION_LIMIT = 255
HTTP_STATUS = re.compile(rb"HTTP/(1\.[01]) ([1-5][0-9]{2}) [\t\x20-\x7e\x80-\xff]*")
HTTP_FIELD = re.compile(rb"([!#$%&'*+.^_\x60|~0-9A-Za-z-]+):([\t\x20-\x7e\x80-\xff]*)")
SSH_IDENTIFICATION = re.compile(rb"SSH-(2\.0|1\.99)-([!-,.-~]+)(?: [^\x00\r\n]*)?\r?")
PRODUCT = re.compile(rb"[A-Za-z][A-Za-z0-9.-]{0,39}")
VERSION = re.compile(rb"[vV]?[0-9][A-Za-z0-9.+_-]{0,31}")
# Only exact, standalone declarations survive. Free-form comments stay on the socket.
HTTP_OS = {b"(Linux)": "Linux", b"(Windows)": "Windows", b"(macOS)": "macOS"}
SSH_OS = {b"OS=Linux": "Linux", b"OS=Windows": "Windows", b"OS=macOS": "macOS"}
RULES = {
    "http": ("http_response_headers", "http-head-v1"),
    "ssh": ("ssh_identification", "ssh-ident-v1"),
}


@dataclass
class ServiceObservation:
    kind: str
    rule_revision: str
    reason: str = "unexpected_metadata"
    summary: str = "未取得可归属的协议元数据"
    service: ExpectedService | None = None
    protocol_version: str | None = None
    product: str | None = None
    version: str | None = None
    http_status: int | None = None
    declared_os_family: OSFamily | None = None
    os_rule_revision: str = "os-family-v1"


def _read_metadata(
    connection: socket,
    remaining: Callable[[], float],
    complete: Callable[[bytearray], bytes | None],
) -> tuple[bytes | None, str]:
    buffer = bytearray()
    while len(buffer) < METADATA_LIMIT:
        connection.settimeout(remaining())
        chunk = connection.recv(min(1024, METADATA_LIMIT - len(buffer)))
        if not chunk:
            return None, "metadata_truncated" if buffer else "metadata_empty"
        remaining()
        buffer.extend(chunk)
        if (metadata := complete(buffer)) is not None:
            return metadata, ""
    return None, "metadata_limit"


def _http_head(buffer: bytearray) -> bytes | None:
    end = buffer.find(b"\r\n\r\n")
    if end >= 0:
        return bytes(buffer[:end])
    return None


def _ssh_line(buffer: bytearray) -> bytes | None:
    return next(
        (bytes(line) for line in buffer.split(b"\n")[:-1] if line.startswith(b"SSH-")), None
    )


def _display_token(token: bytes, pattern: re.Pattern[bytes]) -> str | None:
    if pattern.fullmatch(token):
        text = token.decode("ascii")
        if redact_display_text(text) == text:
            return text
    return None


def _record_software(result: ServiceObservation, name: bytes, version: bytes) -> None:
    result.product = _display_token(name, PRODUCT)
    if not result.product:
        result.reason = "product_unreported"
        return
    result.version = _display_token(version, VERSION)
    result.reason = "reported" if result.version else "version_unreported"


def _observe_http(
    connection: socket,
    endpoint: NetworkEndpointView,
    remaining: Callable[[], float],
    result: ServiceObservation,
) -> None:
    host = f"[{endpoint.address}]" if endpoint.address_family == 6 else endpoint.address
    request = f"HEAD / HTTP/1.1\r\nHost: {host}:{endpoint.port}\r\nConnection: close\r\n\r\n"
    connection.settimeout(remaining())
    connection.sendall(request.encode("ascii"))
    metadata, reason = _read_metadata(connection, remaining, _http_head)
    if metadata is None:
        result.reason = reason
        return

    status_line, *headers = metadata.split(b"\r\n")
    status = HTTP_STATUS.fullmatch(status_line)
    if status is None:
        return
    server_headers = []
    for line in headers:
        header = HTTP_FIELD.fullmatch(line)
        if header is None:
            return
        if header[1].lower() == b"server":
            server_headers.append(header[2])

    result.service, result.protocol_version = "http", status[1].decode("ascii")
    result.http_status = int(status[2])
    result.summary = f"HTTP/{result.protocol_version} · HEAD 状态 {result.http_status}"
    server = server_headers[0].split(maxsplit=1) if len(server_headers) == 1 else []
    product, _, version = server[0].partition(b"/") if server else (b"", b"", b"")
    _record_software(result, product, version)
    if result.product and len(server) == 2:
        result.declared_os_family = HTTP_OS.get(server[1].strip())


def _observe_ssh(
    connection: socket, remaining: Callable[[], float], result: ServiceObservation
) -> None:
    metadata, reason = _read_metadata(connection, remaining, _ssh_line)
    if metadata is None:
        result.reason = reason
        return
    if len(metadata) + 1 > SSH_IDENTIFICATION_LIMIT:
        result.reason = "metadata_limit"
        return
    identification = SSH_IDENTIFICATION.fullmatch(metadata)
    if identification is None or (identification[1] == b"2.0" and not metadata.endswith(b"\r")):
        return

    result.service, result.protocol_version = "ssh", identification[1].decode("ascii")
    result.summary = f"SSH-{result.protocol_version} · 服务端标识"
    product, separator, version = identification[2].partition(b"_")
    if separator and not VERSION.fullmatch(version):
        product = b""
    _record_software(result, product, version)
    result.declared_os_family = SSH_OS.get(metadata.rstrip(b"\r").partition(b" ")[2])


def observe_service(
    connection: socket, endpoint: NetworkEndpointView, remaining: Callable[[], float]
) -> ServiceObservation:
    result = ServiceObservation(*RULES[endpoint.expected_service])
    try:
        if endpoint.expected_service == "http":
            _observe_http(connection, endpoint, remaining, result)
        else:
            _observe_ssh(connection, remaining, result)
    except TimeoutError:
        result.reason = "metadata_timeout"
    except OSError:
        result.reason = "metadata_io_error"
    return result
