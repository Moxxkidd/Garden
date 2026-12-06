"""History, independent delivery and manual cross-module references."""

import csv
import io
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi.testclient import TestClient

from app.db.bootstrap import session_scope
from app.models.network import NetworkObservation, NetworkPreview, NetworkRun, NetworkSource
from app.models.project import Project, ProjectEntry
from app.models.target import Target
from app.services import network_scan


def seed_run(
    records,
    *,
    location="site-fixture",
    environment="env-fixture",
    status="completed",
    source_ids=(),
):
    now = datetime.now(timezone.utc)
    endpoints = [
        dict(address="10.40.8.12", address_family=4, port=port, protocol=protocol)
        for port, protocol, *_ in records
    ]
    with session_scope() as session:
        preview = NetworkPreview(
            id=uuid4().hex,
            environment=environment,
            location=location,
            timeout_seconds=2,
            scope=dict(
                selection={},
                source_ids=list(source_ids),
                candidate_count=1,
                endpoints=endpoints,
                skipped=[],
                dns_queries=0,
            ),
        )
        run = NetworkRun(
            preview=preview,
            status=status,
            finished_at=now,
            reason="user_cancelled" if status == "cancelled" else None,
        )
        session.add(run)
        session.flush()
        for i, (_, protocol, state, reason, *changes) in enumerate(records):
            if state is not None:
                session.add(
                    NetworkObservation(
                        run_id=run.id,
                        position=i,
                        state=state,
                        reason=reason,
                        observed_at=now,
                        evidence_type="tcp_connect" if protocol == "tcp" else "dns_query",
                        **(changes[0] if changes else {}),
                    )
                )
        return run.id


def test_history_separates_endpoint_changes_from_lost_coverage(app):
    with TestClient(app) as client:
        before = seed_run([(p, "tcp", "open", "connected") for p in (80, 81, 82, 83)])
        after = seed_run(
            [
                (80, "tcp", "refused", "connection_refused"),
                (82, "tcp", "unknown", "timeout"),
                (83, "tcp", None, None),
                (84, "tcp", "open", "connected"),
            ],
            status="cancelled",
        )
        response = client.get(
            "/api/network/comparisons",
            params={
                "before_run_id": before,
                "after_run_id": after,
                "page_size": 2,
            },
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["total"] == 5
        assert result["counts"]["endpoint"]["changed"] == 1
        assert result["counts"]["endpoint"]["incomparable"] == 3
        by_port = {row["port"]: row for row in result["rows"]}
        assert by_port[80]["fields"]["endpoint"]["status"] == "changed"
        assert by_port[80]["before"]["observation_id"] == f"{before}:0"
        assert by_port[80]["after"]["observation_id"] == f"{after}:0"
        assert by_port[81]["fields"]["endpoint"]["reason"] == "after_not_selected"
        second = client.get(
            "/api/network/comparisons",
            params={
                "before_run_id": before,
                "after_run_id": after,
                "page_size": 2,
                "page": 2,
            },
        ).json()
        by_port.update({row["port"]: row for row in second["rows"]})
        assert by_port[82]["fields"]["endpoint"]["reason"] == "after_silent"
        assert by_port[83]["fields"]["endpoint"]["reason"] == "after_cancelled"
        assert by_port[83]["after"]["observation_id"] is None
        assert result["counts"]["endpoint"]["first_observed"] == 1


def service(revision, *, version="2.0", os_rule="os-family-v1", object_id="gateway-fixture"):
    return dict(
        service_evidence=dict(
            service="http",
            protocol_version="1.1",
            product="product-fixture",
            version=version,
            kind="http_response_headers",
            rule_revision=revision,
            reason="reported",
            summary="PAYLOAD_FIXTURE DO NOT EXPORT <script>visible_test()</script>",
            http_status=200,
            declared_os_family="Linux",
            os_rule_revision=os_rule,
        ),
        os_subject=dict(layer="proxy", object_id=object_id),
    )


def fixture_source(alias):
    with session_scope() as session:
        source = NetworkSource(
            id=uuid4().hex,
            name="source-fixture-secret",
            environment="env-fixture",
            location="site-fixture",
            dns_queries=0,
            kind="csv",
            entries=[dict(address="10.40.8.12", address_family=4, hostname=alias)],
        )
        session.add(source)
        return source.id


def test_history_rules_location_transport_and_sources(app):
    with TestClient(app) as client:
        pair = [
            (53, "tcp", "open", "connected", service("http-v1")),
            (53, "udp", "open", "dns_response"),
        ]
        before = seed_run(pair, source_ids=[fixture_source("oldname.private.test")])
        after = seed_run(
            [
                (53, "tcp", "open", "connected", service("http-v2")),
                (53, "udp", "refused", "connection_refused"),
            ],
            source_ids=[fixture_source("newname.private.test")],
        )
        moved = seed_run(pair, location="other-site")
        os_drift = seed_run(
            [
                (
                    53,
                    "tcp",
                    "open",
                    "connected",
                    service("http-v1", version="3.0", os_rule="os-family-v2"),
                )
            ]
        )
        object_drift = seed_run(
            [(53, "tcp", "open", "connected", service("http-v1", object_id="replacement-fixture"))]
        )

        def rows(right):
            return client.get(
                "/api/network/comparisons", params=dict(before_run_id=before, after_run_id=right)
            ).json()["rows"]

        tcp, udp = rows(after)
        assert tcp["protocol"] == "tcp" and udp["protocol"] == "udp"
        assert tcp["aliases_changed"]
        assert tcp["before"]["provenance"][0]["alias"] == "oldname.private.test"
        assert tcp["after"]["provenance"][0]["alias"] == "newname.private.test"
        assert tcp["fields"]["service"]["reason"] == "service_rule_changed"
        assert tcp["fields"]["endpoint"]["status"] == "unchanged"
        assert tcp["fields"]["os_family"]["status"] == "unchanged"
        assert udp["fields"]["endpoint"]["status"] == "changed"
        assert {r["fields"]["endpoint"]["reason"] for r in rows(moved)} == {"location_changed"}
        assert rows(os_drift)[0]["fields"]["os_family"]["reason"] == "os_rule_changed"
        assert rows(os_drift)[0]["fields"]["version"]["status"] == "changed"
        assert rows(object_drift)[0]["fields"]["version"]["reason"] == "object_unconfirmed"


def test_full_report_and_two_explicit_same_ip_entry_links(app, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Saved history and manual links must never contact the target")

    monkeypatch.setattr(network_scan, "_observe", unexpected)
    with TestClient(app) as client:
        src = fixture_source("host-fixture.private.test")
        before = seed_run(
            [(p, "tcp", "open", "connected", service("http-v1")) for p in range(8080, 8085)],
            source_ids=[src],
        )
        after = seed_run([(p, "tcp", "refused", "connection_refused") for p in range(8080, 8085)])
        params = dict(run_id=before, after_run_id=after)
        assert client.get("/api/projects").json() == []
        exact = client.get(
            "/api/network/reports", params=params | {"exact_addresses": "true"}
        ).json()
        assert exact["items"][-1]["address"] == "10.40.8.12"
        assert exact["count"] == 5
        with session_scope() as session:
            project = Project(name="project-private.test")
            target = Target(
                name="web",
                base_url="http://10.40.8.12",
                type="web",
                status="active",
                owner="fixture",
            )
            session.add_all((project, target))
            session.flush()
            ids = []
            for host in ("blue.private.test", "green.private.test"):
                entry = ProjectEntry(
                    project_id=project.id,
                    target_id=target.id,
                    name=host,
                    entry_url=f"http://{host}/?token=PRIVATE_FIXTURE",
                    origin=f"http://{host}",
                    target_base_url=target.base_url,
                )
                session.add(entry)
                session.flush()
                ids.append(entry.id)
            project_id = project.id
        path = f"/api/network/runs/{before}/endpoints/0/web-links"
        original = client.get(f"/api/network/runs/{before}").json()
        for n, entry_id in enumerate(ids, 1):
            response = client.put(f"{path}/{entry_id}")
            assert len(response.json()) == n
            assert response.json()[-1]["href"] == f"/projects/{project_id}#entry-{entry_id}"
            assert client.put(f"{path}/{entry_id}").json() == response.json()

        small = client.get(
            "/api/network/comparisons",
            params=dict(
                before_run_id=before,
                after_run_id=after,
                page_size=2,
            ),
        ).json()
        assert small["total"] == 5 and len(small["rows"]) == 2
        page = client.get(
            "/network/comparisons", params={"before_run_id": before, "after_run_id": after}
        )
        report_link = f"/network/report-file?run_id={before}&amp;after_run_id={after}"
        for fmt in ("json", "csv", "html"):
            assert f'href="{report_link}&amp;format={fmt}" hx-boost="false"' in page.text
            assert (
                f'href="{report_link}&amp;format={fmt}&amp;exact_addresses=true" hx-boost="false"'
                in page.text
            )
        exports = {
            fmt: client.get("/api/network/reports", params=params | dict(format=fmt))
            for fmt in ("json", "csv", "html")
        }
        assert {x.status_code for x in exports.values()} == {200}
        for fmt, exported in exports.items():
            download = client.get("/network/report-file", params=params | dict(format=fmt))
            assert (
                download.headers["Content-Disposition"] == exported.headers["Content-Disposition"]
            )
            assert download.content == exported.content
        assert len({x.headers["X-Network-Snapshot"] for x in exports.values()}) == 1
        report = exports["json"].json()
        header, *records = csv.DictReader(io.StringIO(exports["csv"].text))
        assert json.loads(header["record"])["snapshot_id"] == report["snapshot_id"]
        assert [json.loads(row["record"]) for row in records] == report["items"]
        assert exports["html"].text.count("data-network-row") == report["count"] == 5
        assert report["items"][0]["before"]["address"] == report["items"][-1]["after"]["address"]
        assert len(report["items"][0]["before"]["web_links"]) == 2
        for exported in exports.values():
            for marker in (
                "10.40.8.12",
                ".private.test",
                "PRIVATE_FIXTURE",
                "PAYLOAD_FIXTURE",
                "env-fixture",
                "site-fixture",
                "gateway-fixture",
                "product-fixture",
                "/projects/",
            ):
                assert marker not in exported.text
        assert client.delete(f"{path}/{ids[0]}").json()[0]["entry_id"] == ids[1]
        assert client.delete(f"{path}/{ids[0]}").json()[0]["entry_id"] == ids[1]
        assert client.get(f"/api/network/runs/{before}").json() == original
