"""Compare saved service declarations with explicitly scoped owner records."""

import sys
from datetime import timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from app.core.errors import ConflictError, InputValidationError, ResourceNotFoundError
from app.db.bootstrap import session_scope
from app.models.mixins import utc_now
from app.models.network import NetworkObservation, NetworkRun, NetworkSystemRecord
from app.schemas.network import (
    NetworkPreviewView,
    NetworkServiceEvidence,
    OSAssessment,
    SystemComparison,
    SystemRecord,
    SystemRecordImport,
    SystemSubject,
)
from app.services.network_sources import content_digest
from app.services.project_transactions import atomic_import


def local_system_record(environment, address, object_id, layer, source) -> SystemRecord:
    if layer not in ("host", "container"):
        raise InputValidationError("本地系统记录的层次须为 host 或 container。")
    if layer == "host" and any(
        Path(marker).is_file() for marker in ("/.dockerenv", "/run/.containerenv")
    ):
        raise InputValidationError("当前进程位于容器，请指定容器层次。")
    return SystemRecord(
        schema_version="system-record-v1",
        environment=environment,
        address=address,
        object_id=object_id,
        layer=layer,
        observed_at=utc_now(),
        source=source,
        family={"linux": "Linux", "win32": "Windows", "darwin": "macOS"}.get(
            sys.platform, "unknown"
        ),
    )


def import_system_record(run_id: int, position: int, request: SystemRecordImport) -> None:
    record = request.record
    with session_scope() as session, atomic_import(session):
        row = session.get(NetworkObservation, (run_id, position))
        if row is None or row.observed_at is None:
            raise ResourceNotFoundError("所选运行中没有这条已完成的端点观察。")
        run = session.get(NetworkRun, run_id)
        plan = NetworkPreviewView.model_validate(run.preview)
        endpoint = plan.frozen_endpoints()[position]
        if record.environment != plan.environment or str(record.address) != endpoint.address:
            raise InputValidationError("系统记录的环境和实际地址须与所选端点相同。")
        if request.same_object:
            subject = SystemSubject(object_id=record.object_id, layer=record.layer).model_dump()
            if row.os_subject is not None and row.os_subject != subject:
                raise ConflictError("此观察已经关联到另一对象或层次。可将此记录单独作为参考导入。")
            row.os_subject = subject
        payload = record.model_dump(mode="json")
        canonical = payload.copy()
        if record.observed_at:
            canonical["observed_at"] = record.observed_at.astimezone(timezone.utc).isoformat()
        digest = content_digest(canonical)
        existing = session.scalar(
            select(NetworkSystemRecord.id).filter_by(
                run_id=run_id, position=position, content_sha256=digest
            )
        )
        if existing is None:
            session.add(
                NetworkSystemRecord(
                    run_id=run_id, position=position, content_sha256=digest, payload=payload
                )
            )


def assess_os(evidence: NetworkServiceEvidence | None, subject, records) -> OSAssessment:
    family = (evidence.declared_os_family if evidence else None) or "unknown"
    comparisons = []
    status = "insufficient"
    for row in records:
        record = SystemRecord.model_validate(row.payload)
        result = "reference"
        if subject is None or (subject["object_id"], subject["layer"]) != (
            record.object_id,
            record.layer,
        ):
            reason = "unlinked_object"
        elif record.observed_at is None:
            reason = "time_unknown"
        elif evidence is None:
            reason = "family_unknown"
        elif abs(evidence.observed_at - record.observed_at) > timedelta(hours=24):
            reason = "outside_24h"
        elif "unknown" in (record.family, family):
            reason = "family_unknown"
        else:
            reason = "same_object_24h"
            result = "consistent" if family == record.family else "conflict"
            if status != "conflict":
                status = result
        comparisons.append(
            SystemComparison(
                record=record, imported_at=row.imported_at, result=result, reason=reason
            )
        )
    return OSAssessment(
        family=family,
        rule_revision=evidence.os_rule_revision if evidence else None,
        reason="no_explicit_family" if family == "unknown" else "explicit_service_declaration",
        subject=subject,
        comparisons=comparisons,
        status=status,
        inferred_from_service=int(family != "unknown"),
        declared_sources=len(
            {item.record.source for item in comparisons if item.record.family != "unknown"}
        ),
    )
