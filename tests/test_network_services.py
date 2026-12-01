"""Garden-authored synthetic HTTP and SSH service observations."""

import socket
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.bootstrap import session_scope
from app.models.network import NetworkObservation
from app.schemas.network import NetworkEndpointView
from app.services import network_scan
from app.services.network_service_evidence import METADATA_LIMIT, observe_service
from tests.test_network import _confirm, _wait_for_status
from tests.test_network_scope import _source

HTTP_RESPONSE = (
    b"HTTP/1.1 200 OK\r\nServer: GardenFixture/4.6.2\r\n"
    b"Set-Cookie: fixture_session=private_fixture_cookie_7zw2xjds\r\n\r\n"
    b"private_fixture_body_4f0s9n32"
)
SSH_RESPONSE = (
    b"Fixture notice\r\nSSH-2.0-GardenSSH_9.1p3 token=private_fixture_ssh_comment_5x2akbs4\r\n"
)


@pytest.mark.parametrize(
    ("service", "response", "protocol_version", "product", "version", "rule"),
    [
        ("http", HTTP_RESPONSE, "1.1", "GardenFixture", "4.6.2", "http-head-v1"),
        ("ssh", SSH_RESPONSE, "2.0", "GardenSSH", "9.1p3", "ssh-ident-v1"),
    ],
    ids=("http", "ssh"),
)
def test_service_evidence_uses_one_selected_loopback_exchange(
    app, caplog, service, response, protocol_version, product, version, rule
):
    def serve(listener):
        listener.settimeout(5)
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(3)
            if service == "http":
                incoming = bytearray()
                while not incoming.endswith(b"\r\n\r\n"):
                    chunk = connection.recv(256)
                    assert chunk
                    incoming.extend(chunk)
                assert (
                    incoming
                    == (
                        f"HEAD / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
                    ).encode()
                )
            connection.sendall(response)
            assert connection.recv(256) == b""

    with socket.socket() as listener, TestClient(app) as client:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        planned = client.post(
            "/api/network/previews",
            json={
                "address": "127.0.0.1",
                "port": port,
                "purpose": "service",
                "expected_service": service,
            },
        )
        assert planned.status_code == 201, planned.text
        plan = planned.json()
        assert plan["scope"]["target_connections"] == 0
        with ThreadPoolExecutor(max_workers=1) as receiver:
            served = receiver.submit(serve, listener)
            run_id = _confirm(client, plan)
            run = _wait_for_status(client, run_id, "completed")
            served.result(timeout=3)
        assert run["planned"] == run["attempted"] == 1
        assert run["not_checked"] == run["unknown"] == 0
        (item,) = run["endpoints"]
        assert item["state"] == "open" and item["expected_service"] == service
        evidence = item["service_evidence"]
        assert (evidence["service"], evidence["protocol_version"]) == (service, protocol_version)
        assert (evidence["product"], evidence["version"]) == (product, version)
        assert (evidence["source_run_id"], evidence["observed_at"]) == (run_id, item["observed_at"])
        assert evidence["rule_revision"] == rule
        assert client.get(f"/api/network/runs/{run_id}").json() == run
        assert _confirm(client, plan) == run_id
        page = client.get(f"/network/runs/{run_id}").text
        assert all(fragment in page for fragment in ("软件产品", "自报版本", "协议号"))
        with session_scope() as session:
            stored = session.scalar(
                select(NetworkObservation).where(NetworkObservation.run_id == run_id)
            ).service_evidence
        assert "private_fixture" not in page + str(run) + str(stored) + caplog.text
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.accept()


def _http_header_at_size(size):
    head = b"HTTP/1.1 204 No Content\r\nX-Pad: "
    return head + b"x" * (size - len(head) - 4) + b"\r\n\r\n"


def _ssh_line_at_size(size):
    prefix = b"SSH-2.0-GardenSSH_9.1p3 "
    return prefix + b"x" * (size - len(prefix) - 2) + b"\r\n"


@pytest.mark.parametrize(
    ("expected", "payload", "observed", "number", "product", "version", "reason"),
    [
        (
            "http",
            b"HTTP/1.0 204 No Content\r\n\r\n",
            "http",
            "1.0",
            None,
            None,
            "product_unreported",
        ),
        (
            "http",
            b"HTTP/1.1 200 OK\r\nServer: GardenFixture\r\n\r\n",
            "http",
            "1.1",
            "GardenFixture",
            None,
            "version_unreported",
        ),
        (
            "http",
            b"HTTP/1.1 200 OK\r\nServer: GardenFixture/1.SecretFixtureABCDE1234567890\r\n\r\n",
            "http",
            "1.1",
            "GardenFixture",
            None,
            "version_unreported",
        ),
        (
            "http",
            b"NOTICE HTTP/1.1 200 OK\r\nServer: GardenFixture/4.6.2\r\n\r\n",
            None,
            None,
            None,
            None,
            "unexpected_metadata",
        ),
        (
            "http",
            b"\x16\x03\x03\x00\x05hello\r\n\r\n",
            None,
            None,
            None,
            None,
            "unexpected_metadata",
        ),
        (
            "http",
            b"HTTP/1.1 200 OK\r\nServer: GardenFixture/4.6.2",
            None,
            None,
            None,
            None,
            "metadata_truncated",
        ),
        (
            "http",
            _http_header_at_size(METADATA_LIMIT),
            "http",
            "1.1",
            None,
            None,
            "product_unreported",
        ),
        (
            "http",
            _http_header_at_size(METADATA_LIMIT + 1),
            None,
            None,
            None,
            None,
            "metadata_limit",
        ),
        (
            "ssh",
            b"SSH-2.0-GardenSSH\r\n",
            "ssh",
            "2.0",
            "GardenSSH",
            None,
            "version_unreported",
        ),
        ("ssh", b"SSH-1.99-GardenSSH_9.1p3\n", "ssh", "1.99", "GardenSSH", "9.1p3", "reported"),
        ("ssh", _ssh_line_at_size(255), "ssh", "2.0", "GardenSSH", "9.1p3", "reported"),
        ("ssh", _ssh_line_at_size(256), None, None, None, None, "metadata_limit"),
        ("ssh", b"SSH-2.0-GardenSSH_9.1p3", None, None, None, None, "metadata_truncated"),
        (
            "ssh",
            b"contains SSH-2.0-GardenSSH_9.1p3\r\n",
            None,
            None,
            None,
            None,
            "metadata_truncated",
        ),
    ],
    ids=(
        "http-without-server",
        "http-without-version",
        "http-redacted-version",
        "unrelated-data",
        "tls-bytes",
        "http-truncated",
        "http-at-limit",
        "http-over-limit",
        "ssh-without-version",
        "ssh-compatible-identification",
        "ssh-at-limit",
        "ssh-over-limit",
        "ssh-truncated",
        "ssh-inside-text",
    ),
)
def test_service_metadata_requires_structure_and_only_keeps_allowed_fields(
    expected, payload, observed, number, product, version, reason
):
    endpoint = NetworkEndpointView(
        address="127.0.0.1",
        address_family=4,
        port=28103,
        purpose="service",
        expected_service=expected,
    )
    client, server = socket.socketpair()
    with client, server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, METADATA_LIMIT * 2)
        server.settimeout(2)
        server.sendall(payload)
        server.shutdown(socket.SHUT_WR)
        evidence = observe_service(client, endpoint, lambda: 1)
    assert (evidence.service, evidence.protocol_version, evidence.product, evidence.version) == (
        observed,
        number,
        product,
        version,
    )
    assert evidence.reason == reason
    assert "SecretFixture" not in repr(evidence)


def test_service_metadata_shares_remaining_batch_time(app, monkeypatch):
    now, calls = [100.0], []
    monkeypatch.setattr(network_scan, "monotonic", lambda: now[0])
    monkeypatch.setattr(network_scan, "BATCH_TIMEOUT_SECONDS", 1)

    def simulated_connect(address, port, timeout, observe):
        calls.append((str(address), port, timeout))
        now[0] += timeout
        connected, peer = socket.socketpair()
        with connected, peer:
            return observe(connected)

    monkeypatch.setattr(network_scan, "_connect_tcp", simulated_connect)
    with TestClient(app) as client:
        planned = client.post(
            "/api/network/previews",
            json={
                "address": "127.0.0.1",
                "port": 28103,
                "purpose": "service",
                "expected_service": "http",
            },
        )
        assert planned.status_code == 201, planned.text
        run = _wait_for_status(client, _confirm(client, planned.json()), "completed")
    assert calls == [("127.0.0.1", 28103, 1)]
    assert run["attempted"] == 1 and run["remaining_seconds"] == 0
    (item,) = run["endpoints"]
    assert item["state"] == "open"
    assert item["service_evidence"]["service"] is None
    assert item["service_evidence"]["reason"] == "metadata_timeout"


def test_plan_rejects_multiple_service_observations_of_one_endpoint(app):
    endpoint = {"address": "127.0.0.1", "port": 28103, "purpose": "service"}
    with TestClient(app) as client:
        source = _source(client, "回环资产", "address\n127.0.0.1\n")
        result = client.post(
            "/api/network/previews",
            json={
                "environment": "测试",
                "source_ids": [source["id"]],
                "endpoints": [
                    {**endpoint, "expected_service": "http"},
                    {**endpoint, "expected_service": "ssh"},
                ],
            },
        )
        assert result.status_code == 400
        for invalid in (endpoint, {**endpoint, "expected_service": "http", "protocol": "udp"}):
            assert client.post("/api/network/previews", json=invalid).status_code == 422
        assert client.get("/api/network/runs").json() == []
