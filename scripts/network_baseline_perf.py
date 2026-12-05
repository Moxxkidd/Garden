"""Measure only Garden's saved history and explicitly selected loopback endpoints."""

import re
import tracemalloc
from contextlib import ExitStack
from statistics import median
from time import perf_counter
from uuid import uuid4

from sqlalchemy import func, select

from app.db.bootstrap import session_scope
from app.models.mixins import utc_now
from app.models.network import NetworkObservation, NetworkPreview, NetworkRun
from scripts.network_baseline_cases import (
    ADDRESS,
    api,
    bind,
    confirmed_source,
    drain_tcp,
    endpoint,
    scoped_request,
    start,
    wait_run,
)

HISTORY_SIZE = 10_000
BATCH_SIZE = 128


def seed_history():
    ids = []
    now = utc_now()
    with session_scope() as session:
        for offset in range(0, HISTORY_SIZE, BATCH_SIZE):
            count = min(BATCH_SIZE, HISTORY_SIZE - offset)
            endpoints = [
                dict(address=ADDRESS, address_family=4, protocol="tcp", port=20_000 + offset + i)
                for i in range(count)
            ]
            preview = NetworkPreview(
                id=uuid4().hex,
                environment="corpus-perf",
                location="local-history",
                scope=dict(
                    selection={},
                    source_ids=[],
                    candidate_count=1,
                    endpoints=endpoints,
                    skipped=[],
                    dns_queries=0,
                ),
                timeout_seconds=2,
                batch_timeout_seconds=60,
            )
            run = NetworkRun(
                preview=preview,
                status="completed",
                reason="finished",
                started_at=now,
                finished_at=now,
                remaining_seconds=59,
            )
            session.add(run)
            session.flush()
            ids.append(run.id)
            session.add_all(
                NetworkObservation(
                    run_id=run.id,
                    position=i,
                    state="open",
                    evidence_type="tcp_connect",
                    reason="connected",
                    observed_at=now,
                    claimed_at=now,
                )
                for i in range(count)
            )
        session.flush()
        total = session.scalar(select(func.count()).select_from(NetworkObservation))
    assert total == HISTORY_SIZE
    return ids


def timed(action, samples, key):
    rows = []
    samples[key] = dict(samples=rows, medians={})
    for trial in range(4):
        tracemalloc.start()
        start_time = perf_counter()
        try:
            details = action()
            seconds = perf_counter() - start_time
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        rows.append(
            dict(
                trial=trial, warmup=(trial == 0), seconds=seconds, peak_traced_bytes=peak, **details
            )
        )
    samples[key]["medians"] = {
        k: median(row[k] for row in rows[1:]) for k in ("seconds", "peak_traced_bytes")
    }


def measure(client, result, output):
    samples = result["samples"]
    result["measurement"] = dict(
        wall="perf_counter from application input to checked parsed output",
        memory="per-sample peak Python tracked allocations with tracemalloc enabled",
        preview_and_start_in_batch=True,
        history="SQLite fixture creation excluded; all normal per-run JSON exports included",
    )
    history_ids = seed_history()
    result["history"] = dict(
        runs=history_ids,
        stored_observations=HISTORY_SIZE,
        origin="seeded saved observations; 0 target connections",
    )
    saved = None

    def list_first():
        response = client.get("/network")
        response.raise_for_status()
        rows = [int(value) for value in re.findall(r'href="/network/runs/(\d+)"', response.text)]
        assert rows == list(reversed(history_ids[-20:]))
        return dict(rows=len(rows), newest=rows[0], oldest=rows[-1], bytes=len(response.content))

    def export_all():
        nonlocal saved
        total = bytes_written = 0
        for run_id in history_ids:
            response = client.get("/api/network/reports", params=dict(run_id=run_id, format="json"))
            response.raise_for_status()
            document = response.json()
            assert document["schema_version"] == "network-report-v1"
            assert document["count"] == len(document["items"])
            assert document["runs"][0]["run_id"] == run_id
            assert document["count"] == document["runs"][0]["coverage"]["planned"]
            assert all(
                row["state"] == "open" and row["observation_id"] for row in document["items"]
            )
            total += document["count"]
            bytes_written += len(response.content)
        assert total == HISTORY_SIZE
        saved = response.content
        return dict(exported=total, reports=len(history_ids), bytes=bytes_written)

    timed(list_first, samples, "history_first_page")
    timed(export_all, samples, "history_all_run_exports")
    (output / "history-report-sample.json").write_bytes(saved)
    source = confirmed_source(client, ADDRESS)
    with ExitStack() as stack:
        targets = [bind(stack) for _ in range(BATCH_SIZE)]
        decoy = bind(stack)
        request = scoped_request(source, [endpoint(server) for server in targets])
        extra = request | dict(endpoints=[*request["endpoints"], endpoint(decoy)])
        rejected = client.post("/api/network/previews", json=extra)
        result["over_budget"] = dict(
            status=rejected.status_code,
            response=rejected.json(),
            accepted=sum(drain_tcp(s) for s in [*targets, decoy]),
        )
        assert result["over_budget"]["accepted"] == 0 and rejected.status_code == 400

        def run_batch():
            plan = api(client, "POST", "previews", request)
            run = wait_run(client, start(client, plan))
            counts = [drain_tcp(server) for server in targets]
            boundary = drain_tcp(decoy)
            result["last_batch"] = dict(run=run, received=counts, outside_received=boundary)
            assert run["status"] == "completed"
            assert run["planned"] == run["attempted"] == BATCH_SIZE
            assert run["unknown"] == run["not_checked"] == boundary == 0
            assert all(item["state"] == "open" for item in run["endpoints"])
            assert counts == [1] * BATCH_SIZE
            return dict(
                run_id=run["id"],
                attempted=run["attempted"],
                accepted=sum(counts),
                outside_accepted=boundary,
            )

        timed(run_batch, samples, "batch_128")
