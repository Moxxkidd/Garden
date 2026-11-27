"""Independent records for a confirmed single-endpoint network observation."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.mixins import utc_now

ACTIVE_NETWORK_RUN_STATUSES = ("queued", "running")


class NetworkPreview(Base):
    __tablename__ = "network_previews"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    environment: Mapped[str] = mapped_column(String(120))
    location: Mapped[str] = mapped_column(String(120))
    address: Mapped[str] = mapped_column(String(45))
    address_family: Mapped[int]
    port: Mapped[int]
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
