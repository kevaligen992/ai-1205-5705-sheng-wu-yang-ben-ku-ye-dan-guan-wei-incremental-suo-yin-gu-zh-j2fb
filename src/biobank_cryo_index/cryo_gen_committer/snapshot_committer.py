"""SQLite WAL optimistic-lock generation committer and downstream state propagator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from biobank_cryo_index.aliquot_slot_matcher.service import AliquotSlotMatcherService
from biobank_cryo_index.biobank_index_ledger.contracts import LedgerAppendRequest
from biobank_cryo_index.biobank_index_ledger.service import BiobankIndexLedgerService
from biobank_cryo_index.biosafety_dual_index.service import BiosafetyDualIndexService
from biobank_cryo_index.core.cryo_sqlite import (
    compute_config_hash,
    compute_payload_hash,
    load_json,
    open_wal_db,
    write_json_atomic,
)
from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState
from biobank_cryo_index.dewar_tombstone_map.contracts import (
    DewarMaintenanceWindow,
    ThermalExcursionEvent,
)
from biobank_cryo_index.dewar_tombstone_map.service import DewarTombstoneService

from .contracts import (
    CommitRequest,
    CommitResult,
    GenerationSnapshot,
    PropagationReceipt,
)


def _summarize_slots(states: tuple[ArbitratedRackState, ...]) -> dict[str, int]:
    return {
        "total_capacity": sum(s.capacity for s in states),
        "free_slots": sum(s.free_slots for s in states),
        "occupied_slots": sum(s.occupied_slots for s in states),
        "reserved_slots": sum(s.reserved_slots for s in states),
        "quarantined_slots": sum(s.quarantined_slots for s in states),
    }


class CryoGenerationCommitter:
    """Commits generation snapshots with SQLite WAL optimistic concurrency control."""

    def __init__(
        self,
        db_path: str | Path,
        snapshot_dir: str | Path,
        dual_index: BiosafetyDualIndexService | None = None,
        tombstones: DewarTombstoneService | None = None,
        matcher: AliquotSlotMatcherService | None = None,
        ledger: BiobankIndexLedgerService | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.snapshot_dir = Path(snapshot_dir)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._dual_index = dual_index
        self._tombstones = tombstones
        self._matcher = matcher
        self._ledger = ledger
        conn = open_wal_db(self.db_path)
        conn.close()

    def current_active_generation(self) -> int:
        conn = open_wal_db(self.db_path)
        try:
            row = conn.execute(
                "SELECT active_generation_id FROM cryo_active_pointer WHERE singleton_id = 1"
            ).fetchone()
            return int(row["active_generation_id"]) if row is not None else 0
        finally:
            conn.close()

    def _propagate_downstream(
        self,
        snapshot: GenerationSnapshot,
        config_params: dict[str, Any] | None = None,
    ) -> tuple[int, int, int, int, list[str]]:
        """Push a snapshot into tombstone/dual/matcher caches. Returns diagnostics."""
        indexing_cfg = (config_params or {}).get("indexing", {})
        bm25_k1 = indexing_cfg.get("bm25_k1")
        bm25_b = indexing_cfg.get("bm25_b")

        propagated: list[str] = []
        dual_cleared = 0
        tomb_inv = 0
        matcher_cleared = 0
        masked_boxes = snapshot.masked_count

        if self._tombstones is not None:
            mask = self._tombstones.on_generation_updated(
                generation_id=snapshot.generation_id,
                config_hash=snapshot.config_hash,
                rack_states=snapshot.rack_states,
                excursions=snapshot.excursions,
                windows=snapshot.windows,
                eval_timestamp_utc=snapshot.committed_at_utc,
            )
            tomb_inv = self._tombstones.invalidation_count()
            masked_boxes = len(mask.masked_boxes)
            propagated.append("dewar_tombstone_map")

        if self._dual_index is not None:
            dual_cleared = self._dual_index.on_generation_updated(
                generation_id=snapshot.generation_id,
                config_hash=snapshot.config_hash,
                states=snapshot.rack_states,
                bm25_k1=bm25_k1,
                bm25_b=bm25_b,
            )
            propagated.append("biosafety_dual_index")

        if self._matcher is not None:
            matcher_cleared = self._matcher.on_generation_updated(
                generation_id=snapshot.generation_id,
                config_hash=snapshot.config_hash,
            )
            propagated.append("aliquot_slot_matcher")

        return dual_cleared, tomb_inv, matcher_cleared, masked_boxes, propagated

    def hydrate_active_services(
        self,
        config_params: dict[str, Any] | None = None,
    ) -> PropagationReceipt | None:
        """Rebuild in-memory indexes from the persisted active generation after a restart.

        Selection must be able to answer "which book snapshot and maintenance arrangement
        are in force" in a fresh process: the active SQLite pointer plus its atomic JSON
        snapshot are the source of truth, and the same downstream propagation (including the
        versioned window bundle) is replayed without appending a duplicate ledger entry.
        """
        current_gen = self.current_active_generation()
        if current_gen < 1:
            return None
        snapshot = self.load_snapshot(current_gen)
        if snapshot is None:
            return None

        dual_cleared, tomb_inv, matcher_cleared, _masked_boxes, propagated = (
            self._propagate_downstream(snapshot, config_params)
        )
        return PropagationReceipt(
            generation_id=snapshot.generation_id,
            config_hash=snapshot.config_hash,
            dual_index_cleared=dual_cleared,
            tombstone_invalidations=tomb_inv,
            matcher_cleared=matcher_cleared,
            ledger_entry_id="",
            propagated_modules=tuple(propagated),
        )

    def _propagate_generation(
        self,
        snapshot: GenerationSnapshot,
        event_type: str,
        from_gen: int,
        config_params: dict[str, Any] | None = None,
    ) -> PropagationReceipt:
        dual_cleared, tomb_inv, matcher_cleared, masked_boxes, propagated = (
            self._propagate_downstream(snapshot, config_params)
        )

        ledger_id = ""
        if self._ledger is not None:
            slots = _summarize_slots(snapshot.rack_states)
            idem_key = f"{event_type}:{from_gen}->{snapshot.generation_id}:{snapshot.state_hash}:{snapshot.committed_at_utc}"
            entry = self._ledger.append_entry(
                LedgerAppendRequest(
                    idempotency_key=idem_key,
                    event_type=event_type,
                    from_generation_id=from_gen,
                    to_generation_id=snapshot.generation_id,
                    config_hash=snapshot.config_hash,
                    state_hash=snapshot.state_hash,
                    total_capacity=slots["total_capacity"],
                    free_slots=slots["free_slots"],
                    occupied_slots=slots["occupied_slots"],
                    reserved_slots=slots["reserved_slots"],
                    quarantined_slots=slots["quarantined_slots"],
                    masked_boxes=masked_boxes,
                    recorded_at_utc=snapshot.committed_at_utc,
                    details={
                        "reason": snapshot.reason,
                        "operator_id": snapshot.operator_id,
                        "snapshot_path": snapshot.snapshot_path,
                    },
                )
            )
            ledger_id = entry.entry_id
            propagated.append("biobank_index_ledger")

        return PropagationReceipt(
            generation_id=snapshot.generation_id,
            config_hash=snapshot.config_hash,
            dual_index_cleared=dual_cleared,
            tombstone_invalidations=tomb_inv,
            matcher_cleared=matcher_cleared,
            ledger_entry_id=ledger_id,
            propagated_modules=tuple(propagated),
        )

    def commit(self, req: CommitRequest) -> CommitResult:
        """Commit new generation using SQLite WAL optimistic version check."""
        ordered_states = tuple(sorted(req.rack_states, key=lambda s: s.box_id))
        config_hash = compute_config_hash(req.config_params)
        state_payload = [s.to_dict() for s in ordered_states]
        state_hash = compute_payload_hash(
            {
                "states": state_payload,
                "excursions": [e.excursion_id for e in req.excursions],
                "windows": [(w.window_id, w.version_id) for w in req.windows],
            }
        )[:16]

        conn = open_wal_db(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            ptr = conn.execute(
                "SELECT active_generation_id FROM cryo_active_pointer WHERE singleton_id = 1"
            ).fetchone()
            current_gen = int(ptr["active_generation_id"]) if ptr is not None else 0

            if req.expected_generation != current_gen:
                conn.execute("ROLLBACK;")
                return CommitResult(
                    accepted=False,
                    status_code="STALE_GENERATION_CONFLICT",
                    active_generation_id=current_gen,
                    error_detail=(
                        f"Expected generation {req.expected_generation}, but active generation is {current_gen}"
                    ),
                )

            max_row = conn.execute("SELECT COALESCE(MAX(generation_id), 0) AS mx FROM cryo_generations").fetchone()
            new_gen = int(max_row["mx"]) + 1
            snapshot_file = self.snapshot_dir / f"gen_{new_gen:06d}.json"
            masked_est = sum(1 for s in ordered_states if s.is_quarantined)

            snapshot = GenerationSnapshot(
                generation_id=new_gen,
                parent_generation_id=current_gen,
                config_hash=config_hash,
                state_hash=state_hash,
                status="ACTIVE",
                box_count=len(ordered_states),
                masked_count=masked_est,
                committed_at_utc=req.commit_ts_utc,
                operator_id=req.operator_id,
                reason=req.reason,
                snapshot_path=str(snapshot_file),
                rack_states=ordered_states,
                excursions=req.excursions,
                windows=req.windows,
            )
            write_json_atomic(snapshot_file, snapshot.to_dict())

            if current_gen > 0:
                conn.execute(
                    "UPDATE cryo_generations SET status = 'SUPERSEDED' WHERE generation_id = ?",
                    (current_gen,),
                )
            conn.execute(
                """
                INSERT INTO cryo_generations (
                    generation_id, parent_generation_id, config_hash, state_hash, status,
                    box_count, masked_count, committed_at_utc, operator_id, reason, snapshot_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_gen,
                    current_gen,
                    config_hash,
                    state_hash,
                    "ACTIVE",
                    len(ordered_states),
                    masked_est,
                    req.commit_ts_utc,
                    req.operator_id,
                    req.reason,
                    str(snapshot_file),
                ),
            )
            conn.execute(
                """
                INSERT INTO cryo_active_pointer (singleton_id, active_generation_id, config_hash, updated_at_utc)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    active_generation_id = excluded.active_generation_id,
                    config_hash = excluded.config_hash,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (new_gen, config_hash, req.commit_ts_utc),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        receipt = self._propagate_generation(
            snapshot=snapshot,
            event_type="COMMIT",
            from_gen=current_gen,
            config_params=req.config_params,
        )
        return CommitResult(
            accepted=True,
            status_code="COMMITTED",
            active_generation_id=new_gen,
            snapshot=snapshot,
            propagation=receipt,
        )

    def load_snapshot(self, generation_id: int) -> GenerationSnapshot | None:
        conn = open_wal_db(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM cryo_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if row is None:
                return None
            raw = load_json(row["snapshot_path"])
            return GenerationSnapshot(
                generation_id=int(raw["generation_id"]),
                parent_generation_id=int(raw["parent_generation_id"]),
                config_hash=str(raw["config_hash"]),
                state_hash=str(raw["state_hash"]),
                status=str(row["status"]),
                box_count=int(raw["box_count"]),
                masked_count=int(raw["masked_count"]),
                committed_at_utc=str(raw["committed_at_utc"]),
                operator_id=str(raw["operator_id"]),
                reason=str(raw["reason"]),
                snapshot_path=str(row["snapshot_path"]),
                rack_states=tuple(ArbitratedRackState.from_dict(s) for s in raw["rack_states"]),
                excursions=tuple(ThermalExcursionEvent.from_dict(e) for e in raw.get("excursions", ())),
                windows=tuple(DewarMaintenanceWindow.from_dict(w) for w in raw.get("windows", ())),
            )
        finally:
            conn.close()

    def restore_generation_pointer(
        self,
        expected_active_generation: int,
        target_generation_id: int,
        revert_ts_utc: str,
        reason: str,
        operator_id: str,
        extra_excursions: tuple[ThermalExcursionEvent, ...] = (),
    ) -> CommitResult:
        """Atomically revert active generation pointer with optimistic check and propagate."""
        if target_generation_id < 1:
            return CommitResult(
                accepted=False,
                status_code="INVALID_TARGET_GENERATION",
                active_generation_id=self.current_active_generation(),
                error_detail=f"Target generation must be >= 1, got {target_generation_id}",
            )

        conn = open_wal_db(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            ptr = conn.execute(
                "SELECT active_generation_id FROM cryo_active_pointer WHERE singleton_id = 1"
            ).fetchone()
            current_gen = int(ptr["active_generation_id"]) if ptr is not None else 0
            if current_gen != expected_active_generation:
                conn.execute("ROLLBACK;")
                return CommitResult(
                    accepted=False,
                    status_code="STALE_ROLLBACK_CONFLICT",
                    active_generation_id=current_gen,
                    error_detail=(
                        f"Expected active generation {expected_active_generation}, found {current_gen}"
                    ),
                )

            target_row = conn.execute(
                "SELECT * FROM cryo_generations WHERE generation_id = ?",
                (target_generation_id,),
            ).fetchone()
            if target_row is None:
                conn.execute("ROLLBACK;")
                return CommitResult(
                    accepted=False,
                    status_code="TARGET_GENERATION_NOT_FOUND",
                    active_generation_id=current_gen,
                    error_detail=f"Target generation {target_generation_id} does not exist",
                )

            conn.execute(
                "UPDATE cryo_generations SET status = 'REVERTED' WHERE generation_id = ?",
                (current_gen,),
            )
            conn.execute(
                "UPDATE cryo_generations SET status = 'ACTIVE' WHERE generation_id = ?",
                (target_generation_id,),
            )
            conn.execute(
                """
                UPDATE cryo_active_pointer
                SET active_generation_id = ?, config_hash = ?, updated_at_utc = ?
                WHERE singleton_id = 1
                """,
                (target_generation_id, str(target_row["config_hash"]), revert_ts_utc),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        restored = self.load_snapshot(target_generation_id)
        if restored is None:
            return CommitResult(
                accepted=False,
                status_code="SNAPSHOT_LOAD_FAILED",
                active_generation_id=target_generation_id,
                error_detail="Restored snapshot missing on disk",
            )

        merged_excursions = restored.excursions + extra_excursions
        patched_snapshot = GenerationSnapshot(
            generation_id=restored.generation_id,
            parent_generation_id=restored.parent_generation_id,
            config_hash=restored.config_hash,
            state_hash=restored.state_hash,
            status="ACTIVE",
            box_count=restored.box_count,
            masked_count=restored.masked_count,
            committed_at_utc=revert_ts_utc,
            operator_id=operator_id,
            reason=reason,
            snapshot_path=restored.snapshot_path,
            rack_states=restored.rack_states,
            excursions=merged_excursions,
            windows=restored.windows,
        )
        receipt = self._propagate_generation(
            snapshot=patched_snapshot,
            event_type="ROLLBACK",
            from_gen=expected_active_generation,
            config_params=None,
        )
        return CommitResult(
            accepted=True,
            status_code="REVERTED",
            active_generation_id=target_generation_id,
            snapshot=patched_snapshot,
            propagation=receipt,
        )

    def list_generations(self) -> list[dict[str, Any]]:
        conn = open_wal_db(self.db_path)
        try:
            rows = conn.execute(
                "SELECT generation_id, parent_generation_id, config_hash, state_hash, status, box_count, masked_count, committed_at_utc, operator_id, reason FROM cryo_generations ORDER BY generation_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
