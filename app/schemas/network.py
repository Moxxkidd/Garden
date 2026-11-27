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
    StringConstraints,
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


class NetworkPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: Annotated[IPvAnyAddress, BeforeValidator(_literal_ip)]
    port: int = Field(strict=True, ge=1, le=65535)
    environment: Label = LOCAL_NAME
    location: Label = LOCAL_NAME


class NetworkStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class NetworkPreviewView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    environment: str
    location: str
    address: str
    address_family: Literal[4, 6]
    port: int
    protocol: Literal["tcp"] = "tcp"
    work_items: Literal[1] = 1
    timeout_seconds: int
    created_at: UTCTimestamp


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
