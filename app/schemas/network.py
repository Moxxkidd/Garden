"""Requests and shared projections for the network entry points."""

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    IPvAnyAddress,
    IPvAnyNetwork,
    StringConstraints,
    computed_field,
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
TCPPort = Annotated[int, Field(strict=True, ge=1, le=65535)]
OptionalCIDR = Annotated[IPvAnyNetwork | None, BeforeValidator(lambda value: value or None)]
TargetInput = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^/%\s]+$")
]


class NetworkContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    environment: Label = LOCAL_NAME
    location: Label = LOCAL_NAME


class NetworkPreviewRequest(NetworkContext):
    address: TargetInput
    port: TCPPort


class NetworkEndpointInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: LiteralIP
    port: TCPPort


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
    protocol: Literal["tcp"] = "tcp"
    scope: NetworkScopeView | None
    timeout_seconds: int
    created_at: UTCTimestamp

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
    def capability(self) -> Literal["single_endpoint", "preview_only", "empty"]:
        if self.work_items == 0:
            return "empty"
        return "single_endpoint" if self.work_items == 1 else "preview_only"


class NetworkStartView(BaseModel):
    id: int


class NetworkObservationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    state: Literal["open", "refused", "unknown"]
    evidence_type: Literal["tcp_connect"]
    reason: str
    attempts: Literal[1] = 1
    observed_at: UTCTimestamp


class NetworkRunView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    preview: NetworkPreviewView
    status: Literal["queued", "running", "completed", "cancelled", "interrupted", "failed"]
    reason: str | None
    created_at: UTCTimestamp
    started_at: UTCTimestamp | None
    finished_at: UTCTimestamp | None
    observation: NetworkObservationView | None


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
    observation: NetworkObservationView | None = None


class NetworkHostsView(BaseModel):
    environment: str
    cidr: str | None
    run_id: int | None
    sources: list[NetworkSourceSummary]
    hosts: list[NetworkHostView]
