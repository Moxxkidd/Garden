import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.settings import get_settings
from app.db.bootstrap import session_scope
from app.main import create_app
from app.models.network import NetworkRun
from app.models.project import Project
from app.models.target import Target
from app.services import network_scan


def _preview(client, *, address="127.0.0.1", port, **fields):
    response = client.post(
        "/api/network/previews", json={"address": address, "port": port, **fields}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _confirm(client, plan):
    response = client.post("/api/network/runs", json={"preview_id": plan["id"]})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def _wait_for_status(client, run_id, status):
    deadline = time.monotonic() + 5
    while True:
        response = client.get(f"/api/network/runs/{run_id}")
        assert response.status_code == 200, response.text
        run = response.json()
        if run["status"] == status:
            return run
        assert time.monotonic() < deadline, run
        time.sleep(0.02)


def test_single_endpoint_preview_confirmation_and_history(app, monkeypatch):
    calls = []
    real_connect = network_scan._connect_tcp

    def count_connections(address, port, timeout):
        calls.append((str(address), port, timeout))
        real_connect(address, port, timeout)

    monkeypatch.setattr(network_scan, "_connect_tcp", count_connections)
    monkeypatch.setattr(get_settings(), "allow_private_targets", True)
    with socket.socket() as listener, TestClient(app) as client:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        open_port = listener.getsockname()[1]
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            closed_port = closed.getsockname()[1]
        plan = _preview(client, port=open_port, environment=" 测试 ", location="回环")
        assert (plan["environment"], plan["location"], plan["address_family"]) == (
            "测试",
            "回环",
            4,
        )
        assert (plan["protocol"], plan["work_items"]) == ("tcp", 1)
        assert plan["timeout_seconds"] == (3 if sys.platform == "win32" else 2)
        assert client.get("/api/network/runs").json() == []

        denied = client.post(
            "/api/network/previews", json={"address": "::ffff:169.254.169.254", "port": open_port}
        )
        assert denied.status_code == 400
        for address, port in [
            ("https://localhost", open_port),
            ("::1%lo", open_port),
            ("::1", True),
        ]:
            invalid = client.post("/api/network/previews", json={"address": address, "port": port})
            assert invalid.status_code == 422, invalid.text
        assert calls == []

        with ThreadPoolExecutor(max_workers=2) as submitters:
            ids = list(submitters.map(lambda _: _confirm(client, plan), range(2)))
        assert ids[0] == ids[1]
        open_run = _wait_for_status(client, ids[0], "completed")
        listener.settimeout(1)
        connection, _ = listener.accept()
        connection.close()
        assert [(a, p) for a, p, _ in calls] == [("127.0.0.1", open_port)]

        with pytest.raises(IntegrityError), session_scope() as session:
            session.add(NetworkRun(preview_id=plan["id"], status="queued"))

        refused = _preview(client, port=closed_port)
        refused_run = _wait_for_status(client, _confirm(client, refused), "completed")
        assert [(a, p) for a, p, _ in calls] == [
            ("127.0.0.1", open_port),
            ("127.0.0.1", closed_port),
        ]

        def timeout(address, port, seconds):
            calls.append((str(address), port, seconds))
            raise TimeoutError

        monkeypatch.setattr(network_scan, "_connect_tcp", timeout)
        timed = _preview(client, address="0:0:0:0:0:0:0:1", port=open_port)
        assert (timed["address"], timed["address_family"]) == ("::1", 6)
        timed_run = _wait_for_status(client, _confirm(client, timed), "completed")
        assert [(a, p) for a, p, _ in calls[2:]] == [("::1", open_port)]
        assert all(0 < timeout <= 2 for _, _, timeout in calls)

        for run, state, reason in [
            (open_run, "open", "connected"),
            (refused_run, "refused", "connection_refused"),
            (timed_run, "unknown", "timeout"),
        ]:
            observation = run["observation"]
            assert observation["state"] == state
            assert observation["reason"] == reason
            assert observation["evidence_type"] == "tcp_connect"
            assert observation["attempts"] == 1
            assert run["started_at"] <= observation["observed_at"] <= run["finished_at"]
            assert observation["observed_at"].endswith("Z")

        assert client.get("/api/network/runs").json() == [timed_run, refused_run, open_run]
        with session_scope() as session:
            for model in (Project, Target):
                assert session.scalar(select(func.count()).select_from(model)) == 0


def test_managed_shutdown_cancels_web_and_active_and_queued_network_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("GARDEN_HOME", str(tmp_path))
    monkeypatch.setenv("GARDEN_RUNTIME_TOKEN", "test-token")
    monkeypatch.setenv("GARDEN_RUNTIME_INSTANCE", "test-instance")
    monkeypatch.setenv("GARDEN_RUNTIME_PORT", "8125")
    monkeypatch.setattr(get_settings(), "scan_max_concurrent_tasks", 1)
    started, release = Event(), Event()
    calls = []

    def wait_then_timeout(address, port, timeout):
        calls.append(port)
        started.set()
        assert release.wait(10)
        raise TimeoutError

    monkeypatch.setattr(network_scan, "_connect_tcp", wait_then_timeout)
    with TestClient(
        create_app(),
        base_url="http://127.0.0.1:8125",
        headers={"Authorization": "Bearer test-token"},
    ) as client:
        active = _confirm(client, _preview(client, port=12345))
        assert started.wait(5)
        # This write can complete while the active observation waits outside a transaction.
        pending = _confirm(client, _preview(client, port=12346))
        web = client.post("/api/scans", json={"url": "http://127.0.0.1:12347/"})
        assert web.status_code == 202, web.text
        assert web.json()["status"] == "queued"
        assert client.get("/_garden/activity").json() == {"idle": False, "stopping": False}
        with ThreadPoolExecutor(max_workers=1) as controls:
            stopped = controls.submit(client.post, "/_garden/quiesce", json={"cancel": True})
            try:
                cancelled = _wait_for_status(client, pending, "cancelled")
            finally:
                release.set()
            assert stopped.result(timeout=5).json() == {"idle": True, "cancelled": 3}
        web_result = client.get(f"/api/scans/{web.json()['id']}").json()
        assert (web_result["status"], web_result["error_code"]) == ("interrupted", "scan_cancelled")
        assert calls == [12345]
        assert cancelled["observation"] is None and cancelled["reason"] == "runtime_stopped"
        active_run = _wait_for_status(client, active, "cancelled")
        assert active_run["reason"] == active_run["observation"]["reason"] == "runtime_stopped"
        assert active_run["attempted"] == active_run["unknown"] == 1
