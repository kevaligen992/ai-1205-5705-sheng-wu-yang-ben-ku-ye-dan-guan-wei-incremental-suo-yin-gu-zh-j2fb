"""Data contracts for dewar thermal excursion tombstones and maintenance windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from biobank_cryo_index.cryo_rack_ingest.contracts import parse_utc_epoch


@dataclass(frozen=True)
class ThermalExcursionEvent:
    """Telemetry alert indicating a dewar or rack breached its safe temperature ceiling."""

    excursion_id: str
    dewar_id: str
    rack_id: str | None
    zone: str
    measured_temp_c: float
    breach_threshold_c: float
    detected_at_utc: str
    severity: str = "CRITICAL"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ThermalExcursionEvent":
        rack = raw.get("rack_id")
        return cls(
            excursion_id=str(raw["excursion_id"]),
            dewar_id=str(raw["dewar_id"]),
            rack_id=str(rack) if rack else None,
            zone=str(raw["zone"]),
            measured_temp_c=float(raw["measured_temp_c"]),
            breach_threshold_c=float(raw["breach_threshold_c"]),
            detected_at_utc=str(raw["detected_at_utc"]),
            severity=str(raw.get("severity", "CRITICAL")).upper(),
        )


@dataclass(frozen=True)
class DewarMaintenanceWindow:
    """Versioned half-open [start_utc, end_utc) maintenance or calibration window."""

    window_id: str
    target_id: str
    start_utc: str
    end_utc: str
    version_id: int
    policy_mode: str = "MASK_ALL"
    reason: str = ""

    @property
    def start_epoch(self) -> int:
        return parse_utc_epoch(self.start_utc)

    @property
    def end_epoch(self) -> int:
        return parse_utc_epoch(self.end_utc)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DewarMaintenanceWindow":
        return cls(
            window_id=str(raw["window_id"]),
            target_id=str(raw["target_id"]),
            start_utc=str(raw["start_utc"]),
            end_utc=str(raw["end_utc"]),
            version_id=int(raw.get("version_id", 1)),
            policy_mode=str(raw.get("policy_mode", "MASK_ALL")).upper(),
            reason=str(raw.get("reason", "")),
        )


@dataclass(frozen=True)
class WindowOverlapConflict:
    """Explicit diagnostic record when two maintenance/policy windows overlap on one target."""

    target_id: str
    winning_window_id: str
    winning_version_id: int
    overridden_window_id: str
    overridden_version_id: int
    overlap_start_epoch: int
    overlap_end_epoch: int
    status_code: str = "WINDOW_OVERLAP_CONFLICT"


# Stable per-box isolation cause codes used by the selection reconciliation receipt.
BLOCK_CAUSE_MAINTENANCE = "MAINTENANCE_WINDOW"
BLOCK_CAUSE_THERMAL = "THERMAL_EXCURSION"
BLOCK_CAUSE_QUARANTINE = "QUARANTINE_STATE"
BLOCK_CAUSE_OTHER = "ISOLATED"


@dataclass(frozen=True)
class ActiveMaintenanceRecord:
    """The single winning maintenance record for one target at an evaluation time point."""

    target_id: str
    window_id: str
    version_id: int
    policy_mode: str
    start_utc: str
    end_utc: str
    blocks_target: bool
    arbitration: str = "HIGHEST_VERSION_AT_TIME"

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "window_id": self.window_id,
            "version_id": self.version_id,
            "policy_mode": self.policy_mode,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "blocks_target": self.blocks_target,
            "arbitration": self.arbitration,
        }


@dataclass(frozen=True)
class TombstoneMask:
    """Compiled generation-bound mask of unavailable dewars, racks, and cryoboxes."""

    generation_id: int
    config_hash: str
    eval_timestamp_utc: str
    masked_dewars: frozenset[str]
    masked_racks: frozenset[str]
    masked_boxes: frozenset[str]
    active_window_ids: tuple[str, ...]
    overlap_conflicts: tuple[WindowOverlapConflict, ...]
    excursion_reasons: dict[str, str] = field(default_factory=dict)
    schedule_digest: str = ""
    box_block_reasons: dict[str, str] = field(default_factory=dict)
    effective_records: tuple[ActiveMaintenanceRecord, ...] = ()

    def is_box_masked(self, box_id: str, dewar_id: str, rack_id: str) -> bool:
        return (
            box_id in self.masked_boxes
            or rack_id in self.masked_racks
            or dewar_id in self.masked_dewars
        )

    def block_cause_for_box(self, box_id: str, dewar_id: str = "", rack_id: str = "") -> str:
        """Return the deterministic primary isolation cause for a masked box."""
        cause = self.box_block_reasons.get(box_id)
        if cause:
            return cause
        if box_id in self.masked_boxes:
            return BLOCK_CAUSE_OTHER
        if rack_id in self.masked_racks or dewar_id in self.masked_dewars:
            # Merged parent sets cannot distinguish maintenance from thermal after compilation;
            # the compiler always populates box_block_reasons for cascade boxes.
            return BLOCK_CAUSE_OTHER
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "config_hash": self.config_hash,
            "eval_timestamp_utc": self.eval_timestamp_utc,
            "masked_dewars": sorted(self.masked_dewars),
            "masked_racks": sorted(self.masked_racks),
            "masked_boxes": sorted(self.masked_boxes),
            "active_window_ids": list(self.active_window_ids),
            "schedule_digest": self.schedule_digest,
            "box_block_reasons": dict(sorted(self.box_block_reasons.items())),
            "effective_maintenance_records": [r.to_dict() for r in self.effective_records],
            "overlap_conflicts": [
                {
                    "target_id": c.target_id,
                    "winning_window_id": c.winning_window_id,
                    "winning_version_id": c.winning_version_id,
                    "overridden_window_id": c.overridden_window_id,
                    "overridden_version_id": c.overridden_version_id,
                    "overlap_start_epoch": c.overlap_start_epoch,
                    "overlap_end_epoch": c.overlap_end_epoch,
                    "status_code": c.status_code,
                }
                for c in self.overlap_conflicts
            ],
            "excursion_reasons": self.excursion_reasons,
        }
