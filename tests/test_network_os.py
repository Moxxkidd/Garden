"""Garden-authored observations; the expected family is held out from the recognizer."""

import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from app.cli.main import app as cli_app
from app.schemas.network import NetworkEndpointView
from app.services import network_os, network_scan
from app.services.network_service_evidence import observe_service
from tests.test_network import _confirm, _preview, _wait_for_status


@pytest.mark.parametrize(
    ("protocol", "wire", "truth"),
    [
        ("http", b"HTTP/1.1 200 OK\r\nServer: Garden/1 (Linux)\r\n\r\n", "Linux"),
        ("http", b"HTTP/1.1 200 OK\r\nServer: Garden/1 (Windows)\r\n\r\n", "Windows"),
        ("ssh", b"SSH-2.0-Garden_1 OS=macOS\r\n", "macOS"),
        ("ssh", b"SSH-2.0-Garden_1 OS=Linux\r\n", "Linux"),
        ("ssh", b"SSH-2.0-Garden_1\r\n", None),
        ("http", b"HTTP/1.1 200 OK\r\nServer: Windows/10\r\n\r\n", None),
        ("http", b"HTTP/1.1 200 OK\r\nServer: Garden (Linux) (Windows)\r\n\r\n", None),
        ("http", b"HTTP/1.1 200 OK\r\nVia: Linux\r\n\r\nOS=Linux", None),
        ("ssh", b"SSH-2.0-Garden_1 upstream OS=Linux token=sensitive\r\n", None),
    ],
)
def test_only_explicit_service_family_is_retained(protocol, wire, truth):
    endpoint = NetworkEndpointView(
        address="127.0.0.1",
        address_family=4,
        port=28080,
        purpose="service",
        expected_service=protocol,
    )
    client, server = socket.socketpair()
    with client, server:
        server.sendall(wire)
        result = observe_service(client, endpoint, lambda: 1)
    assert result.declared_os_family == truth
    assert "sensitive" not in repr(result)


def test_scoped_system_records_are_compared_offline_and_preserve_history(app, monkeypatch):
    calls = []

    def respond(address, port, timeout, observe):
        calls.append(port)
        local, peer = socket.socketpair()
        with local, peer:
            peer.sendall(b"HTTP/1.1 200 OK\r\nServer: Garden/1 (Linux)\r\n\r\n")
            return observe(local)

    monkeypatch.setattr(network_scan, "_connect_tcp", respond)
    with TestClient(app) as client:

        def inventory():
            plan = _preview(client, port=28080, purpose="service", expected_service="http")
            return _wait_for_status(client, _confirm(client, plan), "completed")

        previous, run = inventory(), inventory()
        item = run["endpoints"][0]
        captured = datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00"))
        path = f"/api/network/runs/{run['id']}/endpoints/0/system-records"
        first = dict(
            schema_version="system-record-v1",
            environment="本地",
            address="127.0.0.1",
            source="自有清单",
            object_id="web",
            layer="container",
            family="Linux",
            observed_at=(captured + timedelta(hours=24))
            .astimezone(timezone(timedelta(hours=8)))
            .isoformat(),
        )

        def submit(record, same=False):
            return client.post(path, json={"record": record, "same_object": same})

        def accepted(record, same=False):
            response = submit(record, same)
            assert response.status_code == 200, response.text
            return response.json()["endpoints"][0]["os_assessment"]

        at_host = dict(first, layer="host", family="Windows")
        at_proxy = dict(first, layer="proxy", object_id="edge")
        assert accepted(at_host)["status"] == accepted(at_proxy)["status"] == "insufficient"
        assert accepted(first)["status"] == "insufficient"
        linked = accepted(first, True)
        assert linked["status"] == "consistent" and len(linked["comparisons"]) == 3
        assert [c["reason"] for c in linked["comparisons"]] == ["unlinked_object"] * 2 + [
            "same_object_24h"
        ]
        assert linked["comparisons"][-1]["record"]["observed_at"] == first["observed_at"]
        assert (
            linked["inferred_from_service"],
            linked["declared_sources"],
            linked["independently_verified"],
        ) == (1, 1, 0)
        assert submit(at_host, True).status_code == 409
        for bad in (dict(first, environment="other"), dict(first, address="127.0.0.2")):
            assert submit(bad).status_code == 400
        for bad in (
            dict(first, observed_at="2026-10-01T02:03:04"),
            dict(first, serial="sensitive"),
        ):
            assert submit(bad).status_code == 422
        stale = dict(
            first,
            observed_at=(captured - timedelta(hours=24, microseconds=1)).isoformat(),
            family="Windows",
        )
        assert accepted(stale)["comparisons"][-1]["reason"] == "outside_24h"
        assert (
            accepted(dict(first, observed_at=None))["comparisons"][-1]["reason"] == "time_unknown"
        )
        conflict = dict(
            first,
            source="现场声明",
            family="Windows",
            observed_at=(captured - timedelta(hours=24)).isoformat(),
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(accepted, [conflict, conflict])
        assert a == b == accepted(conflict)
        assert (a["status"], a["declared_sources"], len(a["comparisons"])) == ("conflict", 2, 6)
        assert a["comparisons"][-1]["result"] == "conflict"
        assert client.get(f"/api/network/runs/{previous['id']}").json() == previous
        hosts = client.get("/api/network/hosts", params={"run_id": run["id"]}).json()["hosts"]
        assert hosts[0]["endpoints"][0]["os_assessment"] == a
        assert calls == [28080, 28080]


def test_local_system_record_runs_without_storage_and_marks_container(monkeypatch, tmp_path):
    home = tmp_path / "unused-home"
    monkeypatch.setenv("GARDEN_HOME", str(home))
    monkeypatch.setenv("GARDEN_DATABASE_URL", "unused+offline://")
    (tmp_path / ".dockerenv").touch()
    monkeypatch.setattr(network_os, "Path", lambda marker: tmp_path / marker.lstrip("/"))
    runner = CliRunner()
    command = ["network", "system-record", "test", "::1", "app"]
    rejected = runner.invoke(cli_app, [*command, "host", "local"])
    assert rejected.exit_code == 1 and "容器" in rejected.stdout + rejected.stderr
    accepted = runner.invoke(cli_app, [*command, "container", "local"])
    assert accepted.exit_code == 0, accepted.exception
    record = json.loads(accepted.stdout)
    assert record.keys() == {
        "schema_version",
        "environment",
        "address",
        "object_id",
        "source",
        "observed_at",
        "layer",
        "family",
    }
    assert record["layer"] == "container"
    assert record["family"] == {"darwin": "macOS", "win32": "Windows", "linux": "Linux"}.get(
        sys.platform, "unknown"
    )
    assert not home.exists()
