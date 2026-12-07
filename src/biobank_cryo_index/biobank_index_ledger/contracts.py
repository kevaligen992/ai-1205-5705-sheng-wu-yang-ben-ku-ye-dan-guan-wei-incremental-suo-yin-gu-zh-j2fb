"""Data contracts for immutable biobank generation ledger and audit verification."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerAppendRequest:
    """Request to record a generation commit, rollback, or excursion event in the ledger."""

    idempotency_key: str
    event_type: str
    from_generation_id: int
    to_generation_id: int
    config_hash: str
    state_hash: str
    total_capacity: int
    free_slots: int
    occupied_slots: int
    reserved_slots: int
    quarantined_slots: int
    masked_boxes: int
    recorded_at_utc: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LedgerEntry:
    """Single hash-chained entry stored in the biobank generation ledger."""

    seq_no: int
    entry_id: str
    idempotency_key: str
    event_type: str
    from_generation_id: int
    to_generation_id: int
    config_hash: str
    state_hash: str
    total_capacity: int
    free_slots: int
    occupied_slots: int
    reserved_slots: int
    quarantined_slots: int
    masked_boxes: int
    prev_entry_hash: str
    entry_hash: str
    recorded_at_utc: str
    details: dict[str, Any]
    was_idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "idempotency_key": self.idempotency_key,
            "event_type": self.event_type,
            "from_generation_id": self.from_generation_id,
            "to_generation_id": self.to_generation_id,
            "config_hash": self.config_hash,
            "state_hash": self.state_hash,
            "total_capacity": self.total_capacity,
            "free_slots": self.free_slots,
            "occupied_slots": self.occupied_slots,
            "reserved_slots": self.reserved_slots,
            "quarantined_slots": self.quarantined_slots,
            "masked_boxes": self.masked_boxes,
            "prev_entry_hash": self.prev_entry_hash,
            "entry_hash": self.entry_hash,
            "recorded_at_utc": self.recorded_at_utc,
            "details": self.details,
            "was_idempotent_replay": self.was_idempotent_replay,
        }


@dataclass(frozen=True)
class LedgerAuditReport:
    """Verification report checking hash chain integrity and slot conservation."""

    total_entries: int
    chain_valid: bool
    conservation_valid: bool
    broken_links: tuple[str, ...]
    conservation_errors: tuple[str, ...]
    latest_generation_id: int | None
    latest_entry_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_entries": self.total_entries,
            "chain_valid": self.chain_valid,
            "conservation_valid": self.conservation_valid,
            "broken_links": list(self.broken_links),
            "conservation_errors": list(self.conservation_errors),
            "latest_generation_id": self.latest_generation_id,
            "latest_entry_hash": self.latest_entry_hash,
        }
