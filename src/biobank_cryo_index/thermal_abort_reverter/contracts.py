"""Data contracts for thermal-excursion assessment and generation abort rollback."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from biobank_cryo_index.dewar_tombstone_map.contracts import ThermalExcursionEvent


@dataclass(frozen=True)
class ExcursionAssessment:
    """Risk assessment of thermal telemetry breaches across cryogenic zones."""

    breach_detected: bool
    breaching_excursions: tuple[ThermalExcursionEvent, ...]
    compromised_dewars: tuple[str, ...]
    compromised_racks: tuple[str, ...]
    affected_box_ids: tuple[str, ...]
    severity_summary: str


@dataclass(frozen=True)
class RollbackRequest:
    """Optimistic rollback request triggered by a thermal excursion or fault abort."""

    expected_active_generation: int
    target_generation_id: int | None
    trigger_excursions: tuple[ThermalExcursionEvent, ...] = ()
    reason: str = "thermal_excursion_abort"
    operator_id: str = "cryo_safety_daemon"
    abort_ts_utc: str = "2026-12-05T12:05:00Z"


@dataclass(frozen=True)
class RollbackOrder:
    """Auditable evacuation and generation-revert order produced on thermal abort."""

    order_id: str
    accepted: bool
    status_code: str
    from_generation_id: int
    to_generation_id: int
    restored_config_hash: str
    evacuated_box_ids: tuple[str, ...]
    tombstoned_dewars: tuple[str, ...]
    propagated_modules: tuple[str, ...]
    ledger_entry_id: str
    error_detail: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "accepted": self.accepted,
            "status_code": self.status_code,
            "from_generation_id": self.from_generation_id,
            "to_generation_id": self.to_generation_id,
            "restored_config_hash": self.restored_config_hash,
            "evacuated_box_ids": list(self.evacuated_box_ids),
            "tombstoned_dewars": list(self.tombstoned_dewars),
            "propagated_modules": list(self.propagated_modules),
            "ledger_entry_id": self.ledger_entry_id,
            "error_detail": self.error_detail,
            "metadata": self.metadata,
        }
