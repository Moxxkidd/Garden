"""Store and read address candidates with their original provenance."""

import csv
import hashlib
import io
import json
import sys
from datetime import datetime
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from app.core.errors import InputValidationError, ResourceNotFoundError
from app.db.bootstrap import session_scope
from app.models.mixins import utc_now
from app.models.network import NetworkSource
from app.schemas.network import (
    NetworkCSVSourceRequest,
    NetworkExplicitSourceRequest,
    NetworkHostQuery,
    NetworkHostsView,
    NetworkHostView,
    NetworkProvenance,
    NetworkRunView,
    NetworkSourceEntry,
    NetworkSourceInput,
    NetworkSourceSummary,
    NetworkSourceView,
    hostname,
)
from app.services.project_transactions import atomic_import
from app.services.scan_network import TargetNetworkPolicy

ARP_TABLE = Path("/proc/net/arp")
CSV_COLUMNS = {"address", "hostname", "observed_at"}


def content_digest(payload) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def parse_asset_csv(text: str) -> list[NetworkSourceEntry]:
    rows = csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline=""), strict=True)
    entries = []
    try:
        header = next(rows, [])
        if "address" not in header or set(header) - CSV_COLUMNS or len(set(header)) != len(header):
            raise ValueError("需要 address 列，可选 hostname、observed_at")
        for row in rows:
            if not row:
                continue
            if len(row) != len(header):
                raise ValueError("列数与表头不一致")
            values = dict(zip(header, (value.strip() for value in row), strict=True))
            if "%" in values["address"]:
                raise ValueError("地址须为不带作用域的 IPv4 或 IPv6 字面地址")
            address = ip_address(values["address"])
            alias = values.get("hostname")
            observed_at = values.get("observed_at")
            timestamp = None
            if observed_at:
                iso = (
                    observed_at.removesuffix("Z") + "+00:00"
                    if observed_at.endswith("Z")
                    else observed_at
                )
                timestamp = datetime.fromisoformat(iso)
                if timestamp.utcoffset() is None:
                    raise ValueError("observed_at 需包含时区")
            entries.append(
                NetworkSourceEntry(
                    address=str(address),
                    address_family=address.version,
                    hostname=hostname(alias) if alias else None,
                    observed_at=timestamp,
                )
            )
    except (csv.Error, ValueError) as error:
        raise InputValidationError(f"CSV 第 {max(rows.line_num, 1)} 行：{error}") from error
    return list(dict.fromkeys(entries))


def parse_ipv4_neighbors(text: str) -> list[NetworkSourceEntry]:
    entries = []
    for line in text.splitlines()[1:]:
        address, _, _, _, _, interface = line.split()
        entries.append(
            NetworkSourceEntry(
                address=str(IPv4Address(address)), address_family=4, interface=interface
            )
        )
    return list(dict.fromkeys(entries))


def neighbors_supported() -> bool:
    return sys.platform == "linux"


def read_ipv4_neighbors() -> list[NetworkSourceEntry]:
    if not neighbors_supported():
        raise InputValidationError("本机邻居来源需要 Linux；可导入资产方 CSV。")
    try:
        table = ARP_TABLE.read_text(encoding="ascii")
    except OSError as error:
        raise InputValidationError(f"无法读取 Linux IPv4 邻居表：{error.strerror}") from error
    return parse_ipv4_neighbors(table)


def in_cidr(address, cidr) -> bool:
    return cidr is None or address in cidr


class NetworkSources:
    def __init__(self, policy: TargetNetworkPolicy):
        self.policy = policy

    def explicit(self, target, *, environment, location, name, port=0) -> NetworkSource:
        try:
            addresses, alias, queries = [ip_address(target)], None, 0
        except ValueError:
            try:
                alias = hostname(target)
            except ValueError as error:
                raise InputValidationError(str(error)) from error
            addresses, queries = self.policy.resolve_hostname(alias, port), 1
            self.policy.ensure_addresses_allowed(addresses)
        else:
            self.policy.ensure_address_allowed(addresses[0])
        return NetworkSource(
            id=uuid4().hex,
            kind="explicit",
            environment=environment,
            location=location,
            name=name,
            dns_queries=queries,
            captured_at=utc_now() if queries else None,
            entries=[
                NetworkSourceEntry(
                    address=str(address), address_family=address.version, hostname=alias
                ).model_dump(mode="json")
                for address in addresses
            ],
        )

    def preview(self, request: NetworkSourceInput) -> NetworkSourceView:
        if isinstance(request, NetworkExplicitSourceRequest):
            source = self.explicit(
                request.address,
                name=request.name,
                environment=request.environment,
                location=request.location,
            )
            with session_scope() as session:
                session.add(source)
            return NetworkSourceView.model_validate(source)

        is_csv = isinstance(request, NetworkCSVSourceRequest)
        entries = parse_asset_csv(request.csv) if is_csv else read_ipv4_neighbors()
        rows = [entry.model_dump(mode="json") for entry in entries]
        source = NetworkSource(
            id=uuid4().hex,
            environment=request.environment,
            location=request.location,
            name=request.name,
            kind=request.kind,
            dns_queries=0,
            entries=rows,
            captured_at=None if is_csv else utc_now(),
        )
        with session_scope() as session, atomic_import(session):
            if is_csv:
                digest = content_digest(rows)
                previous = session.scalar(
                    select(NetworkSource).filter_by(
                        environment=source.environment,
                        name=source.name,
                        kind=source.kind,
                        content_sha256=digest,
                    )
                )
                if previous is not None:
                    return NetworkSourceView.model_validate(previous)
                source.content_sha256 = digest
            session.add(source)
        return NetworkSourceView.model_validate(source)

    @staticmethod
    def confirm(preview_id: str) -> NetworkSourceView:
        with session_scope() as session, atomic_import(session):
            source = session.get(NetworkSource, preview_id)
            if source is None:
                raise ResourceNotFoundError("来源预览不存在，请重新预览。")
            if source.imported_at is None:
                source.imported_at = utc_now()
            return NetworkSourceView.model_validate(source)

    @staticmethod
    def list_sources(environment, source_ids=()) -> list[NetworkSourceView]:
        query = (
            select(NetworkSource)
            .where(NetworkSource.environment == environment, NetworkSource.imported_at.is_not(None))
            .order_by(NetworkSource.imported_at, NetworkSource.id)
        )
        if source_ids:
            query = query.where(NetworkSource.id.in_(source_ids))
        with session_scope() as session:
            sources = [NetworkSourceView.model_validate(row) for row in session.scalars(query)]
        if source_ids and {source.id for source in sources} != set(source_ids):
            raise InputValidationError("所选来源须已确认且属于当前环境。")
        return sources

    def hosts(self, query: NetworkHostQuery, run: NetworkRunView | None = None) -> NetworkHostsView:
        sources = self.list_sources(query.environment, query.source_ids)
        provenance = {}
        for source in sources:
            for entry in source.entries:
                ip = ip_address(entry.address)
                if in_cidr(ip, query.cidr):
                    provenance.setdefault(ip, []).append(
                        NetworkProvenance(
                            source_id=source.id,
                            hostname=entry.hostname,
                            observed_at=entry.observed_at,
                            interface=entry.interface,
                        )
                    )
        evidence_by_ip = {}
        endpoints_by_ip = {}
        if run and run.preview.environment == query.environment:
            priority = {"open": 3, "refused": 2, "unknown": 1}
            for item in run.endpoints:
                endpoints_by_ip.setdefault(item.address, []).append(item)
                if item.observed_at is None or item.state not in priority:
                    continue
                previous = evidence_by_ip.get(item.address)
                if previous is None or priority[item.state] >= priority[previous.state]:
                    evidence_by_ip[item.address] = item
        hosts = []
        for ip, records in sorted(provenance.items(), key=lambda item: (item[0].version, item[0])):
            evidence = evidence_by_ip.get(str(ip))
            hosts.append(
                NetworkHostView(
                    address=str(ip),
                    address_family=ip.version,
                    environment=query.environment,
                    aliases=sorted({record.hostname for record in records if record.hostname}),
                    provenance=records,
                    response=evidence.state if evidence else "unknown",
                    observation=evidence,
                    endpoints=endpoints_by_ip.get(str(ip), []),
                )
            )
        return NetworkHostsView(
            environment=query.environment,
            cidr=str(query.cidr) if query.cidr else None,
            run_id=run.id if run else None,
            sources=[NetworkSourceSummary.model_validate(source) for source in sources],
            hosts=hosts,
        )
