"""Preview, confirm and record one native TCP connection."""

import socket
from ipaddress import IPv4Address, IPv6Address, ip_address
from uuid import uuid4

from sqlalchemy import select, update

from app.core.errors import ResourceNotFoundError, TargetPolicyError
from app.core.logging import get_logger
from app.core.settings import Settings
from app.db.bootstrap import session_scope
from app.models.mixins import utc_now
from app.models.network import (
    ACTIVE_NETWORK_RUN_STATUSES,
    NetworkObservation,
    NetworkPreview,
    NetworkRun,
)
from app.schemas.network import (
    NetworkPreviewRequest,
    NetworkPreviewView,
    NetworkRunView,
    NetworkStartView,
)
from app.services.collection_executor import executor_operation, submission_operation
from app.services.scan_application import ScanDispatcher
from app.services.scan_network import TargetNetworkPolicy

logger = get_logger(__name__)
TCP_TIMEOUT_SECONDS = 2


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
        self.dispatcher = dispatcher

    def preview(self, request: NetworkPreviewRequest) -> NetworkPreviewView:
        self.policy.ensure_address_allowed(request.address)
        plan = NetworkPreview(
            id=uuid4().hex,
            environment=request.environment,
            location=request.location,
            address=str(request.address),
            address_family=request.address.version,
            port=request.port,
            timeout_seconds=TCP_TIMEOUT_SECONDS,
        )
        with session_scope() as session:
            session.add(plan)
        return NetworkPreviewView.model_validate(plan)

    def start(self, preview_id: str) -> NetworkStartView:
        with submission_operation(self.settings.database_url):
            with session_scope() as session:
                existing = session.scalar(
                    select(NetworkRun.id).where(NetworkRun.preview_id == preview_id)
                )
                if existing is not None:
                    return NetworkStartView(id=existing)
                if session.get(NetworkPreview, preview_id) is None:
                    raise ResourceNotFoundError("网络扫描预览不存在，请重新预览。")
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
