"""Frozen endpoint order, durable coverage and protocol evidence."""

import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event

import dns.flags
import dns.message
import dns.rrset
import pytest
from fastapi.testclient import TestClient

from app.services import network_scan
from tests.test_network import _confirm, _wait_for_status
from tests.test_network_scope import _source


def batch(client, endpoints):
    source = _source(client, "回环资产", "address\n127.0.0.1\n")
    response = client.post(
        "/api/network/previews",
        json={
            "environment": "测试",
            "location": "回环",
            "source_ids": [source["id"]],
            "endpoints": [{"address": "127.0.0.1", **item} for item in endpoints],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_batch_deadline_accounts_for_all_five_items(app, monkeypatch):
    now, calls = [100.0], []

    def observe(address, port, timeout):
        calls.append((port, timeout))
        now[0] += timeout
        if port == 10003:
            raise TimeoutError

    monkeypatch.setattr(network_scan, "monotonic", lambda: now[0])
    monkeypatch.setattr(network_scan, "BATCH_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(network_scan, "_connect_tcp", observe)
    with TestClient(app) as client:
        plan = batch(client, [{"port": port} for port in range(10001, 10006)])
        run_id = _confirm(client, plan)
        run = _wait_for_status(client, run_id, "completed")
        assert calls == [(10001, 2), (10002, 2), (10003, 1)]
        assert (run["planned"], run["attempted"], run["not_checked"], run["unknown"]) == (
            5,
            3,
            2,
            1,
        )
        assert run["reason"] == "batch_deadline" and run["remaining_seconds"] == 0
        assert [(e["state"], e["reason"]) for e in run["endpoints"]] == [
            ("open", "connected"),
            ("open", "connected"),
            ("unknown", "timeout"),
            ("not_checked", "batch_deadline"),
            ("not_checked", "batch_deadline"),
        ]
        page = client.get(f"/network/runs/{run_id}").text
        for summary in ("已尝试 3", "未执行 2", "未知 1"):
            assert summary in page


def test_dual_protocol_dns_evidence_and_no_unsupported_traffic(app, monkeypatch):
    monkeypatch.setattr(network_scan, "ITEM_TIMEOUT_SECONDS", 1)
    health = "health.fixture.test."
    release_late = Event()
    cases = ["valid", "wrong_id", "wrong_question", "malformed", "silent", "late", "unsupported"]

    def answer(udp, mode):
        wire, peer = udp.recvfrom(2048)
        query = dns.message.from_wire(wire)
        assert query.question[0].name.to_text() == health
        assert query.question[0].rdtype == 1 and not query.flags & dns.flags.RD
        if mode == "silent":
            return
        if mode == "wrong_question":
            query = dns.message.make_query("other.fixture.test.", "A", id=query.id)
        response = dns.message.make_response(query)
        response.answer.append(dns.rrset.from_text(health, 30, "IN", "A", "127.0.0.1"))
        if mode == "wrong_id":
            response.id ^= 1
        if mode == "late":
            assert release_late.wait(6)
        udp.sendto(b"bad" if mode == "malformed" else response.to_wire(), peer)

    with ExitStack() as stack:
        client = stack.enter_context(TestClient(app))
        tcp = stack.enter_context(socket.socket())
        tcp.bind(("127.0.0.1", 0))
        tcp.listen()
        port = tcp.getsockname()[1]
        selected = [{"port": port}]
        sockets = {}
        for mode in cases:
            udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            udp.bind(("127.0.0.1", port if mode == "valid" else 0))
            udp.settimeout(5)
            sockets[mode] = udp
            selected.append(
                dict(
                    protocol="udp",
                    port=udp.getsockname()[1],
                    dns_name=health if mode != "unsupported" else None,
                )
            )
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=6))
        futures = [
            pool.submit(answer, udp, mode) for mode, udp in sockets.items() if mode != "unsupported"
        ]
        try:
            plan = batch(client, selected + [selected[1]])
            assert [e["reason"] for e in plan["scope"]["skipped"]] == ["duplicate"]
            run_id = _confirm(client, plan)
            run = _wait_for_status(client, run_id, "completed")
        finally:
            release_late.set()
        for future in futures:
            future.result(timeout=1)
        tcp.settimeout(1)
        tcp.accept()[0].close()
        first, *dns_items = run["endpoints"]
        assert (first["protocol"], first["port"], first["state"], first["evidence_type"]) == (
            "tcp",
            port,
            "open",
            "tcp_connect",
        )
        assert dns_items[0]["port"] == port and dns_items[0]["dns_rcode"] == "NOERROR"
        assert [
            (e["state"], e["reason"], e["datagrams_sent"], e["datagrams_received"])
            for e in dns_items
        ] == [
            ("open", "dns_response", 1, 1),
            ("unknown", "dns_mismatch", 1, 1),
            ("unknown", "dns_mismatch", 1, 1),
            ("unknown", "dns_invalid", 1, 1),
            ("unknown", "timeout", 1, 0),
            ("unknown", "timeout", 1, 0),
            ("not_checked", "unsupported_udp", None, None),
        ]
        assert all(e["claimed_at"] and e["observed_at"] for e in run["endpoints"][:-1])
        assert (run["planned"], run["attempted"], run["not_checked"], run["unknown"]) == (
            8,
            7,
            1,
            5,
        )
        assert client.get(f"/api/network/runs/{run_id}").json() == run
        host = client.get(
            "/api/network/hosts", params={"environment": "测试", "run_id": run_id}
        ).json()["hosts"][0]
        assert host["response"] == "open" and host["observation"] == dns_items[0]
        for udp in sockets.values():
            udp.setblocking(False)
            with pytest.raises(BlockingIOError):
                udp.recvfrom(2048)


def test_cancel_keeps_committed_and_inflight_and_replays_preview(app, monkeypatch):
    entered, release = Event(), Event()
    calls = []

    def wait_on_second(address, port, timeout):
        calls.append(port)
        if len(calls) == 2:
            entered.set()
            assert release.wait(5)
            raise TimeoutError

    monkeypatch.setattr(network_scan, "_connect_tcp", wait_on_second)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as controls:
        plan = batch(client, [{"port": port} for port in (10001, 10002, 10003)])
        run_id = _confirm(client, plan)
        assert entered.wait(3)
        url = f"/api/network/runs/{run_id}"
        live = client.get(url).json()
        assert [e["state"] for e in live["endpoints"]] == ["open", "in_progress", "pending"]
        cancels = [controls.submit(client.post, url + "/cancel") for _ in range(2)]
        try:
            deadline = time.monotonic() + 3
            while client.get(url).json()["reason"] != "user_cancelled":
                assert time.monotonic() < deadline
                time.sleep(0.01)
        finally:
            release.set()
        first, second = [future.result(timeout=3).json() for future in cancels]
        assert first == second == client.post(url + "/cancel").json()
        assert first["status"] == "cancelled" and _confirm(client, plan) == run_id
        assert first["endpoints"][0] == live["endpoints"][0]
        assert [(e["state"], e["reason"]) for e in first["endpoints"][1:]] == [
            ("unknown", "user_cancelled"),
            ("not_checked", "user_cancelled"),
        ]
        assert (first["attempted"], first["not_checked"], first["unknown"]) == (2, 1, 1)
        assert calls == [10001, 10002]
