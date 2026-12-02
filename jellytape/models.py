"""SQLite catalog for tapes, media, locations, and the job queue."""

from __future__ import annotations

import enum
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy import event
from sqlalchemy.orm import DeclarativeBase, Mapped, attributes, mapped_column, relationship

from jellytape.util import utcnow


class CopyRole(str, enum.Enum):
    primary = "primary"
    mirror = "mirror"


class TapeStatus(str, enum.Enum):
    active = "active"
    full = "full"
    vaulted_offsite = "vaulted_offsite"
    degraded = "degraded"
    retired = "retired"


class FileCategory(str, enum.Enum):
    video = "video"
    sidecar = "sidecar"


class MediaType(str, enum.Enum):
    movie = "movie"
    episode = "episode"
    other = "other"


class InventoryStatus(str, enum.Enum):
    unbacked = "unbacked"
    online_backed_up = "online_backed_up"
    queued_restore = "queued_restore"
    restoring = "restoring"
    archived = "archived"


class JobType(str, enum.Enum):
    restore = "restore"
    archive_write = "archive_write"
    mirror_rebuild = "mirror_rebuild"


class JobStatus(str, enum.Enum):
    pending = "pending"
    processing = "processing"
    waiting_for_tape = "waiting_for_tape"
    completed = "completed"
    failed = "failed"


def _enum(enum_cls: type[enum.Enum]) -> Enum:
    return Enum(
        enum_cls,
        native_enum=False,
        length=32,
        values_callable=lambda members: [member.value for member in members],
    )


class Base(DeclarativeBase):
    pass


class Tape(Base):
    __tablename__ = "tapes"

    barcode: Mapped[str] = mapped_column(String, primary_key=True)
    copy_role: Mapped[CopyRole] = mapped_column(_enum(CopyRole), nullable=False)
    status: Mapped[TapeStatus] = mapped_column(_enum(TapeStatus), nullable=False, default=TapeStatus.active)
    in_library: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    free_space_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_mounted: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    locations: Mapped[list[MediaTapeLocation]] = relationship(back_populates="tape")


class MediaInventory(Base):
    __tablename__ = "media_inventory"
    __table_args__ = (
        Index("ix_media_inventory_jellyfin_item_id", "jellyfin_item_id"),
        Index("ix_media_inventory_status", "status"),
        Index("ix_media_inventory_series", "series_name", "season_number", "episode_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    jellyfin_item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    parent_media_id: Mapped[int | None] = mapped_column(
        ForeignKey("media_inventory.id"), nullable=True
    )
    file_category: Mapped[FileCategory] = mapped_column(_enum(FileCategory), nullable=False)
    never_evict: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    media_type: Mapped[MediaType] = mapped_column(_enum(MediaType), nullable=False, default=MediaType.other)
    series_name: Mapped[str | None] = mapped_column(String, nullable=True)
    season_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    episode_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    local_path: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    checksum_sha256: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_accessed: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    pin_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[InventoryStatus] = mapped_column(
        _enum(InventoryStatus), nullable=False, default=InventoryStatus.unbacked
    )

    parent: Mapped[MediaInventory | None] = relationship(
        back_populates="sidecars",
        remote_side="MediaInventory.id",
        foreign_keys="MediaInventory.parent_media_id",
    )
    sidecars: Mapped[list[MediaInventory]] = relationship(
        back_populates="parent",
        foreign_keys="MediaInventory.parent_media_id",
    )
    locations: Mapped[list[MediaTapeLocation]] = relationship(back_populates="inventory")
    jobs: Mapped[list[Job]] = relationship(back_populates="inventory")


class MediaTapeLocation(Base):
    __tablename__ = "media_tape_locations"
    __table_args__ = (
        UniqueConstraint(
            "inventory_id",
            "tape_barcode",
            "copy_number",
            name="uq_location_copy",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    inventory_id: Mapped[int] = mapped_column(ForeignKey("media_inventory.id"), nullable=False, index=True)
    tape_barcode: Mapped[str] = mapped_column(ForeignKey("tapes.barcode"), nullable=False, index=True)
    copy_number: Mapped[int] = mapped_column(Integer, nullable=False)
    ltfs_path: Mapped[str] = mapped_column(String, nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    inventory: Mapped[MediaInventory] = relationship(back_populates="locations")
    tape: Mapped[Tape] = relationship(back_populates="locations")


class Job(Base):
    __tablename__ = "job_queue"
    __table_args__ = (
        Index("ix_job_queue_dispatch", "status", "priority", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_type: Mapped[JobType] = mapped_column(_enum(JobType), nullable=False)
    inventory_id: Mapped[int] = mapped_column(ForeignKey("media_inventory.id"), nullable=False, index=True)
    source_tape_barcode: Mapped[str | None] = mapped_column(String, nullable=True)
    target_tape_barcode: Mapped[str | None] = mapped_column(String, nullable=True)
    target_copy_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    status: Mapped[JobStatus] = mapped_column(_enum(JobStatus), nullable=False, default=JobStatus.pending)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    expected_barcode: Mapped[str | None] = mapped_column(String, nullable=True)
    detail: Mapped[str | None] = mapped_column(String, nullable=True)

    inventory: Mapped[MediaInventory] = relationship(back_populates="jobs")


@event.listens_for(Job.status, "set")
def _stamp_job_status(job: Job, value, oldvalue, _initiator) -> None:
    """Remember when a job last changed so the dashboard clock moves with it."""
    if oldvalue is attributes.NO_VALUE or oldvalue is attributes.NEVER_SET:
        return
    if oldvalue != value:
        job.updated_at = utcnow()
