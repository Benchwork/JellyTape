"""HTTP request bodies."""

from __future__ import annotations

from pydantic import BaseModel, Field


class IngestRequest(BaseModel):
    jellyfin_items: list[dict] | None = None


class VaultRequest(BaseModel):
    barcodes: list[str] = Field(min_length=1)


class SyncRequest(BaseModel):
    copy_role: str | None = None


class ExportRequest(BaseModel):
    series_name: str | None = None
    inventory_ids: list[int] | None = None
    target_barcodes: list[str] = Field(min_length=1)


class TapeMarkRequest(BaseModel):
    barcode: str
    status: str


class ConfirmTapeRequest(BaseModel):
    barcode: str | None = None


class FormatTapeRequest(BaseModel):
    barcode: str
    copy_role: str | None = None
