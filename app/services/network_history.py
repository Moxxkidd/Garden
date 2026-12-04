"""Build one ordered history projection from saved observations and source snapshots."""

from collections import Counter
from ipaddress import ip_address

from sqlalchemy import select

from app.core.errors import ConflictError, InputValidationError
from app.db.bootstrap import session_scope
from app.models.network import ACTIVE_NETWORK_RUN_STATUSES, NetworkSource
from app.schemas.network import NetworkEndpointResult
from app.services.network_scan import read_run, run_view
from app.services.network_web_links import run_links
from app.services.project_transactions import ensure_read_snapshot

ADDRESS_LIMITATION = "地址历史只代表该环境中的地址记录。别名与来源变化须结合地址重新分配核对对象。"
VALID_STATES = {"open", "refused"}
FIELDS = ("endpoint", "service", "protocol_version", "product", "version", "os_family")


def _key(item: NetworkEndpointResult):
    address = ip_address(item.address)
    return (address.version, int(address), item.protocol, item.port)


def _run_snapshot(session, run_id):
    stored = read_run(session, run_id)
    if stored.status in ACTIVE_NETWORK_RUN_STATUSES:
        raise ConflictError("请等待该网络运行结束后再比较或导出。")
    run = run_view(stored, stored.remaining_seconds)
    scope = run.preview.scope
    links = run_links(session, run_id)
    provenance = {}
    if scope and scope.source_ids:
        sources = session.scalars(
            select(NetworkSource)
            .where(NetworkSource.id.in_(scope.source_ids))
            .order_by(NetworkSource.imported_at, NetworkSource.id)
        )
        for source in sources:
            for entry in source.entries:
                address = str(ip_address(entry["address"]))
                provenance.setdefault(address, []).append(
                    dict(
                        source_id=source.id,
                        source=source.name,
                        kind=source.kind,
                        alias=entry.get("hostname"),
                        observed_at=entry.get("observed_at"),
                    )
                )
    metadata = dict(
        run_id=run.id,
        status=run.status,
        reason=run.reason,
        environment=run.preview.environment,
        location=run.preview.location,
        finished_at=run.model_dump(mode="json", include={"finished_at"})["finished_at"],
        scope=dict(
            address_count=run.preview.address_count,
            candidate_count=scope.candidate_count if scope else 1,
            cidr=scope.selection.get("cidr") if scope else None,
            skipped=dict(Counter(item.reason for item in scope.skipped)) if scope else {},
        ),
        coverage=dict(
            planned=run.planned,
            attempted=run.attempted,
            valid=sum(_valid(item) for item in run.endpoints),
            unknown=run.unknown,
            not_checked=run.not_checked,
        ),
    )
    endpoints = {
        _key(item): item.model_dump(mode="json", exclude={"environment", "location"})
        | dict(
            observation_id=f"{run.id}:{item.position}" if item.observed_at else None,
            href=f"/network/runs/{run.id}#endpoint-{item.position}" if item.observed_at else None,
            provenance=provenance.get(str(ip_address(item.address)), []),
            web_links=links.get(item.position, []),
        )
        for item in run.endpoints
    }
    return metadata, dict(sorted(endpoints.items()))


def _valid(item: NetworkEndpointResult) -> bool:
    return bool(item.observed_at and item.evidence_type and item.state in VALID_STATES)


def _has_valid(item):
    return bool(
        item and item["observation_id"] and item["evidence_type"] and item["state"] in VALID_STATES
    )


def _gap(side, item, run):
    if item is None:
        return f"{side}_not_selected"
    if run["status"] == "cancelled" and item["reason"] in {
        "user_cancelled",
        "runtime_stopped",
        None,
    }:
        return f"{side}_cancelled"
    if item["reason"] == "timeout":
        return f"{side}_silent"
    return f"{side}_" + ("not_checked" if item["state"] == "not_checked" else "unknown")


def _field(before, after, reason=None, *, first=False):
    if reason:
        status = "incomparable"
    elif first:
        status, reason = "first_observed", "first_observed"
    else:
        status, reason = ("unchanged" if before == after else "changed"), "comparable"
    return dict(status=status, reason=reason, before=before, after=after)


def _subject(item):
    return item["os_assessment"]["subject"]


def _fields(before, after, left_run, right_run):
    left_valid, right_valid = _has_valid(before), _has_valid(after)
    scope_reason = None
    if left_run["environment"] != right_run["environment"]:
        scope_reason = "environment_changed"
    elif left_run["location"] != right_run["location"]:
        scope_reason = "location_changed"

    transport_reason = scope_reason
    first = before is None and right_valid
    if not transport_reason and not first:
        if not right_valid:
            transport_reason = _gap("after", after, right_run)
        elif not left_valid:
            transport_reason = _gap("before", before, left_run)
        elif before["dns_name"] != after["dns_name"]:
            transport_reason = "dns_question_changed"
    fields = dict(
        endpoint=_field(
            before["state"] if before else None,
            after["state"] if after else None,
            transport_reason,
            first=first,
        )
    )

    left = (before or {}).get("service_evidence") or {}
    right = (after or {}).get("service_evidence") or {}
    matched_subject = before and after and _subject(before) and _subject(before) == _subject(after)
    service_reason = transport_reason
    if not service_reason:
        if (
            left.get("rule_revision")
            and right.get("rule_revision")
            and left["rule_revision"] != right["rule_revision"]
        ):
            service_reason = "service_rule_changed"
        elif not left.get("service") or not right.get("service"):
            service_reason = "service_evidence_missing"
        elif not matched_subject:
            service_reason = "object_unconfirmed"
    for field in FIELDS[1:-1]:
        a, b = left.get(field), right.get(field)
        reason = service_reason
        if not reason and field != "service" and left["service"] != right["service"]:
            reason = "service_kind_changed"
        fields[field] = _field(
            a, b, reason or ("field_evidence_missing" if a is None or b is None else None)
        )

    a, b = (item["os_assessment"] if item else {} for item in (before, after))
    os_reason = transport_reason
    if not os_reason:
        if (
            a.get("rule_revision")
            and b.get("rule_revision")
            and a["rule_revision"] != b["rule_revision"]
        ):
            os_reason = "os_rule_changed"
        elif a.get("family") in {None, "unknown"} or b.get("family") in {None, "unknown"}:
            os_reason = "os_evidence_missing"
        elif left.get("kind") != right.get("kind"):
            os_reason = "os_source_changed"
        elif not matched_subject:
            os_reason = "object_unconfirmed"
    fields["os_family"] = _field(a.get("family"), b.get("family"), os_reason)
    return fields


def _aliases(item):
    return {row["alias"] for row in item["provenance"] if row["alias"]}


def history_snapshot(before_run_id: int, after_run_id: int | None = None):
    """Each response uses one DB read transaction, including links and owner records."""
    if before_run_id == after_run_id:
        raise InputValidationError("请选择两个不同的网络运行。")
    with session_scope() as session:
        ensure_read_snapshot(session)
        before, left = _run_snapshot(session, before_run_id)
        if after_run_id is None:
            return dict(dataset="observations", runs=[before], rows=list(left.values()))
        after, right = _run_snapshot(session, after_run_id)

    rows = []
    counts = {field: Counter() for field in FIELDS}
    for key in sorted(left.keys() | right.keys()):
        a, b = left.get(key), right.get(key)
        point = a or b
        fields = _fields(a, b, before, after)
        for field, result in fields.items():
            counts[field][result["status"]] += 1
        rows.append(
            dict(
                address=point["address"],
                protocol=point["protocol"],
                port=point["port"],
                before_run_id=before_run_id,
                after_run_id=after_run_id,
                before=a,
                after=b,
                fields=fields,
                aliases_changed=bool(
                    a
                    and b
                    and before["environment"] == after["environment"]
                    and before["location"] == after["location"]
                    and _aliases(a) != _aliases(b)
                ),
            )
        )
    return dict(
        dataset="comparisons",
        runs=[before, after],
        comparison_id=f"{before_run_id}:{after_run_id}",
        rows=rows,
        counts={
            field: dict.fromkeys(("changed", "unchanged", "first_observed", "incomparable"), 0)
            | values
            for field, values in counts.items()
        },
        limitations=[ADDRESS_LIMITATION],
    )


def comparison_page(before_run_id, after_run_id, page, page_size):
    snapshot = history_snapshot(before_run_id, after_run_id)
    rows = snapshot["rows"]
    start = (page - 1) * page_size
    return snapshot | dict(
        total=len(rows), page=page, page_size=page_size, rows=rows[start : start + page_size]
    )
