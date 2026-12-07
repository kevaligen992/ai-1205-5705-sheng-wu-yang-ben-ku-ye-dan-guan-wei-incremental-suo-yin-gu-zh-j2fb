"""Public facade service for optimistic generation commit and state propagation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from biobank_cryo_index.aliquot_slot_matcher.service import AliquotSlotMatcherService
from biobank_cryo_index.biobank_index_ledger.service import BiobankIndexLedgerService
from biobank_cryo_index.biosafety_dual_index.service import BiosafetyDualIndexService
from biobank_cryo_index.dewar_tombstone_map.contracts import ThermalExcursionEvent
from biobank_cryo_index.dewar_tombstone_map.service import DewarTombstoneService

from .contracts import CommitRequest, CommitResult, GenerationSnapshot
from .snapshot_committer import CryoGenerationCommitter


class CryoGenCommitterService:
    """Commits biobank rack generations with SQLite WAL optimistic version locks."""

    def __init__(
        self,
        db_path: str | Path,
        snapshot_dir: str | Path,
        dual_index: BiosafetyDualIndexService | None = None,
        tombstones: DewarTombstoneService | None = None,
        matcher: AliquotSlotMatcherService | None = None,
        ledger: BiobankIndexLedgerService | None = None,
    ) -> None:
        self._committer = CryoGenerationCommitter(
            db_path=db_path,
            snapshot_dir=snapshot_dir,
            dual_index=dual_index,
            tombstones=tombstones,
            matcher=matcher,
            ledger=ledger,
        )

    def commit_generation(self, request: CommitRequest) -> CommitResult:
        return self._committer.commit(request)

    def hydrate_active_services(self, config_params: dict | None = None):
        """Rebuild in-memory indexes from the persisted active generation after restart."""
        return self._committer.hydrate_active_services(config_params)

    def get_active_generation_id(self) -> int:
        return self._committer.current_active_generation()

    def get_snapshot(self, generation_id: int) -> GenerationSnapshot | None:
        return self._committer.load_snapshot(generation_id)

    def list_snapshots(self) -> list[dict[str, Any]]:
        return self._committer.list_generations()

    def restore_generation_pointer(
        self,
        expected_active_generation: int,
        target_generation_id: int,
        revert_ts_utc: str,
        reason: str,
        operator_id: str,
        extra_excursions: tuple[ThermalExcursionEvent, ...] = (),
    ) -> CommitResult:
        return self._committer.restore_generation_pointer(
            expected_active_generation=expected_active_generation,
            target_generation_id=target_generation_id,
            revert_ts_utc=revert_ts_utc,
            reason=reason,
            operator_id=operator_id,
            extra_excursions=extra_excursions,
        )
