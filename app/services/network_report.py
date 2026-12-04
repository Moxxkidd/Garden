"""Render a network-report-v1 snapshot with report-local aliases."""

import csv
import io
from typing import Literal

from app.core.version import project_version
from app.redaction.display import redact_display_text
from app.services.asset_export import _csv_cell
from app.services.delivery_files import TEMPLATES, write_json
from app.services.network_history import ADDRESS_LIMITATION, history_snapshot
from app.services.network_sources import content_digest

ReportFormat = Literal["json", "csv", "html"]
MEDIA_TYPES = {"json": "application/json", "csv": "text/csv", "html": "text/html"}


def _delivery_snapshot(snapshot, exact_addresses):
    aliases = {}

    def alias(kind, value):
        if value is None:
            return None
        names = aliases.setdefault(kind, {})
        return names.setdefault(value, f"{kind}-{len(names) + 1}")

    def address(value):
        return value if exact_addresses else alias("address", value)

    def software(kind, value):
        if exact_addresses and value is not None:
            return redact_display_text(value)
        return alias(kind, value)

    def observation(item):
        if item is None:
            return None
        # Select only known structured fields. Raw summaries and Web URLs stay local.
        evidence = item["service_evidence"]
        service = None
        if evidence:
            service = {
                key: evidence[key]
                for key in (
                    "source_run_id",
                    "observed_at",
                    "kind",
                    "rule_revision",
                    "reason",
                    "service",
                    "protocol_version",
                    "http_status",
                    "declared_os_family",
                    "os_rule_revision",
                )
            }
            service.update(
                product=software("product", evidence["product"]),
                version=software("version", evidence["version"]),
            )
        os_info = item["os_assessment"]
        subject = os_info["subject"]
        os_result = {
            key: os_info[key]
            for key in (
                "family",
                "rule_revision",
                "reason",
                "status",
                "inferred_from_service",
                "declared_sources",
                "independently_verified",
            )
        }
        os_result["subject"] = (
            dict(layer=subject["layer"], object_id=alias("object", subject["object_id"]))
            if subject
            else None
        )
        os_result["comparisons"] = [
            dict(
                result=c["result"],
                reason=c["reason"],
                imported_at=c["imported_at"],
                record=dict(
                    observed_at=c["record"]["observed_at"],
                    family=c["record"]["family"],
                    layer=c["record"]["layer"],
                    source=alias("source", c["record"]["source"]),
                    object_id=alias("object", c["record"]["object_id"]),
                ),
            )
            for c in os_info["comparisons"]
        ]
        return {
            k: item[k]
            for k in (
                "run_id",
                "position",
                "observation_id",
                "address_family",
                "protocol",
                "port",
                "state",
                "reason",
                "evidence_type",
                "claimed_at",
                "observed_at",
                "attempts",
                "datagrams_sent",
                "datagrams_received",
                "dns_rcode",
                "os_errno",
                "purpose",
                "expected_service",
            )
        } | dict(
            address=address(item["address"]),
            dns_name=alias("host", item["dns_name"]),
            service_evidence=service,
            os_assessment=os_result,
            provenance=[
                dict(
                    source_id=alias("source-ref", p["source_id"]),
                    source=alias("source", p["source"]),
                    kind=p["kind"],
                    alias=alias("host", p["alias"]),
                    observed_at=p["observed_at"],
                )
                for p in item["provenance"]
            ],
            web_links=[
                dict(
                    entry=alias("web-entry", link["entry_id"]),
                    project=alias("project", link["project_id"]),
                    origin=alias("web-origin", link["entry_origin"]),
                    linked_at=link["linked_at"],
                )
                for link in item["web_links"]
            ],
        )

    runs = [
        run
        | dict(
            environment=alias("environment", run["environment"]),
            location=alias("location", run["location"]),
            scope=run["scope"]
            | dict(
                cidr=run["scope"]["cidr"]
                if exact_addresses
                else alias("range", run["scope"]["cidr"]),
            ),
        )
        for run in snapshot["runs"]
    ]
    if snapshot["dataset"] == "observations":
        rows = [observation(row) for row in snapshot["rows"]]
    else:
        rows = []
        for row in snapshot["rows"]:
            before, after = observation(row["before"]), observation(row["after"])
            fields = row["fields"] | {
                key: row["fields"][key]
                | {side: software(key, row["fields"][key][side]) for side in ("before", "after")}
                for key in ("product", "version")
            }
            rows.append(
                row
                | dict(
                    address=address(row["address"]),
                    before=before,
                    after=after,
                    fields=fields,
                )
            )

    observations = (
        rows
        if snapshot["dataset"] == "observations"
        else [item for row in rows for item in (row["before"], row["after"]) if item is not None]
    )
    revisions = {
        evidence[key]
        for row in observations
        if (evidence := row["service_evidence"])
        for key in ("rule_revision", "os_rule_revision")
        if evidence[key]
    }
    document = dict(
        schema_version="network-report-v1",
        garden_version=project_version(),
        dataset=snapshot["dataset"],
        privacy="internal" if exact_addresses else "share",
        runs=runs,
        count=len(rows),
        counts=snapshot.get("counts", {}),
        comparison_id=snapshot.get("comparison_id"),
        source_revisions=sorted(revisions),
        limitations=[
            ADDRESS_LIMITATION,
            "静默、取消和未选范围保留为覆盖缺口。服务与 OS 为当次证据与声明。",
            "运行号与观察编号可在原 Garden 实例复核。",
        ],
    )
    document["snapshot_id"] = content_digest(dict(document, items=rows))
    return document, rows


def render_report(
    run_id: int, after_run_id: int | None, format: ReportFormat, exact_addresses: bool
):
    document, rows = _delivery_snapshot(history_snapshot(run_id, after_run_id), exact_addresses)
    output = io.StringIO(newline="")
    if format == "json":
        write_json(output, document, rows)
    elif format == "csv":
        keys = ("schema_version", "dataset", "privacy", "snapshot_id", "count")
        writer = csv.DictWriter(
            output,
            fieldnames=[
                *keys,
                "row_kind",
                "address",
                "protocol",
                "port",
                "record",
            ],
        )
        writer.writeheader()
        metadata = {key: document[key] for key in keys}
        writer.writerow({**metadata, "row_kind": "metadata", "record": _csv_cell(document)})
        for row in rows:
            values = {**metadata, "row_kind": "record", "record": row}
            values.update({key: row[key] for key in ("address", "protocol", "port")})
            writer.writerow({key: _csv_cell(value) for key, value in values.items()})
    else:
        output.write(
            TEMPLATES.get_template("network_offline.html").render(document=document, rows=rows)
        )
    return output.getvalue(), document["snapshot_id"]
