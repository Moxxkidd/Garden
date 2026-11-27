"""Independent records for a confirmed single-endpoint network observation."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import utc_now

ACTIVE_NETWORK_RUN_STATUSES = ("queued", "running")


class NetworkPreview(Base):
    __tablename__ = "network_previews"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    environment: Mapped[str] = mapped_column(String(120))
    location: Mapped[str] = mapped_column(String(120))
    address: Mapped[str | None] = mapped_column(String(45))
    address_family: Mapped[int | None]
    port: Mapped[int | None]
    scope: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    timeout_seconds: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class NetworkRun(Base):
    __tablename__ = "network_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    preview_id: Mapped[str] = mapped_column(ForeignKey("network_previews.id"), unique=True)
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    preview: Mapped[NetworkPreview] = relationship(lazy="joined", innerjoin=True)
    observation: Mapped[NetworkObservation | None] = relationship(lazy="joined")


class NetworkObservation(Base):
    __tablename__ = "network_observations"

    run_id: Mapped[int] = mapped_column(ForeignKey("network_runs.id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(8))
    evidence_type: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(String(40))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NetworkSource(Base):
    __tablename__ = "network_sources"
    __table_args__ = (
        UniqueConstraint(
            "environment", "name", "kind", "content_sha256", name="uq_network_source_csv"
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    environment: Mapped[str] = mapped_column(String(120))
    location: Mapped[str] = mapped_column(String(120))
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(16))
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    entries: Mapped[list[dict]] = mapped_column(JSON)
    dns_queries: Mapped[int]
    captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
