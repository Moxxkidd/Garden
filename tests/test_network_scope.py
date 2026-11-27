import socket
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.settings import get_settings
from app.db.bootstrap import session_scope
from app.main import create_app
from app.models.network import NetworkPreview, NetworkSource
from app.services import network_scan, network_sources

API = "/api/network"
ARP_HEADER = "IP address       HW type     Flags       HW address            Mask     Device\n"
ARP_ROW = "10.24.0.3        0x1         0x2         02:00:00:00:00:01     *        fixture0\n"


def _json(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _source(client, name, text, *, environment="测试", confirm=True):
    preview = _json(
        client.post(
            f"{API}/sources/previews",
            json={"kind": "csv", "environment": environment, "name": name, "csv": text},
        ),
        201,
    )
    return _confirm_source(client, preview) if confirm else preview


def _confirm_source(client, preview):
    return _json(client.post(f"{API}/sources", json={"preview_id": preview["id"]}))


def _hosts(client, environment="测试", **params):
    return _json(client.get(f"{API}/hosts", params={"environment": environment, **params}))


def _endpoint(address, port=8443):
    return {"address": address, "port": port}


def test_csv_confirmation_provenance_and_cidr_are_independent(app):
    first_text = (
        "address,hostname,observed_at\n"
        "10.42.0.2,alpha.example,2026-01-02T02:00:00+02:00\n"
        "10.42.1.3,,\n"
    )
    with TestClient(app) as client:
        preview = _source(client, "资产方甲", first_text, confirm=False)
        assert preview["imported_at"] is None and _hosts(client)["hosts"] == []
        first = _confirm_source(client, preview)
        assert first["entries"][0]["observed_at"] == "2026-01-02T00:00:00Z"
        assert first["imported_at"] != first["entries"][0]["observed_at"]
        assert _source(client, "资产方甲", first_text) == first
        second = _source(client, "资产方乙", "address,hostname\n10.42.0.2,beta.example\n")
        other = _source(client, "资产方甲", first_text, environment="隔离")
        assert other["id"] != first["id"]

        filtered = _hosts(client, cidr="10.42.0.0/24")
        (host,) = filtered["hosts"]
        assert (host["address"], host["environment"], host["response"]) == (
            "10.42.0.2",
            "测试",
            "unknown",
        )
        assert host["aliases"] == ["alpha.example", "beta.example"]
        assert [item["source_id"] for item in host["provenance"]] == [first["id"], second["id"]]
        assert host["provenance"][1]["observed_at"] is None
        assert (
            _hosts(client, "隔离", cidr="10.42.0.0/24")["hosts"][0]["provenance"][0]["source_id"]
            == other["id"]
        )
        assert _hosts(client, source_ids=[second["id"]])["hosts"][0]["aliases"] == ["beta.example"]
        assert (
            client.get(
                f"{API}/hosts", params={"environment": "测试", "source_ids": other["id"]}
            ).status_code
            == 400
        )

        assert _hosts(client, cidr="10.41.0.0/24")["hosts"] == []
        empty = _json(
            client.post(
                f"{API}/previews",
                json={
                    "environment": "测试",
                    "cidr": "10.41.0.0/24",
                    "endpoints": [_endpoint("10.42.0.2")],
                },
            ),
            201,
        )
        assert empty["scope"]["candidate_count"] == empty["work_items"] == 0
        assert empty["scope"]["skipped"][0]["reason"] == "outside_cidr"
        assert empty["capability"] == "empty"
        assert client.post(f"{API}/runs", json={"preview_id": empty["id"]}).status_code == 409

        rejected = client.post(
            f"{API}/sources/previews",
            json={
                "kind": "csv",
                "environment": "测试",
                "name": "无效末行",
                "csv": "address\n10.42.3.2\ninvalid\n",
            },
        )
        assert "第 3 行" in _json(rejected, 400)["detail"]
        assert len(_json(client.get(f"{API}/sources", params={"environment": "测试"}))) == 2
        with session_scope() as session:
            assert session.scalar(select(func.count()).select_from(NetworkSource)) == 3

    with TestClient(create_app()) as reopened:
        assert _hosts(reopened, cidr="10.42.0.0/24") == filtered


@pytest.mark.parametrize("row", ["", ARP_ROW], ids=["empty", "cached"])
def test_neighbor_snapshot_retains_read_time_without_claiming_response(
    app, tmp_path, monkeypatch, row
):
    sample = tmp_path / "arp"
    sample.write_text(ARP_HEADER + row, encoding="ascii")
    monkeypatch.setattr(network_sources, "ARP_TABLE", sample)
    monkeypatch.setattr(network_sources, "neighbors_supported", lambda: True)
    with TestClient(app) as client:
        preview = _json(
            client.post(
                f"{API}/sources/previews",
                json={
                    "kind": "neighbors",
                    "name": "本机缓存",
                    "environment": "测试",
                    "location": "Linux fixture",
                },
            ),
            201,
        )
        assert bool(preview["entries"]) == bool(row)
        assert preview["captured_at"].endswith("Z") and preview["imported_at"] is None
        _confirm_source(client, preview)
        result = _hosts(client)
        assert result["sources"][0]["location"] == "Linux fixture"
        assert result["sources"][0]["captured_at"] == preview["captured_at"]
        if row:
            (candidate,) = result["hosts"]
            assert candidate["address"] == "10.24.0.3"
            assert candidate["observation"] is None and candidate["response"] == "unknown"
            assert candidate["provenance"][0]["interface"] == "fixture0"
            assert candidate["provenance"][0]["observed_at"] is None
        else:
            assert result["hosts"] == []


def test_dns_changes_keep_frozen_address_and_current_policy(app, monkeypatch):
    requests, connections = [], []
    answers = ["127.0.0.1"]
    original_connect = network_scan._connect_tcp
    monkeypatch.setattr(get_settings(), "allow_private_targets", False)

    def resolve(host, port, *, type):
        requests.append((host, port, type))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in answers]

    def connect(address, port, timeout):
        connections.append((str(address), port, timeout))
        original_connect(address, port, timeout)

    monkeypatch.setattr(network_scan, "_connect_tcp", connect)
    with socket.socket() as listener, TestClient(app) as client:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        policy = app.state.network_scan.policy
        monkeypatch.setattr(policy, "resolver", resolve)
        payload = _endpoint("fixture.example", port) | {"environment": "测试"}
        first = _json(client.post(f"{API}/previews", json=payload), 201)
        assert first["address"] == "127.0.0.1" and first["scope"]["dns_queries"] == 1
        answers[:] = ["127.0.0.2"]
        second = _json(client.post(f"{API}/previews", json=payload), 201)
        assert second["address"] == "127.0.0.2" and connections == []
        assert second["scope"]["target_connections"] == 0

        answers[:] = ["127.0.0.1", "169.254.1.2"]
        rejected = _json(client.post(f"{API}/previews", json=payload), 400)
        assert "169.254.1.2" in rejected["detail"]
        with session_scope() as session:
            assert session.scalar(select(func.count()).select_from(NetworkPreview)) == 2
            assert session.scalar(select(func.count()).select_from(NetworkSource)) == 2

        assert _json(client.get(f"{API}/previews/{first['id']}")) == first
        run = _json(client.post(f"{API}/runs", json={"preview_id": first["id"]}), 202)
        completed = _wait(client, run["id"], "completed")
        assert completed["observation"]["state"] == "open"
        listener.settimeout(1)
        connection, _ = listener.accept()
        connection.close()
        assert connections == [("127.0.0.1", port, 2)]
        catalog = _hosts(client, run_id=run["id"])
        assert [host["response"] for host in catalog["hosts"]] == ["open", "unknown"]
        assert all(host["response"] == "unknown" for host in _hosts(client)["hosts"])

        original_allowed = policy.address_allowed
        monkeypatch.setattr(
            policy,
            "address_allowed",
            lambda address: str(address) != "127.0.0.2" and original_allowed(address),
        )
        blocked = _json(client.post(f"{API}/runs", json={"preview_id": second["id"]}), 202)
        assert _wait(client, blocked["id"], "failed")["reason"] == "target_policy_blocked"
        assert len(connections) == 1 and len(requests) == 3


def _wait(client, run_id, status):
    deadline = time.monotonic() + 5
    while True:
        run = _json(client.get(f"{API}/runs/{run_id}"))
        if run["status"] == status:
            return run
        assert time.monotonic() < deadline, run
        time.sleep(0.02)


def test_scope_budget_counts_deduped_endpoints_without_connections(app, monkeypatch):
    def unplanned_connection(*args):
        pytest.fail(f"unexpected connection in preview: {args}")

    monkeypatch.setattr(network_scan, "_connect_tcp", unplanned_connection)
    addresses = [f"127.0.0.{n}" for n in range(1, 34)]
    with TestClient(app) as client:
        source = _source(client, "范围样本", "address\n" + "\n".join(addresses) + "\n")
        endpoints = [
            _endpoint(address, port)
            for address in addresses[:32]
            for port in (10001, 10002, 10003, 10004)
        ]
        payload = {
            "environment": "测试",
            "location": "本机测试",
            "cidr": "127.0.0.0/8",
            "source_ids": [source["id"]],
        }
        plan = _json(
            client.post(
                f"{API}/previews",
                json=payload
                | {
                    "endpoints": [
                        *endpoints,
                        endpoints[0],
                        _endpoint("127.0.0.99"),
                        _endpoint("10.0.0.1"),
                    ]
                },
            ),
            201,
        )
        assert (plan["address_count"], plan["work_items"], plan["capability"]) == (
            32,
            128,
            "preview_only",
        )
        assert len(plan["scope"]["selection"]["endpoints"]) == 131
        assert plan["scope"]["candidate_count"] == 33
        assert [entry["reason"] for entry in plan["scope"]["skipped"]] == [
            "duplicate",
            "not_in_sources",
            "outside_cidr",
        ]
        assert [
            {key: item[key] for key in ("address", "port")} for item in plan["scope"]["endpoints"]
        ] == endpoints
        assert plan["scope"]["target_connections"] == plan["scope"]["dns_queries"] == 0
        assert _json(client.get(f"{API}/previews/{plan['id']}")) == plan
        assert client.post(f"{API}/runs", json={"preview_id": plan["id"]}).status_code == 409

        for chosen, expected in [
            ([_endpoint(address) for address in addresses], ("实际地址 33", "端点 33")),
            (endpoints + [_endpoint(addresses[0], 10005)], ("实际地址 32", "端点 129")),
        ]:
            error = _json(client.post(f"{API}/previews", json=payload | {"endpoints": chosen}), 400)
            assert all(value in error["detail"] for value in expected)
        assert _json(client.get(f"{API}/runs")) == []
