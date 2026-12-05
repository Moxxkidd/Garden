"""Run the installed Garden through a two-round, loopback-only inventory."""

import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import httpx

from scripts.network_baseline import digest, write_json
from scripts.network_baseline_cases import (
    ADDRESS,
    HEALTH,
    api,
    bind,
    endpoint,
    port,
    serve_dns,
    serve_service,
    start,
    wait_run,
)

ENVIRONMENT = "candidate-inventory"
KNOWN = b"HTTP/1.1 200 OK\r\nServer: FixtureHTTP/1.4 (Linux)\r\nContent-Length: 0\r\n\r\n"
HIDDEN = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
REPORT_LABELS = (
    "network-report-v1",
    "端点变化 1",
    "不可比 1",
    "后轮未选",
    "OS Linux",
    "OS unknown",
)


def connect(home):
    state = json.loads((home / "runtime/server.json").read_text(encoding="utf-8"))
    return httpx.Client(
        base_url=f"http://{ADDRESS}:{state['port']}",
        headers={"Authorization": f"Bearer {state['session_token']}"},
        trust_env=False,
    )


def inventory(client, location, *, observe=None, save):
    """Use the same fixtures and output checks for CLI/API and native desktop journeys."""
    with ExitStack() as stack, ThreadPoolExecutor(max_workers=3) as executor:
        changing = bind(stack)
        hidden = bind(stack)
        dns = bind(stack, kind=socket.SOCK_DGRAM)
        for server in (changing, hidden, dns):
            server.settimeout(30)
        changing_port, hidden_port, dns_port = map(port, (changing, hidden, dns))
        specs = [endpoint(server, service="http") for server in (changing, hidden)]
        specs.append(endpoint(dns, protocol="udp", dns_name=HEALTH))
        if observe is None:
            source = api(
                client,
                "POST",
                "sources/previews",
                dict(
                    kind="explicit",
                    name="candidate",
                    address=ADDRESS,
                    environment=ENVIRONMENT,
                    location=location,
                ),
            )
            api(client, "POST", "sources", dict(preview_id=source["id"]))

            def observe(selected):
                plan = api(
                    client,
                    "POST",
                    "previews",
                    dict(
                        environment=ENVIRONMENT,
                        location=location,
                        cidr=ADDRESS + "/32",
                        endpoints=selected,
                    ),
                )
                assert plan["scope"]["target_connections"] == 0
                return start(client, plan)

        first_known = executor.submit(serve_service, changing, "http", KNOWN)
        first_hidden = executor.submit(serve_service, hidden, "http", HIDDEN)
        first_dns = executor.submit(serve_dns, dns, True)
        before = wait_run(client, observe(specs))
        counts = [first_known.result(), first_hidden.result(), first_dns.result()]
        changing.close()
        second_hidden = executor.submit(serve_service, hidden, "http", HIDDEN)
        after = wait_run(client, observe(specs[:2]))
        counts.append(second_hidden.result())
        assert before["status"] == after["status"] == "completed"
        assert before["attempted"] == 3 and after["attempted"] == 2
        first = {item["port"]: item for item in before["endpoints"]}
        second = {item["port"]: item for item in after["endpoints"]}
        assert first[changing_port]["state"] == "open"
        assert second[changing_port]["state"] == "refused"
        assert first[dns_port]["reason"] == "dns_response" and dns_port not in second
        known = first[changing_port]
        assert known["service_evidence"]["version"] == "1.4"
        assert known["os_assessment"]["family"] == "Linux"
        assert known["os_assessment"]["independently_verified"] == 0
        assert first[hidden_port]["service_evidence"]["version"] is None
        assert first[hidden_port]["os_assessment"]["family"] == "unknown"
        ids = before["id"], after["id"]
        comparison = api(client, "GET", f"comparisons?before_run_id={ids[0]}&after_run_id={ids[1]}")
        rows = {row["port"]: row["fields"]["endpoint"] for row in comparison["rows"]}
        assert rows[changing_port]["status"] == "changed"
        assert rows[dns_port]["reason"] == "after_not_selected"
        report_path = save(*ids)
        report = report_path.read_text(encoding="utf-8")
        assert all(label in report for label in REPORT_LABELS)
        assert ADDRESS not in report and "FixtureHTTP" not in report and ENVIRONMENT not in report
        return dict(
            platform=platform.platform(),
            location=location,
            nmap_present=shutil.which("nmap") is not None,
            runs=ids,
            states={key: rows[key] for key in rows},
            os={
                kind: first[value]["os_assessment"]
                for kind, value in (("declared", changing_port), ("unknown", hidden_port))
            },
            fixture_receipts=counts,
            report_sha256=digest(report_path),
        )


def cli_inventory(home, evidence, location):
    env = {**os.environ, "GARDEN_HOME": str(home), "GARDEN_CLI_RUNTIME": "1"}

    def garden(*args):
        return subprocess.check_output(["garden", *args], env=env, timeout=60)

    def save(before, after):
        args = ("network", "export", str(before), "--after-run-id", str(after))
        for format in ("json", "csv", "html"):
            (evidence / f"network-report.{format}").write_bytes(garden(*args, "--format", format))
        return evidence / "network-report.html"

    evidence.mkdir(parents=True, exist_ok=True)
    garden("db", "upgrade")
    try:
        garden("network", "runs")
        with connect(home) as client:
            result = inventory(client, location, save=save)
            for identifier in result["runs"]:
                assert json.loads(garden("network", "show", str(identifier))) == api(
                    client, "GET", f"runs/{identifier}"
                )
    finally:
        garden("stop")
    assert not (home / "runtime/server.json").exists()
    result.update(engine_stopped=True, version=garden("--version").decode().strip())
    write_json(evidence / "journey.json", result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--location", required=True)
    args = parser.parse_args()
    cli_inventory(args.home.resolve(), args.evidence.resolve(), args.location)


if __name__ == "__main__":
    main()
