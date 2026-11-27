"""Preview, confirm and record one native TCP connection."""

import socket
from ipaddress import IPv4Address, IPv6Address, ip_address
from uuid import uuid4

from sqlalchemy import select, update

from app.core.errors import (
    ConflictError,
    InputValidationError,
    ResourceNotFoundError,
    TargetPolicyError,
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
    NetworkEndpointView,
    NetworkHostQuery,
    NetworkHostsView,
    NetworkPreviewRequest,
    NetworkPreviewView,
    NetworkRunView,
    NetworkScopeRequest,
    NetworkScopeView,
    NetworkSkippedEndpoint,
    NetworkStartView,
)
from app.services.collection_executor import executor_operation, submission_operation
from app.services.network_sources import NetworkSources, in_cidr
from app.services.scan_application import ScanDispatcher
from app.services.scan_network import TargetNetworkPolicy

logger = get_logger(__name__)
TCP_TIMEOUT_SECONDS = 2
MAX_ADDRESSES = 32
MAX_ENDPOINTS = 128


def _connect_tcp(address: IPv4Address | IPv6Address, port: int, timeout_seconds: int) -> None:
    family = socket.AF_INET if address.version == 4 else socket.AF_INET6
    with socket.socket(family, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout_seconds)
        connection.connect((str(address), port))


def _observe_tcp(
    run_id: int, address: IPv4Address | IPv6Address, port: int, timeout_seconds: int
) -> NetworkObservation:
    try:
        _connect_tcp(address, port, timeout_seconds)
    except ConnectionRefusedError:
        state, reason = "refused", "connection_refused"
    except TimeoutError:
        state, reason = "unknown", "timeout"
    else:
        state, reason = "open", "connected"
    return NetworkObservation(
        run_id=run_id,
        state=state,
        reason=reason,
        evidence_type="tcp_connect",
        observed_at=utc_now(),
    )


class NetworkScanService:
    def __init__(self, settings: Settings, dispatcher: ScanDispatcher) -> None:
        self.settings = settings
        self.policy = TargetNetworkPolicy(settings)
        self.catalog = NetworkSources(self.policy)
        self.dispatcher = dispatcher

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
                address=normalized, address_family=address.version, port=port
            )
            key = (normalized, port)
            if not in_cidr(address, request.cidr):
                reason = "outside_cidr"
            elif normalized not in candidates:
                reason = "not_in_sources"
            elif key in selected:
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
                f"TCP 端点 {endpoints}（上限 {MAX_ENDPOINTS}）。请缩小选择。"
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
            timeout_seconds=TCP_TIMEOUT_SECONDS,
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
                if plan.address is None:
                    if not plan.scope["endpoints"]:
                        raise ConflictError("范围预览没有可观察的 TCP 端点。")
                    raise ConflictError("当前版本只运行单个 TCP 端点，多端点计划可查看。")
                run = NetworkRun(preview_id=preview_id, status="queued")
                session.add(run)
            try:
                self.dispatcher.submit(run.id, self._execute)
            except RuntimeError:
                logger.exception("Could not dispatch network run %s", run.id)
                self._finish(run.id, "failed", "dispatch_failed")
        return NetworkStartView(id=run.id)

    def runs(self, *, limit: int | None = None) -> list[NetworkRunView]:
        with session_scope() as session:
            rows = session.scalars(select(NetworkRun).order_by(NetworkRun.id.desc()).limit(limit))
            return [NetworkRunView.model_validate(row) for row in rows]

    def show(self, run_id: int) -> NetworkRunView:
        with session_scope() as session:
            run = session.get(NetworkRun, run_id)
            if run is None:
                raise ResourceNotFoundError(f"网络扫描运行 {run_id} 不存在。")
            return NetworkRunView.model_validate(run)

    def interrupt_active(self) -> None:
        # The application startup already holds ownership of this database.
        self._end_pending(ACTIVE_NETWORK_RUN_STATUSES, "interrupted", "instance_interrupted")

    def cancel_queued(self) -> int:
        return self._end_pending(("queued",), "cancelled", "runtime_stopped")

    @staticmethod
    def _end_pending(statuses: tuple[str, ...], status: str, reason: str) -> int:
        with session_scope() as session:
            result = session.execute(
                update(NetworkRun)
                .where(NetworkRun.status.in_(statuses))
                .values(status=status, reason=reason, finished_at=utc_now())
            )
            return result.rowcount

    def _execute(self, run_id: int) -> None:
        # Share admission with managed shutdown before claiming the queued run.
        with executor_operation(self.settings.database_url), session_scope() as session:
            run = session.get(NetworkRun, run_id)
            if run.status != "queued":
                return
            run.status = "running"
            run.started_at = utc_now()
            plan = run.preview

        address = ip_address(plan.address)
        try:
            self.policy.ensure_address_allowed(address)
        except TargetPolicyError:
            self._finish(run_id, "failed", "target_policy_blocked")
            return
        try:
            observation = _observe_tcp(run_id, address, plan.port, plan.timeout_seconds)
        except Exception:
            logger.exception("Native TCP observation failed for network run %s", run_id)
            self._finish(run_id, "failed", "runner_failed")
        else:
            self._finish(run_id, "completed", observation=observation)

    @staticmethod
    def _finish(
        run_id: int,
        status: str,
        reason: str | None = None,
        *,
        observation: NetworkObservation | None = None,
    ) -> None:
        with session_scope() as session:
            session.execute(
                update(NetworkRun)
                .where(NetworkRun.id == run_id)
                .values(status=status, reason=reason, finished_at=utc_now())
            )
            if observation is not None:
                session.add(observation)
