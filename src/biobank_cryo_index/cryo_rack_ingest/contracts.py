"""Data contracts and zone specifications for cryogenic rack delta ingestion."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class CryoZoneSpec:
    """Half-open thermal operating range [min_c, max_c) for a cryogenic storage zone."""

    zone_id: str
    nominal_c: float
    min_c: float
    max_c: float
    excursion_breach_c: float


ZONE_SPECS: dict[str, CryoZoneSpec] = {
    "LN2_VAPOR": CryoZoneSpec("LN2_VAPOR", -190.0, -196.0, -150.0, -150.0),
    "MECH_80": CryoZoneSpec("MECH_80", -80.0, -90.0, -65.0, -65.0),
    "FREEZER_20": CryoZoneSpec("FREEZER_20", -20.0, -28.0, -12.0, -12.0),
}

BOX_CAPACITIES: dict[str, int] = {
    "9x9": 81,
    "10x10": 100,
}

OP_PRECEDENCE: dict[str, int] = {
    "QUARANTINE": 40,
    "RESERVE": 30,
    "RELEASE": 20,
    "UPSERT": 10,
}


def parse_utc_epoch(iso_ts: str) -> int:
    """Parse ISO-8601 UTC timestamp into integer epoch seconds."""
    normalized = iso_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(dt.timestamp())


@dataclass(frozen=True)
class MaintenanceInterval:
    """Half-open [start_utc, end_utc) blackout window for rack/dewar maintenance."""

    window_id: str
    target_id: str
    start_utc: str
    end_utc: str
    reason: str = ""

    @property
    def start_epoch(self) -> int:
        return parse_utc_epoch(self.start_utc)

    @property
    def end_epoch(self) -> int:
        return parse_utc_epoch(self.end_utc)


@dataclass(frozen=True)
class RackDeltaEvent:
    """Single incremental delta event emitted by a biobank rack/cryobox scanner."""

    event_id: str
    seq_no: int
    timestamp_utc: str
    dewar_id: str
    rack_id: str
    box_id: str
    zone: str
    biosafety_level: int
    box_format: str
    free_slots: int
    occupied_slots: int
    reserved_slots: int
    quarantined_slots: int
    temp_celsius: float
    rule_id: str
    rule_priority: int
    op_type: str
    specimen_tags: tuple[str, ...] = ()
    thermal_signature: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RackDeltaEvent":
        return cls(
            event_id=str(raw["event_id"]),
            seq_no=int(raw["seq_no"]),
            timestamp_utc=str(raw["timestamp_utc"]),
            dewar_id=str(raw["dewar_id"]),
            rack_id=str(raw["rack_id"]),
            box_id=str(raw["box_id"]),
            zone=str(raw["zone"]),
            biosafety_level=int(raw["biosafety_level"]),
            box_format=str(raw["box_format"]),
            free_slots=int(raw["free_slots"]),
            occupied_slots=int(raw["occupied_slots"]),
            reserved_slots=int(raw["reserved_slots"]),
            quarantined_slots=int(raw.get("quarantined_slots", 0)),
            temp_celsius=float(raw["temp_celsius"]),
            rule_id=str(raw.get("rule_id", "R_DEFAULT")),
            rule_priority=int(raw.get("rule_priority", 10)),
            op_type=str(raw.get("op_type", "UPSERT")).upper(),
            specimen_tags=tuple(str(t) for t in raw.get("specimen_tags", ())),
            thermal_signature=tuple(float(v) for v in raw.get("thermal_signature", (0.0, 0.0, 0.0, 0.0))),
        )


@dataclass(frozen=True)
class ConflictRecord:
    """Explicit audit record when multiple delta rules collide on the same cryobox."""

    box_id: str
    winning_event_id: str
    winning_rule_id: str
    winning_priority: int
    overridden_event_id: str
    overridden_rule_id: str
    overridden_priority: int
    arbitration_reason: str


@dataclass(frozen=True)
class ArbitratedRackState:
    """Validated and conflict-arbitrated cryobox capacity snapshot."""

    box_id: str
    dewar_id: str
    rack_id: str
    zone: str
    biosafety_level: int
    box_format: str
    capacity: int
    free_slots: int
    occupied_slots: int
    reserved_slots: int
    quarantined_slots: int
    temp_celsius: float
    is_quarantined: bool
    status_code: str
    specimen_tags: tuple[str, ...]
    thermal_signature: tuple[float, ...]
    winning_event_id: str
    winning_rule_id: str
    updated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "box_id": self.box_id,
            "dewar_id": self.dewar_id,
            "rack_id": self.rack_id,
            "zone": self.zone,
            "biosafety_level": self.biosafety_level,
            "box_format": self.box_format,
            "capacity": self.capacity,
            "free_slots": self.free_slots,
            "occupied_slots": self.occupied_slots,
            "reserved_slots": self.reserved_slots,
            "quarantined_slots": self.quarantined_slots,
            "temp_celsius": self.temp_celsius,
            "is_quarantined": self.is_quarantined,
            "status_code": self.status_code,
            "specimen_tags": list(self.specimen_tags),
            "thermal_signature": list(self.thermal_signature),
            "winning_event_id": self.winning_event_id,
            "winning_rule_id": self.winning_rule_id,
            "updated_at_utc": self.updated_at_utc,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ArbitratedRackState":
        return cls(
            box_id=str(raw["box_id"]),
            dewar_id=str(raw["dewar_id"]),
            rack_id=str(raw["rack_id"]),
            zone=str(raw["zone"]),
            biosafety_level=int(raw["biosafety_level"]),
            box_format=str(raw["box_format"]),
            capacity=int(raw["capacity"]),
            free_slots=int(raw["free_slots"]),
            occupied_slots=int(raw["occupied_slots"]),
            reserved_slots=int(raw["reserved_slots"]),
            quarantined_slots=int(raw["quarantined_slots"]),
            temp_celsius=float(raw["temp_celsius"]),
            is_quarantined=bool(raw["is_quarantined"]),
            status_code=str(raw["status_code"]),
            specimen_tags=tuple(str(t) for t in raw.get("specimen_tags", ())),
            thermal_signature=tuple(float(v) for v in raw.get("thermal_signature", (0.0, 0.0, 0.0, 0.0))),
            winning_event_id=str(raw["winning_event_id"]),
            winning_rule_id=str(raw["winning_rule_id"]),
            updated_at_utc=str(raw["updated_at_utc"]),
        )


@dataclass(frozen=True)
class RejectedDelta:
    """Invalid delta event rejected during schema/conservation validation."""

    event_id: str
    box_id: str
    reason_code: str
    detail: str


@dataclass(frozen=True)
class IngestBatchReport:
    """Summary of a rack delta ingestion and conflict-arbitration pass."""

    generation_id: int
    accepted_states: tuple[ArbitratedRackState, ...]
    quarantined_states: tuple[ArbitratedRackState, ...]
    conflicts: tuple[ConflictRecord, ...]
    rejected: tuple[RejectedDelta, ...]
    zone_free_slots: dict[str, int] = field(default_factory=dict)

    def all_states(self) -> tuple[ArbitratedRackState, ...]:
        return self.accepted_states + self.quarantined_states
