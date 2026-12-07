"""End-to-end biobank cryogenic indexing, retrieval, and thermal-abort pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from biobank_cryo_index.aliquot_slot_matcher.contracts import AliquotMatchQuery
from biobank_cryo_index.aliquot_slot_matcher.service import AliquotSlotMatcherService
from biobank_cryo_index.biobank_index_ledger.service import BiobankIndexLedgerService
from biobank_cryo_index.biosafety_dual_index.service import BiosafetyDualIndexService
from biobank_cryo_index.core.cryo_sqlite import (
    load_json,
    resolve_project_path,
    resolve_writable_state_dir,
)
from biobank_cryo_index.cryo_gen_committer.contracts import CommitRequest, CommitResult
from biobank_cryo_index.cryo_gen_committer.service import CryoGenCommitterService
from biobank_cryo_index.cryo_rack_ingest.contracts import (
    CryoZoneSpec,
    IngestBatchReport,
    MaintenanceInterval,
)
from biobank_cryo_index.cryo_rack_ingest.service import CryoRackIngestService
from biobank_cryo_index.dewar_tombstone_map.contracts import (
    DewarMaintenanceWindow,
    ThermalExcursionEvent,
)
from biobank_cryo_index.dewar_tombstone_map.service import DewarTombstoneService
from biobank_cryo_index.thermal_abort_reverter.contracts import RollbackOrder, RollbackRequest
from biobank_cryo_index.thermal_abort_reverter.service import ThermalAbortReverterService


def _build_zone_specs(cfg: dict[str, Any]) -> dict[str, CryoZoneSpec]:
    specs: dict[str, CryoZoneSpec] = {}
    for zone_id, entry in cfg.get("zones", {}).items():
        specs[zone_id] = CryoZoneSpec(
            zone_id=zone_id,
            nominal_c=float(entry["nominal_c"]),
            min_c=float(entry["min_c"]),
            max_c=float(entry["max_c"]),
            excursion_breach_c=float(entry["excursion_breach_c"]),
        )
    return specs


class BiobankCryoPipeline:
    """Coordinates the 7 independent biobank cryogenic indexing and rollback services."""

    def __init__(
        self,
        config_path: str | Path | None = None,
        state_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        cfg_file = Path(config_path) if config_path else resolve_project_path(
            "configs/biobank_cryo.json", "BIOBANK_CONFIG_PATH"
        )
        self.config: dict[str, Any] = load_json(cfg_file)
        self.sample_dir = Path(sample_dir) if sample_dir else resolve_project_path(
            "sample_data", "BIOBANK_SAMPLE_DIR"
        )
        self.state_dir = resolve_writable_state_dir(state_dir)
        self.db_path = self.state_dir / "biobank_cryo.sqlite3"
        self.snapshot_dir = self.state_dir / "snapshots"

        zone_specs = _build_zone_specs(self.config)
        breach_overrides = {
            zid: spec.excursion_breach_c for zid, spec in zone_specs.items()
        }
        idx_cfg = self.config.get("indexing", {})

        self.ingest = CryoRackIngestService(zone_specs=zone_specs or None)
        self.dual_index = BiosafetyDualIndexService(
            bm25_k1=float(idx_cfg.get("bm25_k1", 1.4)),
            bm25_b=float(idx_cfg.get("bm25_b", 0.72)),
        )
        self.tombstones = DewarTombstoneService(zone_breach_overrides=breach_overrides or None)
        self.matcher = AliquotSlotMatcherService(
            dual_index=self.dual_index,
            tombstone_service=self.tombstones,
            fusion_mode=str(idx_cfg.get("fusion_mode", "rrf")),
            rrf_k=int(idx_cfg.get("rrf_k", 60)),
            sparse_weight=float(idx_cfg.get("sparse_weight", 0.55)),
            dense_weight=float(idx_cfg.get("dense_weight", 0.45)),
            softmax_temperature=float(idx_cfg.get("softmax_temperature", 0.85)),
            ips_decay_power=float(idx_cfg.get("ips_decay_power", 0.65)),
        )
        self.ledger = BiobankIndexLedgerService(self.db_path)
        self.committer = CryoGenCommitterService(
            db_path=self.db_path,
            snapshot_dir=self.snapshot_dir,
            dual_index=self.dual_index,
            tombstones=self.tombstones,
            matcher=self.matcher,
            ledger=self.ledger,
        )
        self.reverter = ThermalAbortReverterService(self.committer)

        # Restart/rehydrate: reconstruct the active generation's book slot snapshot AND its
        # versioned maintenance arrangement into the in-memory indexes so selection in a
        # fresh process binds to the same released record as the commit that published it.
        self.committer.hydrate_active_services(config_params=self.config)

    def ingest_deltas(
        self,
        raw_deltas: list[dict[str, Any]],
        raw_windows: list[dict[str, Any]] = (),
    ) -> IngestBatchReport:
        intervals = [
            MaintenanceInterval(
                window_id=str(w["window_id"]),
                target_id=str(w["target_id"]),
                start_utc=str(w["start_utc"]),
                end_utc=str(w["end_utc"]),
                reason=str(w.get("reason", "")),
            )
            for w in raw_windows
            if str(w.get("policy_mode", "MASK_ALL")).upper() != "ALLOW_ONLY"
        ]
        return self.ingest.ingest_deltas(
            events=raw_deltas,
            maintenance_windows=intervals,
            generation_id=self.committer.get_active_generation_id(),
        )

    def commit_deltas(
        self,
        expected_generation: int,
        raw_deltas: list[dict[str, Any]],
        raw_excursions: list[dict[str, Any]] = (),
        raw_windows: list[dict[str, Any]] = (),
        operator_id: str = "cryo_scheduler",
        commit_ts_utc: str = "2026-12-05T10:30:00Z",
        reason: str = "incremental_delta_commit",
    ) -> tuple[IngestBatchReport, CommitResult]:
        batch = self.ingest_deltas(raw_deltas, raw_windows=raw_windows)
        excursions = tuple(ThermalExcursionEvent.from_dict(e) for e in raw_excursions)
        windows = tuple(DewarMaintenanceWindow.from_dict(w) for w in raw_windows)
        result = self.committer.commit_generation(
            CommitRequest(
                expected_generation=expected_generation,
                rack_states=batch.all_states(),
                excursions=excursions,
                windows=windows,
                config_params=self.config,
                operator_id=operator_id,
                commit_ts_utc=commit_ts_utc,
                reason=reason,
            )
        )
        return batch, result

    @staticmethod
    def _query_eval_timestamp(query_dict: dict[str, Any]) -> str | None:
        """Extract the selection time point from a request using the contract's field names.

        The canonical field is ``eval_timestamp_utc`` (matching TombstoneMask); the aliases
        let maintenance console/scan gateways send their native ``at_utc``/``now_utc``
        payloads without a translation hop.
        """
        for key in (
            "eval_timestamp_utc",
            "eval_timestamp",
            "eval_time_utc",
            "eval_time",
            "query_time_utc",
            "query_time",
            "at_utc",
            "at",
            "now_utc",
            "now",
            "time_utc",
            "as_of_utc",
            "as_of",
            "timestamp_utc",
        ):
            value = query_dict.get(key)
            if value is not None and str(value).strip():
                return str(value)
        return None

    def search_slots(self, query_dict: dict[str, Any]) -> dict[str, Any]:
        query = AliquotMatchQuery(
            query_id=str(query_dict.get("query_id", "Q-ANON")),
            required_zone=str(query_dict["required_zone"]),
            required_bsl=int(query_dict["required_bsl"]),
            min_free_slots=int(query_dict.get("min_free_slots", 1)),
            temp_low_c=float(query_dict["temp_low_c"]) if query_dict.get("temp_low_c") is not None else None,
            temp_high_c=float(query_dict["temp_high_c"]) if query_dict.get("temp_high_c") is not None else None,
            tags=tuple(str(t) for t in query_dict.get("tags", ())),
            query_thermal_vec=tuple(float(x) for x in query_dict.get("query_thermal_vec", (0.9, 0.1, 0.85, 0.9))),
            top_k=int(query_dict.get("top_k", 5)),
            strict_bsl_isolation=bool(query_dict.get("strict_bsl_isolation", True)),
            expected_generation_id=query_dict.get("expected_generation_id"),
            expected_config_hash=query_dict.get("expected_config_hash"),
            historical_positions={str(k): int(v) for k, v in query_dict.get("historical_positions", {}).items()},
            eval_timestamp_utc=self._query_eval_timestamp(query_dict),
        )
        return self.matcher.match_slots(query).to_dict()

    def rollback_on_excursion(
        self,
        expected_active_generation: int,
        target_generation_id: int | None,
        raw_excursions: list[dict[str, Any]],
        reason: str = "thermal_excursion_abort",
        operator_id: str = "cryo_safety_daemon",
        abort_ts_utc: str = "2026-12-05T12:05:00Z",
    ) -> RollbackOrder:
        excursions = tuple(ThermalExcursionEvent.from_dict(e) for e in raw_excursions)
        return self.reverter.revert_on_abort(
            RollbackRequest(
                expected_active_generation=expected_active_generation,
                target_generation_id=target_generation_id,
                trigger_excursions=excursions,
                reason=reason,
                operator_id=operator_id,
                abort_ts_utc=abort_ts_utc,
            )
        )

    def _load_sample_bundle(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        deltas = load_json(self.sample_dir / "cryo_rack_deltas.json")
        excursions = load_json(self.sample_dir / "thermal_excursions_and_windows.json")
        queries = load_json(self.sample_dir / "aliquot_search_queries.json")
        return deltas, excursions, queries

    def run_demo(self) -> dict[str, Any]:
        """Execute clean baseline ingest -> commit -> hybrid search -> ledger audit."""
        deltas_doc, exc_doc, queries_doc = self._load_sample_bundle()
        expected_gen = self.committer.get_active_generation_id()

        batch, commit_res = self.commit_deltas(
            expected_generation=expected_gen,
            raw_deltas=deltas_doc["baseline_deltas"],
            raw_excursions=exc_doc["nominal_excursions"],
            raw_windows=exc_doc["baseline_windows"],
            operator_id="cli_demo",
            commit_ts_utc="2026-12-05T10:30:00Z",
            reason="baseline_biobank_snapshot",
        )

        queries_with_gold: list[tuple[AliquotMatchQuery, set[str]]] = []
        search_results: list[dict[str, Any]] = []
        for q in queries_doc["queries"]:
            gold = set(q.get("relevant_box_ids") or q.get("relevant_box_ids_baseline") or [])
            match_q = AliquotMatchQuery(
                query_id=str(q["query_id"]),
                required_zone=str(q["required_zone"]),
                required_bsl=int(q["required_bsl"]),
                min_free_slots=int(q["min_free_slots"]),
                temp_low_c=float(q["temp_low_c"]),
                temp_high_c=float(q["temp_high_c"]),
                tags=tuple(q["tags"]),
                query_thermal_vec=tuple(q["query_thermal_vec"]),
                top_k=int(q["top_k"]),
                strict_bsl_isolation=bool(q["strict_bsl_isolation"]),
                historical_positions=q.get("historical_positions", {}),
            )
            queries_with_gold.append((match_q, gold))
            search_results.append(self.matcher.match_slots(match_q).to_dict())

        eval_report = self.matcher.evaluate_queries(queries_with_gold)
        audit = self.ledger.verify_audit_chain()

        return {
            "mode": "demo",
            "state_dir": str(self.state_dir),
            "active_generation_id": self.committer.get_active_generation_id(),
            "ingest_summary": {
                "accepted_boxes": len(batch.accepted_states),
                "quarantined_boxes": len(batch.quarantined_states),
                "conflicts_arbitrated": len(batch.conflicts),
                "rejected_deltas": len(batch.rejected),
                "zone_free_slots": batch.zone_free_slots,
            },
            "commit": commit_res.to_dict(),
            "search_results": search_results,
            "retrieval_eval": eval_report,
            "ledger_audit": audit.to_dict(),
        }

    def run_degraded(self) -> dict[str, Any]:
        """Execute degraded scenario: dirty deltas, thermal breach, stale commit reject, and abort rollback."""
        deltas_doc, exc_doc, queries_doc = self._load_sample_bundle()
        base_gen = self.committer.get_active_generation_id()
        if base_gen == 0:
            _, base_commit = self.commit_deltas(
                expected_generation=0,
                raw_deltas=deltas_doc["baseline_deltas"],
                raw_excursions=exc_doc["nominal_excursions"],
                raw_windows=exc_doc["baseline_windows"],
                operator_id="cli_degraded_init",
                commit_ts_utc="2026-12-05T10:30:00Z",
                reason="baseline_before_degraded",
            )
            base_gen = base_commit.active_generation_id

        dirty_batch, degraded_commit = self.commit_deltas(
            expected_generation=base_gen,
            raw_deltas=deltas_doc["dirty_incremental_deltas"],
            raw_excursions=exc_doc["critical_excursions"],
            raw_windows=exc_doc["degraded_windows"],
            operator_id="cli_degraded_ingest",
            commit_ts_utc="2026-12-05T12:00:00Z",
            reason="dirty_stream_with_thermal_breach",
        )

        # Demonstrate stale commit with outdated generation is rejected
        stale_attempt = self.committer.commit_generation(
            CommitRequest(
                expected_generation=base_gen,
                rack_states=dirty_batch.all_states(),
                config_params=self.config,
                operator_id="stale_worker",
                commit_ts_utc="2026-12-05T12:01:00Z",
                reason="stale_overwrite_attempt",
            )
        )

        # Query BSL-3 during excursion: empty relevant set handled cleanly without ZeroDivisionError
        q_bsl3 = next(q for q in queries_doc["queries"] if q["query_id"] == "Q-VIRAL-BSL3")
        bsl3_match = self.search_slots(q_bsl3)
        eval_degraded = self.matcher.evaluate_queries(
            [
                (
                    AliquotMatchQuery(
                        query_id=q_bsl3["query_id"],
                        required_zone=q_bsl3["required_zone"],
                        required_bsl=q_bsl3["required_bsl"],
                        min_free_slots=q_bsl3["min_free_slots"],
                        temp_low_c=q_bsl3["temp_low_c"],
                        temp_high_c=q_bsl3["temp_high_c"],
                        tags=tuple(q_bsl3["tags"]),
                        query_thermal_vec=tuple(q_bsl3["query_thermal_vec"]),
                        top_k=q_bsl3["top_k"],
                    ),
                    set(q_bsl3.get("relevant_box_ids_degraded", [])),
                )
            ]
        )

        rollback_order = self.rollback_on_excursion(
            expected_active_generation=degraded_commit.active_generation_id,
            target_generation_id=base_gen,
            raw_excursions=exc_doc["critical_excursions"],
            reason="ln2_dewar_02_breached_minus_150c",
            operator_id="cryo_safety_daemon",
            abort_ts_utc="2026-12-05T12:05:00Z",
        )
        tombstone_after = self.tombstones.current_mask()
        audit = self.ledger.verify_audit_chain()

        return {
            "mode": "degraded",
            "state_dir": str(self.state_dir),
            "dirty_ingest_summary": {
                "accepted": len(dirty_batch.accepted_states),
                "quarantined": len(dirty_batch.quarantined_states),
                "rejected": [
                    {"event_id": r.event_id, "reason_code": r.reason_code}
                    for r in dirty_batch.rejected
                ],
            },
            "degraded_commit": degraded_commit.to_dict(),
            "stale_commit_rejected": stale_attempt.to_dict(),
            "bsl3_query_during_excursion": bsl3_match,
            "degraded_eval": eval_degraded,
            "rollback_order": rollback_order.to_dict(),
            "tombstone_after_rollback": tombstone_after.to_dict() if tombstone_after else None,
            "active_generation_after_rollback": self.committer.get_active_generation_id(),
            "ledger_audit": audit.to_dict(),
        }
