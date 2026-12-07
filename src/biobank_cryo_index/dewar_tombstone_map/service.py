"""Public facade service for dewar thermal tombstone masking and maintenance windows."""

from __future__ import annotations

from typing import Any, Iterable

from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState

from .contracts import DewarMaintenanceWindow, ThermalExcursionEvent, TombstoneMask
from .dewar_tombstone import (
    DEFAULT_EVAL_TIMESTAMP_UTC,
    GenerationTombstoneCache,
    MaintenanceResolution,
    resolve_maintenance_at,
)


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

    def selection_fingerprint(self) -> str:
        """Fingerprint of the bound release's filtering inputs (schedule + excursions + slots)."""
        return self._cache.selection_fingerprint

    def anchor_timestamp_utc(self) -> str | None:
        """Release anchor time at which the active mask was compiled during propagation."""
        mask = self._cache.current_mask
        return mask.eval_timestamp_utc if mask is not None else None

    def default_eval_timestamp_utc(self) -> str:
        return DEFAULT_EVAL_TIMESTAMP_UTC

    def resolve_mask_at(self, eval_timestamp_utc: str | None = None) -> TombstoneMask | None:
        """Project the bound released maintenance/excursion schedule at ``eval_timestamp_utc``.

        With ``None`` the release-anchor mask is returned (legacy behaviour).  Query-time
        selection always passes the resolved query time so entering/leaving a window changes
        the mask inside the same inventory generation.
        """
        if eval_timestamp_utc is None:
            return self._cache.current_mask
        return self._cache.compile_at(eval_timestamp_utc)

    def mask_at(self, eval_timestamp_utc: str) -> TombstoneMask | None:
        """Convenience alias for :meth:`resolve_mask_at` at an explicit time point."""
        return self.resolve_mask_at(eval_timestamp_utc)

    def resolve_maintenance_at(
        self, eval_timestamp_utc: str
    ) -> MaintenanceResolution | None:
        """Arbitrate the bound released window bundle at an explicit time point."""
        mask = self._cache.current_mask
        if mask is None:
            return None
        return resolve_maintenance_at(self._cache.bound_windows, eval_timestamp_utc)

    def is_masked(self, box_id: str, dewar_id: str, rack_id: str) -> bool:
        mask = self._cache.current_mask
        if mask is None:
            return False
        return mask.is_box_masked(box_id, dewar_id, rack_id)
