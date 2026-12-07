"""Data contracts for optimistic generation commit and cross-module state propagation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState
from biobank_cryo_index.dewar_tombstone_map.contracts import (
    DewarMaintenanceWindow,
    ThermalExcursionEvent,
)


@dataclass(frozen=True)
class CommitRequest:
    """Optimistic generation commit payload with expected parent generation."""

    expected_generation: int
    rack_states: tuple[ArbitratedRackState, ...]
    excursions: tuple[ThermalExcursionEvent, ...] = ()
    windows: tuple[DewarMaintenanceWindow, ...] = ()
    config_params: dict[str, Any] = field(default_factory=dict)
    operator_id: str = "cryo_scheduler"
    commit_ts_utc: str = "2026-12-05T12:00:00Z"
    reason: str = "incremental_delta_commit"


@dataclass(frozen=True)
class GenerationSnapshot:
    """Committed biobank generation state persisted in SQLite WAL and atomic JSON."""

    generation_id: int
    parent_generation_id: int
    config_hash: str
    state_hash: str
    status: str
    box_count: int
    masked_count: int
    committed_at_utc: str
    operator_id: str
    reason: str
    snapshot_path: str
    rack_states: tuple[ArbitratedRackState, ...]
    excursions: tuple[ThermalExcursionEvent, ...] = ()
    windows: tuple[DewarMaintenanceWindow, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "parent_generation_id": self.parent_generation_id,
            "config_hash": self.config_hash,
            "state_hash": self.state_hash,
            "status": self.status,
            "box_count": self.box_count,
            "masked_count": self.masked_count,
            "committed_at_utc": self.committed_at_utc,
            "operator_id": self.operator_id,
            "reason": self.reason,
            "snapshot_path": self.snapshot_path,
            "rack_states": [s.to_dict() for s in self.rack_states],
            "excursions": [
                {
                    "excursion_id": e.excursion_id,
                    "dewar_id": e.dewar_id,
                    "rack_id": e.rack_id,
                    "zone": e.zone,
                    "measured_temp_c": e.measured_temp_c,
                    "breach_threshold_c": e.breach_threshold_c,
                    "detected_at_utc": e.detected_at_utc,
                    "severity": e.severity,
                }
                for e in self.excursions
            ],
            "windows": [
                {
                    "window_id": w.window_id,
                    "target_id": w.target_id,
                    "start_utc": w.start_utc,
                    "end_utc": w.end_utc,
                    "version_id": w.version_id,
                    "policy_mode": w.policy_mode,
                    "reason": w.reason,
                }
                for w in self.windows
            ],
        }


@dataclass(frozen=True)
class PropagationReceipt:
    """Record of cache invalidation and generation propagation across sibling services."""

    generation_id: int
    config_hash: str
    dual_index_cleared: int
    tombstone_invalidations: int
    matcher_cleared: int
    ledger_entry_id: str
    propagated_modules: tuple[str, ...]


@dataclass(frozen=True)
class CommitResult:
    """Outcome of an optimistic generation commit attempt."""

    accepted: bool
    status_code: str
    active_generation_id: int
    snapshot: GenerationSnapshot | None = None
    propagation: PropagationReceipt | None = None
    error_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "status_code": self.status_code,
            "active_generation_id": self.active_generation_id,
            "config_hash": self.snapshot.config_hash if self.snapshot else "",
            "state_hash": self.snapshot.state_hash if self.snapshot else "",
            "snapshot_path": self.snapshot.snapshot_path if self.snapshot else "",
            "propagation": (
                {
                    "generation_id": self.propagation.generation_id,
                    "config_hash": self.propagation.config_hash,
                    "dual_index_cleared": self.propagation.dual_index_cleared,
                    "tombstone_invalidations": self.propagation.tombstone_invalidations,
                    "matcher_cleared": self.propagation.matcher_cleared,
                    "ledger_entry_id": self.propagation.ledger_entry_id,
                    "propagated_modules": list(self.propagation.propagated_modules),
                }
                if self.propagation
                else None
            ),
            "error_detail": self.error_detail,
        }
