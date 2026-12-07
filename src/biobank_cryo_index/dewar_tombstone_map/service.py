"""Public facade service for dewar thermal tombstone masking and maintenance windows."""

from __future__ import annotations

from typing import Any, Iterable

from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState

from .contracts import DewarMaintenanceWindow, ThermalExcursionEvent, TombstoneMask
from .dewar_tombstone import GenerationTombstoneCache


class DewarTombstoneService:
    """Compiles and serves generation-bound tombstone masks across dewars, racks, and boxes."""

    def __init__(self, zone_breach_overrides: dict[str, float] | None = None) -> None:
        self._zone_breach_overrides = zone_breach_overrides
        self._cache = GenerationTombstoneCache()

    def on_generation_updated(
        self,
        generation_id: int,
        config_hash: str,
        rack_states: Iterable[ArbitratedRackState],
        excursions: Iterable[ThermalExcursionEvent | dict[str, Any]] = (),
        windows: Iterable[DewarMaintenanceWindow | dict[str, Any]] = (),
        eval_timestamp_utc: str = "2026-12-05T12:00:00Z",
    ) -> TombstoneMask:
        parsed_exc = [
            e if isinstance(e, ThermalExcursionEvent) else ThermalExcursionEvent.from_dict(e)
            for e in excursions
        ]
        parsed_win = [
            w if isinstance(w, DewarMaintenanceWindow) else DewarMaintenanceWindow.from_dict(w)
            for w in windows
        ]
        return self._cache.refresh(
            excursions=parsed_exc,
            windows=parsed_win,
            rack_states=rack_states,
            eval_timestamp_utc=eval_timestamp_utc,
            generation_id=generation_id,
            config_hash=config_hash,
            zone_breach_overrides=self._zone_breach_overrides,
        )

    def current_mask(self) -> TombstoneMask | None:
        return self._cache.current_mask

    def invalidation_count(self) -> int:
        return self._cache.invalidations

    def is_masked(self, box_id: str, dewar_id: str, rack_id: str) -> bool:
        mask = self._cache.current_mask
        if mask is None:
            return False
        return mask.is_box_masked(box_id, dewar_id, rack_id)
