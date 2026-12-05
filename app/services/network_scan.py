"""Freeze selected endpoints and execute one ordered observation per eligible item."""

import socket
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from ipaddress import IPv4Address, IPv6Address, ip_address
from threading import Event
from time import monotonic
from uuid import uuid4

import dns.exception
import dns.message
import dns.rcode
from sqlalchemy import select, update
from sqlalchemy.orm import joinedload, selectinload

from app.core.errors import (
    ConflictError,
    InputValidationError,
    ResourceNotFoundError,
)
from app.core.logging import get_logger
from app.core.settings import Settings
from app.db.bootstrap import session_scope
from app.models.mixins import utc_now
from app.models.network import (
    ACTIVE_NETWORK_RUN_STATUSES,
    NetworkObservation,
    NetworkPreview,
    NetworkRun,
    NetworkSource,
)
from app.schemas.network import (
    NetworkEndpointResult,
    NetworkEndpointView,
    NetworkHostQuery,
    NetworkHostsView,
    NetworkPreviewRequest,
    NetworkPreviewView,
    NetworkRunView,
    NetworkScopeRequest,
    NetworkScopeView,
    NetworkServiceEvidence,
    NetworkSkippedEndpoint,
    NetworkStartView,
)
from app.services.collection_executor import executor_operation, submission_operation
from app.services.network_os import assess_os
from app.services.network_service_evidence import ServiceObservation, observe_service
from app.services.network_sources import NetworkSources, in_cidr
from app.services.project_transactions import ensure_read_snapshot
from app.services.scan_application import ScanDispatcher
from app.services.scan_network import TargetNetworkPolicy

logger = get_logger(__name__)
# Winsock can take just over two seconds to report a local connection refusal.
ITEM_TIMEOUT_SECONDS = 3 if sys.platform == "win32" else 2
BATCH_TIMEOUT_SECONDS = 60
MAX_ADDRESSES = 32
MAX_ENDPOINTS = 128


def _connect_tcp(
    address: IPv4Address | IPv6Address,
    port: int,
    timeout_seconds: float,
    observe: Callable[[socket.socket], ServiceObservation] | None = None,
) -> ServiceObservation | None:
    family = socket.AF_INET if address.version == 4 else socket.AF_INET6
    with socket.socket(family, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout_seconds)
        connection.connect((str(address), port))
        return observe(connection) if observe is not None else None


@dataclass
class EndpointEvidence:
    state: str = "unknown"
    reason: str = "timeout"
    datagrams_sent: int | None = None
    datagrams_received: int | None = None
    dns_rcode: str | None = None
    os_errno: int | None = None
    service_evidence: ServiceObservation | None = None


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _observe(endpoint: NetworkEndpointView, deadline: float) -> EndpointEvidence:
    result = EndpointEvidence()
    address = ip_address(endpoint.address)
    try:
        if endpoint.protocol == "tcp":
            if endpoint.purpose == "service":
                result.service_evidence = _connect_tcp(
                    address,
                    endpoint.port,
                    _remaining(deadline),
                    lambda connection: observe_service(
                        connection, endpoint, lambda: _remaining(deadline)
                    ),
                )
            else:
                _connect_tcp(address, endpoint.port, _remaining(deadline))
            result.state, result.reason = "open", "connected"
        else:
            result.datagrams_sent = result.datagrams_received = 0
            query = dns.message.make_query(endpoint.dns_name, "A", flags=0)
            wire = query.to_wire()
            family = socket.AF_INET if address.version == 4 else socket.AF_INET6
            with socket.socket(family, socket.SOCK_DGRAM) as connection:
                connection.settimeout(_remaining(deadline))
                connection.connect((endpoint.address, endpoint.port))
                connection.settimeout(_remaining(deadline))
                connection.send(wire)
                result.datagrams_sent = 1
                connection.settimeout(_remaining(deadline))
                reply = connection.recv(65535)
                result.datagrams_received = 1
            if monotonic() > deadline:
                result.reason = "late_response"
                return result
            response = dns.message.from_wire(reply, raise_on_truncation=True)
            if query.question != response.question or not query.is_response(response):
                result.reason = "dns_mismatch"
            else:
                result.state, result.reason = "open", "dns_response"
                result.dns_rcode = dns.rcode.to_text(response.rcode())
    except TimeoutError:
        result.reason = "timeout"
    except ConnectionRefusedError as error:
        result.state, result.reason, result.os_errno = "refused", "connection_refused", error.errno
    except OSError as error:
        result.reason, result.os_errno = "socket_error", error.errno
    except dns.exception.DNSException:
        result.reason = "dns_invalid"
    return result


@dataclass
class ActiveBatch:
    deadline: float
    finished: Event = field(default_factory=Event)


def read_run(session, run_id: int) -> NetworkRun:
    run = session.get(
        NetworkRun,
        run_id,
        options=[
            joinedload(NetworkRun.observations).selectinload(NetworkObservation.system_records)
        ],
    )
    if run is None:
        raise ResourceNotFoundError(f"网络扫描运行 {run_id} 不存在。")
    return run


def run_view(run: NetworkRun, remaining: float | None) -> NetworkRunView:
    plan = NetworkPreviewView.model_validate(run.preview)
    stored = {row.position: row for row in run.observations}
    terminal = run.status not in ACTIVE_NETWORK_RUN_STATUSES
    # Previous releases recorded the start of their sole endpoint on the run.
    legacy_attempt = (
        run.batch_timeout_seconds is None
        and run.started_at is not None
        and run.reason in ("instance_interrupted", "runner_failed")
    )
    items = []
    for position, endpoint in enumerate(plan.frozen_endpoints()):
        row = stored.get(position)
        service = None
        if row is None and legacy_attempt:
            evidence = dict(state="unknown", reason=run.reason)
        elif row is None:
            evidence = dict(
                state="not_checked" if terminal else "pending",
                reason=(run.reason or "legacy_unrecorded") if terminal else None,
            )
        else:
            evidence = {
                field: getattr(row, field)
                for field in (
                    "state",
                    "reason",
                    "claimed_at",
                    "observed_at",
                    "evidence_type",
                    "datagrams_sent",
                    "datagrams_received",
                    "dns_rcode",
                    "os_errno",
                )
            }
            if row.service_evidence is not None:
                service = NetworkServiceEvidence(
                    **row.service_evidence, source_run_id=run.id, observed_at=row.observed_at
                )
        items.append(
            NetworkEndpointResult(
                **endpoint.model_dump(),
                run_id=run.id,
                position=position,
                environment=plan.environment,
                location=plan.location,
                service_evidence=service,
                os_assessment=assess_os(
                    service, row.os_subject if row else None, row.system_records if row else []
                ),
                **evidence,
            )
        )
    return NetworkRunView(
        id=run.id,
        preview=plan,
        endpoints=items,
        status=run.status,
        reason=run.reason,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        batch_timeout_seconds=run.batch_timeout_seconds,
        remaining_seconds=remaining,
    )


class NetworkScanService:
    def __init__(self, settings: Settings, dispatcher: ScanDispatcher) -> None:
        self.settings = settings
        self.policy = TargetNetworkPolicy(settings)
        self.catalog = NetworkSources(self.policy)
        self.dispatcher = dispatcher
        self._workers: dict[int, ActiveBatch] = {}

    def hosts(self, query: NetworkHostQuery) -> NetworkHostsView:
        run = self.show(query.run_id) if query.run_id is not None else None
        return self.catalog.hosts(query, run)

    def preview(self, request: NetworkPreviewRequest | NetworkScopeRequest) -> NetworkPreviewView:
        source = None
        if isinstance(request, NetworkPreviewRequest):
            source = self.catalog.explicit(
                request.address,
                name="显式输入",
                environment=request.environment,
                location=request.location,
                port=request.port,
            )
            scope = NetworkScopeView(
                selection=request.model_dump(mode="json"),
                source_ids=[source.id],
                candidate_count=len(source.entries),
                endpoints=[
                    NetworkEndpointView(
                        address=entry["address"],
                        address_family=entry["address_family"],
                        port=request.port,
                        protocol=request.protocol,
                        dns_name=request.dns_name,
                        purpose=request.purpose,
                        expected_service=request.expected_service,
                    )
                    for entry in source.entries
                ],
                skipped=[],
                dns_queries=source.dns_queries,
            )
        else:
            scope = self._scope(request)
        return self._save_preview(request, scope, source)

    def _scope(self, request: NetworkScopeRequest) -> NetworkScopeView:
        catalog = self.hosts(
            NetworkHostQuery(
                environment=request.environment, cidr=request.cidr, source_ids=request.source_ids
            )
        )
        candidates = {host.address for host in catalog.hosts}
        selected = {}
        skipped = []
        for endpoint in request.endpoints:
            address, port = endpoint.address, endpoint.port
            normalized = str(address)
            item = NetworkEndpointView(
                address=normalized,
                address_family=address.version,
                port=port,
                protocol=endpoint.protocol,
                dns_name=endpoint.dns_name,
                purpose=endpoint.purpose,
                expected_service=endpoint.expected_service,
            )
            key = (normalized, endpoint.protocol, port)
            if not in_cidr(address, request.cidr):
                reason = "outside_cidr"
            elif normalized not in candidates:
                reason = "not_in_sources"
            elif key in selected:
                if selected[key].dns_name != item.dns_name:
                    raise InputValidationError("同一 UDP 端点请选择一条自有健康记录。")
                if selected[key].expected_service != item.expected_service:
                    raise InputValidationError("同一 TCP 端点请选择一种观察方式。")
                reason = "duplicate"
            elif not self.policy.address_allowed(address):
                reason = "policy_blocked"
            else:
                selected[key] = item
                continue
            skipped.append(NetworkSkippedEndpoint(**item.model_dump(), reason=reason))

        return NetworkScopeView(
            selection=request.model_dump(mode="json"),
            source_ids=[source.id for source in catalog.sources],
            candidate_count=len(candidates),
            endpoints=list(selected.values()),
            skipped=skipped,
            dns_queries=0,
        )

    @staticmethod
    def _save_preview(request, scope: NetworkScopeView, source: NetworkSource | None):
        addresses = len({item.address for item in scope.endpoints})
        endpoints = len(scope.endpoints)
        if addresses > MAX_ADDRESSES or endpoints > MAX_ENDPOINTS:
            raise InputValidationError(
                f"所选实际地址 {addresses}（上限 {MAX_ADDRESSES}），"
                f"端点 {endpoints}（上限 {MAX_ENDPOINTS}）。请缩小选择。"
            )

        single = scope.endpoints[0] if endpoints == 1 else None
        plan = NetworkPreview(
            id=uuid4().hex,
            environment=request.environment,
            location=request.location,
            address=single.address if single else None,
            address_family=single.address_family if single else None,
            port=single.port if single else None,
            scope=scope.model_dump(mode="json"),
            timeout_seconds=ITEM_TIMEOUT_SECONDS,
            batch_timeout_seconds=BATCH_TIMEOUT_SECONDS,
        )
        with session_scope() as session:
            if source is not None:
                source.imported_at = utc_now()
                session.add(source)
            session.add(plan)
        return NetworkPreviewView.model_validate(plan)

    @staticmethod
    def show_preview(preview_id: str) -> NetworkPreviewView:
        with session_scope() as session:
            plan = session.get(NetworkPreview, preview_id)
            if plan is None:
                raise ResourceNotFoundError("网络扫描预览不存在，请重新预览。")
            return NetworkPreviewView.model_validate(plan)

    def start(self, preview_id: str) -> NetworkStartView:
        with submission_operation(self.settings.database_url):
            with session_scope() as session:
                existing = session.scalar(
                    select(NetworkRun.id).where(NetworkRun.preview_id == preview_id)
                )
                if existing is not None:
                    return NetworkStartView(id=existing)
                plan = session.get(NetworkPreview, preview_id)
                if plan is None:
                    raise ResourceNotFoundError("网络扫描预览不存在，请重新预览。")
                if plan.scope is not None and not plan.scope["endpoints"]:
                    raise ConflictError("范围预览没有可观察的端点。")
                run = NetworkRun(
                    preview_id=preview_id,
                    status="queued",
                    batch_timeout_seconds=plan.batch_timeout_seconds or BATCH_TIMEOUT_SECONDS,
                )
                session.add(run)
            try:
                self.dispatcher.submit(run.id, self._execute)
            except RuntimeError:
                logger.exception("Could not dispatch network run %s", run.id)
                with session_scope() as session:
                    self._finish(
                        session, session.get(NetworkRun, run.id), "failed", "dispatch_failed"
                    )
        return NetworkStartView(id=run.id)

    def runs(self, *, limit: int | None = None) -> list[NetworkRunView]:
        # Each frozen scope is stored as JSON on the parent preview. Loading observations
        # separately keeps that scope from being transmitted and decoded for every endpoint.
        query = select(NetworkRun).options(
            selectinload(NetworkRun.observations).selectinload(NetworkObservation.system_records)
        )
        with session_scope() as session:
            ensure_read_snapshot(session)
            rows = session.scalars(query.order_by(NetworkRun.id.desc()).limit(limit))
            return [run_view(row, self._budget_left(row)) for row in rows]

    def show(self, run_id: int) -> NetworkRunView:
        with session_scope() as session:
            run = read_run(session, run_id)
            return run_view(run, self._budget_left(run))

    def cancel(self, run_id: int) -> NetworkRunView:
        with executor_operation(self.settings.database_url), session_scope() as session:
            run = session.get(NetworkRun, run_id)
            if run is None:
                raise ResourceNotFoundError(f"网络扫描运行 {run_id} 不存在。")
            self._request_cancel(session, run, "user_cancelled")
            worker = self._workers.get(run_id)
        if worker is not None:
            worker.finished.wait()
        return self.show(run_id)

    def stop_active(self) -> int:
        with executor_operation(self.settings.database_url), session_scope() as session:
            runs = session.scalars(
                select(NetworkRun).where(NetworkRun.status.in_(ACTIVE_NETWORK_RUN_STATUSES))
            ).all()
            for run in runs:
                self._request_cancel(session, run, "runtime_stopped")
            return len(runs)

    def interrupt_active(self) -> None:
        # Startup has acquired this database's executor ownership.
        with session_scope() as session:
            for run in session.scalars(
                select(NetworkRun).where(NetworkRun.status.in_(ACTIVE_NETWORK_RUN_STATUSES))
            ):
                self._finish(session, run, "interrupted", "instance_interrupted")

    def _request_cancel(self, session, run, reason):
        if run.status == "queued":
            self._finish(session, run, "cancelled", reason)
        elif run.status == "running" and run.reason is None:
            run.reason = reason

    def _budget_left(self, run) -> float | None:
        if run.status == "queued":
            return run.batch_timeout_seconds
        if run.status == "running":
            worker = self._workers.get(run.id)
            return round(max(0, worker.deadline - monotonic()), 3) if worker else None
        return run.remaining_seconds

    def _finish(self, session, run, status, reason):
        run.remaining_seconds = self._budget_left(run)
        run.status, run.reason, run.finished_at = status, reason, utc_now()
        session.execute(
            update(NetworkObservation)
            .where(NetworkObservation.run_id == run.id, NetworkObservation.state == "in_progress")
            .values(state="unknown", reason=reason, observed_at=run.finished_at)
        )

    def _execute(self, run_id: int) -> None:
        try:
            with executor_operation(self.settings.database_url), session_scope() as session:
                run = session.get(NetworkRun, run_id)
                if run.status != "queued":
                    return
                run.status, run.started_at = "running", utc_now()
                plan = NetworkPreviewView.model_validate(run.preview)
                worker = ActiveBatch(monotonic() + run.batch_timeout_seconds)
                self._workers[run_id] = worker
            self._consume(run_id, plan, worker.deadline)
        except Exception:
            logger.exception("Endpoint observation failed for network run %s", run_id)
            with executor_operation(self.settings.database_url), session_scope() as session:
                run = session.get(NetworkRun, run_id)
                if run.status in ACTIVE_NETWORK_RUN_STATUSES:
                    reason = run.reason or "runner_failed"
                    self._finish(session, run, "cancelled" if run.reason else "failed", reason)
        finally:
            with executor_operation(self.settings.database_url):
                worker = self._workers.pop(run_id, None)
                if worker is not None:
                    worker.finished.set()

    def _consume(self, run_id: int, plan: NetworkPreviewView, deadline: float) -> None:
        for position, endpoint in enumerate(plan.frozen_endpoints()):
            with executor_operation(self.settings.database_url), session_scope() as session:
                run = session.get(NetworkRun, run_id)
                if run.reason:
                    self._finish(session, run, "cancelled", run.reason)
                    return
                now = monotonic()
                if now >= deadline:
                    self._finish(session, run, "completed", "batch_deadline")
                    return
                record = NetworkObservation(run_id=run_id, position=position)
                session.add(record)
                if not self.policy.address_allowed(ip_address(endpoint.address)):
                    record.state, record.reason = "not_checked", "target_policy_blocked"
                    if plan.work_items == 1:
                        self._finish(session, run, "failed", record.reason)
                        return
                    continue
                if endpoint.protocol == "udp" and endpoint.dns_name is None:
                    record.state, record.reason = "not_checked", "unsupported_udp"
                    continue
                record.state, record.claimed_at = "in_progress", utc_now()
                record.evidence_type = "tcp_connect" if endpoint.protocol == "tcp" else "dns_query"
                item_deadline = min(deadline, now + plan.timeout_seconds)

            evidence = _observe(endpoint, item_deadline)
            observed_at = utc_now()
            with executor_operation(self.settings.database_url), session_scope() as session:
                run = session.get(NetworkRun, run_id)
                if run.reason:
                    if evidence.state == "unknown":
                        evidence.reason = run.reason
                    if (
                        evidence.service_evidence
                        and evidence.service_evidence.reason == "metadata_timeout"
                    ):
                        evidence.service_evidence.reason = run.reason
                session.execute(
                    update(NetworkObservation)
                    .where(
                        NetworkObservation.run_id == run_id, NetworkObservation.position == position
                    )
                    .values(**asdict(evidence), observed_at=observed_at)
                )
                if run.reason:
                    self._finish(session, run, "cancelled", run.reason)
                    return
        with executor_operation(self.settings.database_url), session_scope() as session:
            run = session.get(NetworkRun, run_id)
            if run.reason:
                self._finish(session, run, "cancelled", run.reason)
            else:
                self._finish(session, run, "completed", "finished")
