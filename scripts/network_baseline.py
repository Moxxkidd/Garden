"""Capture or independently score Garden's fixed loopback network corpus."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REVISION = "garden-network-fixtures-v1"
FIELDS = ("endpoint", "service", "version", "os_family")
KNOWN = ("correct", "incorrect", "unknown", "not_attempted")


def write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def process_context():
    administrator = None
    if sys.platform == "win32":
        import ctypes

        administrator = bool(ctypes.windll.shell32.IsUserAnAdmin())
    npcap = None
    if sys.platform == "win32":
        drivers = Path(os.environ["SystemRoot"]) / "System32" / "drivers"
        npcap = any((drivers / name).is_file() for name in ("npcap.sys", "npf.sys"))
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    return dict(
        git_sha=sha,
        dirty=bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
        system=platform.system(),
        release=platform.release(),
        architecture=platform.machine(),
        macos_version=platform.mac_ver()[0] or None,
        python=platform.python_version(),
        sqlite=sqlite3.sqlite_version,
        uid=os.getuid() if hasattr(os, "getuid") else None,
        administrator=administrator,
        nmap_on_path=shutil.which("nmap") is not None,
        npcap_driver_present=npcap,
        dependencies={
            name: version(name) for name in ("fastapi", "httpx", "sqlalchemy", "dnspython")
        },
    )


def open_client(output):
    from fastapi.testclient import TestClient

    home = output.resolve() / "runtime"
    home.mkdir()
    os.environ.update(
        GARDEN_HOME=str(home),
        GARDEN_DATABASE_URL=f"sqlite+pysqlite:///{home / 'garden.db'}",
        GARDEN_CLI_RUNTIME="0",
        GARDEN_ALLOW_PRIVATE_TARGETS="false",
        GARDEN_ALLOW_NON_LOCAL_TARGETS="false",
        GARDEN_LOG_LEVEL="WARNING",
    )
    os.environ.pop("GARDEN_RUNTIME_TOKEN", None)
    from app.core.settings import get_settings
    from app.db.bootstrap import upgrade_database
    from app.main import create_app

    upgrade_database(get_settings().database_url)
    return TestClient(create_app())


def capture(args):
    from scripts.network_baseline_cases import collect

    result = dict(
        schema_version="network-observations-v1",
        input_revision=REVISION,
        command=[sys.executable, "-m", "scripts.network_baseline", *sys.argv[1:]],
        runner=process_context(),
        cases={},
        platform={},
        runs={},
    )
    result["input_sha256"] = digest(ROOT / "scripts/network_baseline_cases.py")
    try:
        with open_client(args.output) as client:
            collect(client, result, args.output, args.nmap)
    finally:
        write_json(args.output / "network-observations.json", result)
    return 0


def ratio(numerator, denominator):
    return dict(
        numerator=numerator,
        denominator=denominator,
        value=numerator / denominator if denominator else None,
    )


def score(truth, snapshot, system_record):
    if truth["input_revision"] != snapshot["input_revision"]:
        raise ValueError("语料输入修订与快照不一致")
    if snapshot["cases"].keys() - truth["cases"].keys():
        raise ValueError("快照中出现语料未声明的案例")
    raw_rows = []
    coverage = Counter()
    for case, item in truth["cases"].items():
        actual = snapshot["cases"].get(case, {})
        observation = actual.get("observation") or {}
        planned = item["planned"]
        attempted = bool(observation.get("attempts"))
        if planned:
            coverage["planned"] += 1
            coverage["attempted"] += attempted
        values = dict(
            endpoint=observation.get("state"),
            service=(observation.get("service_evidence") or {}).get("service"),
            version=(observation.get("service_evidence") or {}).get("version"),
            os_family=(observation.get("os_assessment") or {}).get("family"),
        )
        for field, expected in item["expected"].items():
            if expected == "$local_family":
                expected = system_record["family"]
            value = values[field]
            determinate = value not in {None, "unknown", "not_checked", "pending", "in_progress"}
            if expected == "$unknown":
                result = (
                    "false_assertion"
                    if determinate
                    else "kept_unknown"
                    if attempted
                    else "not_attempted"
                )
                truth_kind = "expected_unknown"
            elif expected is None:
                result, truth_kind = "no_truth", "unavailable"
            else:
                truth_kind = "known"
                if not attempted:
                    result = "not_attempted"
                elif not determinate:
                    result = "unknown"
                else:
                    result = "correct" if value == expected else "incorrect"
            raw_rows.append(
                dict(
                    case_id=case,
                    split=item["split"],
                    field=field,
                    expected=expected,
                    value=value,
                    truth=truth_kind,
                    result=result,
                    attempted=attempted,
                    planned=planned,
                    reason=observation.get("reason"),
                    required=field in item.get("required", []),
                )
            )

    fields = {}
    for field in FIELDS:
        rows = [row for row in raw_rows if row["field"] == field]
        known = Counter(row["result"] for row in rows if row["truth"] == "known")
        negatives = Counter(row["result"] for row in rows if row["truth"] == "expected_unknown")
        fields[field] = dict(
            known_total=sum(known.values()),
            counts={key: known[key] for key in KNOWN},
            determinate_accuracy=ratio(known["correct"], known["correct"] + known["incorrect"]),
            unknown_rate=ratio(known["unknown"], sum(known.values())),
            not_attempted_rate=ratio(known["not_attempted"], sum(known.values())),
            expected_unknown=dict(
                total=sum(negatives.values()),
                kept_unknown=negatives["kept_unknown"],
                false_assertions=negatives["false_assertion"],
                not_attempted=negatives["not_attempted"],
            ),
            no_truth=sum(row["truth"] == "unavailable" for row in rows),
        )
    failures = [
        dict(case_id=row["case_id"], field=row["field"], result=row["result"])
        for row in raw_rows
        if row["result"] in {"false_assertion", "incorrect"}
        or row["required"]
        and row["result"] not in {"kept_unknown", "correct"}
    ]
    for case, item in truth["cases"].items():
        actual = snapshot["cases"].get(case, {})
        facts = actual | {"attempted": bool((actual.get("observation") or {}).get("attempts"))}
        for field, expected in item.get("checks", {}).items():
            if facts.get(field) != expected:
                failures.append(
                    dict(case_id=case, check=field, expected=expected, actual=facts.get(field))
                )
    platform_checks = platform_results(snapshot)
    failures.extend(dict(check=k) for k, passed in platform_checks.items() if passed is False)
    return dict(
        platform_checks=platform_checks,
        schema_version="network-quality-v1",
        input_revision=truth["input_revision"],
        corpus_revision=truth["corpus_revision"],
        coverage=ratio(coverage["attempted"], coverage["planned"]),
        fields=fields,
        rows=raw_rows,
        failures=failures,
    )


def platform_results(snapshot):
    native = snapshot["platform"]
    linux = snapshot["runner"]["system"] == "Linux"
    sources = native.get("sources", {})
    cancel = native.get("cancel", {})
    ipv6 = native.get("ipv6", {})
    return dict(
        saved_observation=native.get("primary", {}).get("read_back") is True,
        csv=bool(sources.get("csv", {}).get("entries")) and sources.get("ui_csv_form") is True,
        neighbor=sources.get("neighbors_status") == (201 if linux else 400)
        and sources.get("ui_neighbor_form") is linux
        and (linux or sources.get("ui_limitation") is True),
        cancel=cancel.get("status") == "cancelled"
        and cancel.get("run_id") == cancel.get("replay")
        and cancel.get("states") == ["open", "unknown", "not_checked"]
        and cancel.get("reasons") == ["connected", "user_cancelled", "user_cancelled"]
        and cancel.get("counters") == [1, 1, 0],
        ipv6=(
            None
            if ipv6.get("status") == "unverified"
            else ipv6.get("status") == "open" and ipv6.get("received") == 1
        ),
    )


def score_command(args):
    files = (args.truth, args.snapshot, args.system_record)
    result = score(*(json.loads(path.read_text(encoding="utf-8")) for path in files))
    result["inputs_sha256"] = {
        name: digest(path)
        for name, path in zip(("truth", "snapshot", "system_record"), files, strict=True)
    }
    write_json(args.output, result)
    print(
        json.dumps(
            dict(fields=result["fields"], coverage=result["coverage"], failures=result["failures"]),
            ensure_ascii=False,
        )
    )
    return int(bool(result["failures"]))


def benchmark(args):
    from scripts.network_baseline_perf import measure

    result = dict(
        schema_version="network-resources-v1",
        runner=process_context(),
        command=[sys.executable, "-m", "scripts.network_baseline", *sys.argv[1:]],
        samples={},
    )
    try:
        with open_client(args.output) as client:
            measure(client, result, args.output)
    finally:
        write_json(args.output / "network-resources.json", result)
    return 0


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    observe = commands.add_parser("capture")
    observe.add_argument("--output", type=Path, required=True)
    observe.add_argument(
        "--nmap", type=Path, help="Optional Nmap executable for two fixture TCP ports."
    )
    compute = commands.add_parser("score")
    compute.add_argument("--snapshot", type=Path, required=True)
    compute.add_argument("--truth", type=Path, required=True)
    compute.add_argument("--system-record", type=Path, required=True)
    compute.add_argument("--output", type=Path, required=True)
    perf = commands.add_parser("benchmark")
    perf.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    if args.command != "score":
        args.output.mkdir(parents=True, exist_ok=True)
    return {"capture": capture, "score": score_command, "benchmark": benchmark}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
