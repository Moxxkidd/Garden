"""Requests and shared projections for the network entry points."""

import re
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    IPvAnyAddress,
    IPvAnyNetwork,
    StringConstraints,
    computed_field,
    model_validator,
)
from pydantic_core import PydanticCustomError

LOCAL_NAME = "本地"


def _literal_ip(value: object) -> str:
    if not isinstance(value, str) or "%" in value:
        raise PydanticCustomError("literal_ip", "请输入不带作用域的 IPv4 或 IPv6 地址。")
    return value.strip()


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
UTCTimestamp = Annotated[datetime, AfterValidator(_utc)]


PreviewID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
LiteralIP = Annotated[IPvAnyAddress, BeforeValidator(_literal_ip)]
ExpectedService = Literal["http", "ssh"]
ObservationPurpose = Literal["endpoint", "service"]
EndpointPort = Annotated[int, Field(strict=True, ge=1, le=65535)]
OptionalCIDR = Annotated[IPvAnyNetwork | None, BeforeValidator(lambda value: value or None)]
TargetInput = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^/%\s]+$")
]


DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def hostname(value: str) -> str:
    try:
        name = value.encode("idna").decode("ascii").lower()
    except UnicodeError as error:
        raise ValueError("主机名无效") from error
    labels = name.removesuffix(".").split(".")
    if (
        len(name.removesuffix(".")) > 253
        or labels[-1].isdigit()
        or any(DNS_LABEL.fullmatch(label) is None for label in labels)
    ):
        raise ValueError("主机名无效")
    return name


class NetworkContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    environment: Label = LOCAL_NAME
    location: Label = LOCAL_NAME


def _health_name(value: str) -> str:
    return hostname(value).removesuffix(".") + "."


class TransportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    port: EndpointPort
    protocol: Literal["tcp", "udp"] = "tcp"
    dns_name: Annotated[str, AfterValidator(_health_name)] | None = None
    purpose: ObservationPurpose = "endpoint"
    expected_service: ExpectedService | None = None

    @model_validator(mode="after")
    def check_observation(self):
        if self.dns_name is not None and self.protocol != "udp":
            raise PydanticCustomError("dns_transport", "自有 DNS 健康记录须选择 UDP。")
        if self.purpose == "service":
            if self.protocol != "tcp" or self.expected_service is None:
                raise PydanticCustomError(
                    "service_transport", "服务观察须为 TCP，并选择 HTTP 或 SSH。"
                )
        elif self.expected_service is not None:
            raise PydanticCustomError("service_purpose", "填写期望协议时须选择服务观察。")
        return self


class NetworkPreviewRequest(NetworkContext, TransportInput):
    address: TargetInput


class NetworkEndpointInput(TransportInput):
    address: LiteralIP


class NetworkScopeRequest(NetworkContext):
    cidr: OptionalCIDR = None
    source_ids: list[PreviewID] = Field(default_factory=list)
    endpoints: list[NetworkEndpointInput] = Field(default_factory=list)


class NetworkStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: PreviewID


class NetworkEndpointView(BaseModel):
    address: str
    address_family: Literal[4, 6]
    port: int
    protocol: Literal["tcp", "udp"] = "tcp"
    dns_name: str | None = None
    purpose: ObservationPurpose = "endpoint"
    expected_service: ExpectedService | None = None


class NetworkSkippedEndpoint(NetworkEndpointView):
    reason: Literal["outside_cidr", "not_in_sources", "policy_blocked", "duplicate"]


class NetworkScopeView(BaseModel):
    selection: dict
    source_ids: list[str]
    candidate_count: int
    endpoints: list[NetworkEndpointView]
    skipped: list[NetworkSkippedEndpoint]
    dns_queries: int
    target_connections: Literal[0] = 0


class NetworkPreviewView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    environment: str
    location: str
    address: str | None
    address_family: Literal[4, 6] | None
    port: int | None
    scope: NetworkScopeView | None
    timeout_seconds: int
    batch_timeout_seconds: int | None
    created_at: UTCTimestamp

    def frozen_endpoints(self) -> list[NetworkEndpointView]:
        if self.scope is not None:
            return self.scope.endpoints
        return [
            NetworkEndpointView(
                address=self.address, address_family=self.address_family, port=self.port
            )
        ]

    @computed_field
    @property
    def protocol(self) -> Literal["tcp", "udp"] | None:
        protocols = {item.protocol for item in self.frozen_endpoints()}
        return protocols.pop() if len(protocols) == 1 else None

    @computed_field
    @property
    def work_items(self) -> int:
        return len(self.scope.endpoints) if self.scope is not None else 1

    @computed_field
    @property
    def address_count(self) -> int:
        return len({item.address for item in self.scope.endpoints}) if self.scope else 1

    @computed_field
    @property
    def capability(self) -> Literal["single_endpoint", "batch", "empty"]:
        if self.work_items == 0:
            return "empty"
        return "single_endpoint" if self.work_items == 1 else "batch"


class NetworkStartView(BaseModel):
    id: int


OSFamily = Literal["Linux", "Windows", "macOS", "unknown"]
SystemLayer = Literal["host", "container", "proxy", "service"]


class SystemSubject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_id: Label
    layer: SystemLayer


class SystemRecord(SystemSubject):
    schema_version: Literal["system-record-v1"]
    environment: Label
    address: LiteralIP
    observed_at: AwareDatetime | None
    source: Label
    family: OSFamily


class SystemRecordImport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record: SystemRecord
    same_object: bool = False


class SystemComparison(BaseModel):
    record: SystemRecord
    imported_at: UTCTimestamp
    result: Literal["consistent", "conflict", "reference"]
    reason: Literal[
        "same_object_24h", "unlinked_object", "time_unknown", "outside_24h", "family_unknown"
    ]


class OSAssessment(BaseModel):
    family: OSFamily
    rule_revision: str | None
    subject: SystemSubject | None
    reason: Literal["explicit_service_declaration", "no_explicit_family"]
    comparisons: list[SystemComparison]
    status: Literal["consistent", "conflict", "insufficient"]
    inferred_from_service: int
    declared_sources: int
    independently_verified: Literal[0] = 0


class NetworkServiceEvidence(BaseModel):
    source_run_id: int
    observed_at: UTCTimestamp
    kind: Literal["http_response_headers", "ssh_identification"]
    rule_revision: str
    reason: str
    summary: str
    service: ExpectedService | None
    protocol_version: str | None
    product: str | None
    version: str | None
    http_status: int | None
    declared_os_family: OSFamily | None = None
    os_rule_revision: str | None = None


class NetworkEndpointResult(NetworkEndpointView):
    position: int
    environment: str
    os_assessment: OSAssessment
    run_id: int
    location: str
    state: Literal["pending", "in_progress", "not_checked", "open", "refused", "unknown"]
    reason: str | None
    evidence_type: Literal["tcp_connect", "dns_query"] | None = None
    claimed_at: UTCTimestamp | None = None
    observed_at: UTCTimestamp | None = None
    datagrams_sent: int | None = None
    datagrams_received: int | None = None
    dns_rcode: str | None = None
    os_errno: int | None = None
    service_evidence: NetworkServiceEvidence | None = None

    @computed_field
    @property
    def attempts(self) -> int:
        return int(self.state in ("in_progress", "open", "refused", "unknown"))


class NetworkRunView(BaseModel):
    id: int
    preview: NetworkPreviewView
    status: Literal["queued", "running", "completed", "cancelled", "interrupted", "failed"]
    reason: str | None
    created_at: UTCTimestamp
    started_at: UTCTimestamp | None
    finished_at: UTCTimestamp | None
    batch_timeout_seconds: int | None
    remaining_seconds: float | None
    endpoints: list[NetworkEndpointResult]

    @computed_field
    @property
    def planned(self) -> int:
        return len(self.endpoints)

    @computed_field
    @property
    def attempted(self) -> int:
        return sum(item.attempts for item in self.endpoints)

    @computed_field
    @property
    def not_checked(self) -> int:
        return sum(item.state == "not_checked" for item in self.endpoints)

    @computed_field
    @property
    def unknown(self) -> int:
        return sum(item.state == "unknown" for item in self.endpoints)

    @computed_field
    @property
    def observation(self) -> NetworkEndpointResult | None:
        if len(self.endpoints) == 1 and self.endpoints[0].observed_at is not None:
            return self.endpoints[0]
        return None


class NetworkSourceRequest(NetworkContext):
    name: Label


class NetworkCSVSourceRequest(NetworkSourceRequest):
    kind: Literal["csv"]
    csv: str = Field(min_length=1, max_length=1024 * 1024)


class NetworkNeighborSourceRequest(NetworkSourceRequest):
    kind: Literal["neighbors"]


class NetworkExplicitSourceRequest(NetworkSourceRequest):
    kind: Literal["explicit"]
    address: TargetInput


NetworkSourceInput = Annotated[
    NetworkCSVSourceRequest | NetworkNeighborSourceRequest | NetworkExplicitSourceRequest,
    Field(discriminator="kind"),
]


class NetworkSourceEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    address: str
    address_family: Literal[4, 6]
    hostname: str | None = None
    observed_at: UTCTimestamp | None = None
    interface: str | None = None


class NetworkSourceSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    environment: str
    location: str
    name: str
    kind: Literal["csv", "neighbors", "explicit"]
    captured_at: UTCTimestamp | None
    imported_at: UTCTimestamp | None
    dns_queries: int


class NetworkSourceView(NetworkSourceSummary):
    entries: list[NetworkSourceEntry]


class NetworkHostQuery(BaseModel):
    environment: Label = LOCAL_NAME
    cidr: OptionalCIDR = None
    source_ids: list[PreviewID] = Field(default_factory=list)
    run_id: int | None = None


class NetworkProvenance(BaseModel):
    source_id: str
    hostname: str | None
    observed_at: UTCTimestamp | None
    interface: str | None


class NetworkHostView(BaseModel):
    address: str
    address_family: Literal[4, 6]
    environment: str
    aliases: list[str]
    provenance: list[NetworkProvenance]
    response: Literal["open", "refused", "unknown"] = "unknown"
    observation: NetworkEndpointResult | None = None
    endpoints: list[NetworkEndpointResult] = Field(default_factory=list)


class NetworkHostsView(BaseModel):
    environment: str
    cidr: str | None
    run_id: int | None
    sources: list[NetworkSourceSummary]
    hosts: list[NetworkHostView]
