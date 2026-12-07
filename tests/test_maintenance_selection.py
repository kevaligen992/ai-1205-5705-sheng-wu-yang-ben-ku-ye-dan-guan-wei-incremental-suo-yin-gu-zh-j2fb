"""Regression tests for maintenance-window-aware slot selection receipts.

Covers the task contract:

* the search receipt's selectable boxes and isolation statistics tie out exactly;
* the query time point decides which released remaining-slot snapshot and maintenance
  arrangement are projected (query time -> release anchor -> deterministic default);
* an old MASK_ALL closure overlapping a new-version ALLOW_ONLY exemption is arbitrated by
  the same highest-version record on both release propagation and selection;
* within one inventory generation, entering a window blocks its boxes and leaving it
  restores healthy boxes automatically (half-open boundaries);
* maintenance rule updates invalidate prior selection results, while boxes without a new
  scan still participate using the book remaining slots.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from biobank_cryo_index.aliquot_slot_matcher import (  # noqa: E402
    AliquotMatchQuery,
    AliquotSlotMatcherService,
)
from biobank_cryo_index.biosafety_dual_index import BiosafetyDualIndexService  # noqa: E402
from biobank_cryo_index.cryo_rack_ingest import ArbitratedRackState  # noqa: E402
from biobank_cryo_index.dewar_tombstone_map import (  # noqa: E402
    DewarMaintenanceWindow,
    DewarTombstoneService,
)
from biobank_cryo_index.pipeline import BiobankCryoPipeline  # noqa: E402
from biobank_cryo_index.server import create_http_server  # noqa: E402

DAY = "2026-12-07"


def _state(box_id: str, rack_id: str, free_slots: int, dewar_id: str = "DEWAR-COLD-01") -> ArbitratedRackState:
    return ArbitratedRackState(
        box_id=box_id,
        dewar_id=dewar_id,
        rack_id=rack_id,
        zone="LN2_VAPOR",
        biosafety_level=2,
        box_format="9x9",
        capacity=81,
        free_slots=free_slots,
        occupied_slots=81 - free_slots,
        reserved_slots=0,
        quarantined_slots=0,
        temp_celsius=-190.5,
        is_quarantined=False,
        status_code="READY",
        specimen_tags=("pbmc", "oncology"),
        thermal_signature=(0.95, 0.08, 0.92, 0.94),
        winning_event_id=f"EV-{box_id}",
        winning_rule_id="R_SCANNER_SYNC",
        updated_at_utc=f"{DAY}T07:00:00Z",
    )


def _windows_v1() -> list[DewarMaintenanceWindow]:
    return [
        DewarMaintenanceWindow(
            "W-OLD-CLOSE-V1", "RACK-MAINT-01",
            f"{DAY}T08:00:00Z", f"{DAY}T12:00:00Z",
            version_id=1, policy_mode="MASK_ALL", reason="old_seal_closure",
        ),
        DewarMaintenanceWindow(
            "W-NEW-EXEMPT-V2", "RACK-MAINT-01",
            f"{DAY}T10:00:00Z", f"{DAY}T14:00:00Z",
            version_id=2, policy_mode="ALLOW_ONLY", reason="new_remote_exemption",
        ),
        DewarMaintenanceWindow(
            "W-REC-V1", "RACK-RECOVER-01",
            f"{DAY}T09:00:00Z", f"{DAY}T11:00:00Z",
            version_id=1, policy_mode="MASK_ALL", reason="probe_swap",
        ),
    ]


class TestMaintenanceSelectionReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self.dual = BiosafetyDualIndexService()
        self.tomb = DewarTombstoneService()
        self.matcher = AliquotSlotMatcherService(self.dual, self.tomb)
        self.states = [
            _state("BOX-MAINT-A", "RACK-MAINT-01", 33),
            _state("BOX-MAINT-B", "RACK-MAINT-01", 44),
            _state("BOX-REC-1", "RACK-RECOVER-01", 51),
            _state("BOX-HEALTHY-1", "RACK-HEALTHY-01", 60),
        ]
        self.windows = _windows_v1()
        self.dual.on_generation_updated(1, "cfg-maintenance", self.states)
        # Release propagation anchor sits before every window; query times drive projection.
        self.tomb.on_generation_updated(
            1, "cfg-maintenance", self.states,
            windows=self.windows, eval_timestamp_utc=f"{DAY}T07:30:00Z",
        )
        self.matcher.on_generation_updated(1, "cfg-maintenance")

    def _query(self, ts: str | None, qid: str = "Q-MAINT") -> AliquotMatchQuery:
        return AliquotMatchQuery(
            qid, "LN2_VAPOR", 2, tags=("pbmc",), top_k=10,
            eval_timestamp_utc=ts,
        )

    def _ids(self, outcome) -> set[str]:
        return {c.box_id for c in outcome.candidates}

    def test_receipt_counts_tie_selectable_boxes_to_isolation_stats(self) -> None:
        out = self.matcher.match_slots(self._query(f"{DAY}T09:00:00Z"))
        receipt = out.receipt
        self.assertIsNotNone(receipt)
        assert receipt is not None

        # One healthy box survives; the three boxes under active MASK windows are isolated.
        self.assertEqual(out.status_code, "OK")
        self.assertEqual(self._ids(out), {"BOX-HEALTHY-1"})
        self.assertEqual(out.masked_filtered_count, 3)

        # The receipt's own arithmetic must reconcile in one pass.
        self.assertEqual(receipt.scope_box_count, 4)
        self.assertEqual(receipt.selectable_box_count, 1)
        self.assertEqual(receipt.isolated_box_count, 3)
        self.assertTrue(receipt.reconciled)
        self.assertEqual(
            receipt.selectable_box_count + receipt.isolated_box_count,
            receipt.scope_box_count,
        )
        self.assertEqual(receipt.isolated_by_reason["MAINTENANCE_WINDOW"], 3)
        self.assertEqual(set(receipt.isolated_box_ids), {
            "BOX-MAINT-A", "BOX-MAINT-B", "BOX-REC-1",
        })
        self.assertEqual(receipt.selectable_box_ids, ("BOX-HEALTHY-1",))
        # Headline outcome fields mirror the receipt for receipt/reconciliation tooling.
        self.assertEqual(out.selectable_box_count, 1)
        self.assertEqual(out.isolated_box_count, 3)

        payload = out.to_dict()
        self.assertEqual(payload["receipt"]["counts"]["selectable_box_count"], 1)
        self.assertTrue(payload["receipt"]["counts"]["reconciled"])
        self.assertEqual(payload["selection_summary"]["isolated_box_count"], 3)
        self.assertEqual(payload["reconciliation"]["isolated_by_reason"], {"MAINTENANCE_WINDOW": 3})
        self.assertEqual(payload["receipt"]["maintenance_blocked_count"], 3)

    def test_entering_window_blocks_and_leaving_recovers_within_same_generation(self) -> None:
        gen_before = self.matcher.match_slots(self._query(f"{DAY}T09:00:00Z")).generation_id
        self.assertEqual(gen_before, 1)

        inside = self.matcher.match_slots(self._query(f"{DAY}T09:00:00Z", "Q-IN"))
        self.assertNotIn("BOX-MAINT-A", self._ids(inside))
        self.assertNotIn("BOX-MAINT-B", self._ids(inside))
        self.assertNotIn("BOX-REC-1", self._ids(inside))
        self.assertIn("BOX-HEALTHY-1", self._ids(inside))

        # 11:00 is the half-open end of W-REC-V1 ([09:00,11:00)) and inside the overlap
        # where the new v2 exemption wins on RACK-MAINT: every box is selectable again.
        recovered = self.matcher.match_slots(self._query(f"{DAY}T11:00:00Z", "Q-RECOVER"))
        self.assertEqual(recovered.generation_id, 1)
        self.assertEqual(self._ids(recovered), {
            "BOX-MAINT-A", "BOX-MAINT-B", "BOX-REC-1", "BOX-HEALTHY-1",
        })
        self.assertEqual(recovered.receipt.selectable_box_count, 4)
        self.assertEqual(recovered.receipt.isolated_box_count, 0)

        # After all windows end the healthy state is fully restored with no active records.
        after = self.matcher.match_slots(self._query(f"{DAY}T15:00:00Z", "Q-AFTER"))
        self.assertEqual(self._ids(after), {
            "BOX-MAINT-A", "BOX-MAINT-B", "BOX-REC-1", "BOX-HEALTHY-1",
        })
        self.assertEqual(after.receipt.effective_maintenance_records, ())

    def test_half_open_boundary_is_inclusive_at_start_exclusive_at_end(self) -> None:
        at_start = self.matcher.match_slots(self._query(f"{DAY}T09:00:00Z", "Q-START"))
        self.assertNotIn("BOX-REC-1", self._ids(at_start))  # [start, end) includes start

        at_end = self.matcher.match_slots(self._query(f"{DAY}T11:00:00Z", "Q-END"))
        self.assertIn("BOX-REC-1", self._ids(at_end))  # excludes end

    def test_overlapping_old_closure_and_new_exemption_have_one_winning_record(self) -> None:
        outcome = self.matcher.match_slots(self._query(f"{DAY}T11:00:00Z", "Q-OVERLAP"))
        receipt = outcome.receipt
        assert receipt is not None

        maint_records = [
            r for r in receipt.effective_maintenance_records if r["target_id"] == "RACK-MAINT-01"
        ]
        self.assertEqual(len(maint_records), 1)
        winner = maint_records[0]
        self.assertEqual(winner["window_id"], "W-NEW-EXEMPT-V2")
        self.assertEqual(winner["version_id"], 2)
        self.assertEqual(winner["policy_mode"], "ALLOW_ONLY")
        self.assertFalse(winner["blocks_target"])

        self.assertEqual(len(receipt.overlap_conflicts), 1)
        conflict = receipt.overlap_conflicts[0]
        self.assertEqual(conflict["status_code"], "WINDOW_OVERLAP_CONFLICT")
        self.assertEqual(conflict["winning_window_id"], "W-NEW-EXEMPT-V2")
        self.assertEqual(conflict["winning_version_id"], 2)
        self.assertEqual(conflict["overridden_window_id"], "W-OLD-CLOSE-V1")
        self.assertEqual(conflict["overridden_version_id"], 1)

        # At the old-only portion of the timeline the old closure is the valid record.
        early = self.matcher.match_slots(self._query(f"{DAY}T09:30:00Z", "Q-OLD-ONLY"))
        early_maint = [
            r for r in early.receipt.effective_maintenance_records if r["target_id"] == "RACK-MAINT-01"
        ]
        self.assertEqual(len(early_maint), 1)
        self.assertEqual(early_maint[0]["window_id"], "W-OLD-CLOSE-V1")
        self.assertTrue(early_maint[0]["blocks_target"])

    def test_same_time_query_is_cached_but_distinct_times_are_not(self) -> None:
        q = self._query(f"{DAY}T11:00:00Z", "Q-CACHE-TIME")
        first = self.matcher.match_slots(q)
        second = self.matcher.match_slots(q)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        other_time = self._query(f"{DAY}T10:30:00Z", "Q-CACHE-TIME")
        third = self.matcher.match_slots(other_time)
        self.assertFalse(third.cache_hit)
        # 10:30 lies in the overlap after the v2 exemption start -> MAINT boxes visible.
        self.assertIn("BOX-MAINT-A", self._ids(third))
        self.assertNotIn("BOX-REC-1", self._ids(third))  # W-REC runs until 11:00

    def test_time_point_spelling_aliases_are_accepted(self) -> None:
        for kw in ("eval_timestamp", "eval_time_utc", "at_utc", "now_utc"):
            q = AliquotMatchQuery(
                f"Q-ALIAS-{kw}", "LN2_VAPOR", 2, tags=("pbmc",), top_k=10,
                **{kw: f"{DAY}T09:00:00Z"},
            )
            self.assertEqual(q.resolved_eval_timestamp_utc, f"{DAY}T09:00:00Z")
            out = self.matcher.match_slots(q)
            self.assertEqual(out.receipt.eval_timestamp_utc, f"{DAY}T09:00:00Z")
            self.assertEqual(out.receipt.isolated_box_count, 3)

    def test_query_time_defaults_to_release_anchor(self) -> None:
        # No explicit time: the matcher uses the release propagation anchor 07:30, before any
        # window starts, so every book box is selectable and the receipt records the basis.
        out = self.matcher.match_slots(AliquotMatchQuery("Q-ANCHOR", "LN2_VAPOR", 2, tags=("pbmc",), top_k=10))
        self.assertEqual(out.receipt.eval_timestamp_utc, f"{DAY}T07:30:00Z")
        self.assertEqual(out.receipt.time_basis, "RELEASE_ANCHOR")
        self.assertEqual(out.receipt.selectable_box_count, 4)
        self.assertEqual(out.receipt.isolated_box_count, 0)

    def test_rule_update_same_generation_invalidates_old_selection(self) -> None:
        q = self._query(f"{DAY}T11:00:00Z", "Q-RULE-UPDATE")
        before = self.matcher.match_slots(q)
        self.assertIn("BOX-MAINT-A", self._ids(before))  # v2 exemption wins at 11:00
        self.assertTrue(self.matcher.match_slots(q).cache_hit)
        fp_before = self.tomb.selection_fingerprint()
        inv_before = self.matcher.invalidation_count()

        # Maintenance rule revised in place for the SAME inventory version/config; no scans.
        revised = [
            DewarMaintenanceWindow(
                "W-OLD-CLOSE-V1", "RACK-MAINT-01",
                f"{DAY}T08:00:00Z", f"{DAY}T12:00:00Z", 1, "MASK_ALL",
            ),
            DewarMaintenanceWindow(
                "W-MAINT-REVISED-V3", "RACK-MAINT-01",
                f"{DAY}T10:30:00Z", f"{DAY}T13:00:00Z", 3, "MASK_ALL",
                reason="revised_closure_no_rescan",
            ),
            self.windows[2],
        ]
        self.tomb.on_generation_updated(
            1, "cfg-maintenance", self.states,
            windows=revised, eval_timestamp_utc=f"{DAY}T07:45:00Z",
        )
        self.assertNotEqual(self.tomb.selection_fingerprint(), fp_before)

        after = self.matcher.match_slots(q)
        self.assertFalse(after.cache_hit, "rule update must invalidate the cached receipt")
        self.assertGreater(self.matcher.invalidation_count(), inv_before)
        self.assertNotIn("BOX-MAINT-A", self._ids(after))
        self.assertNotIn("BOX-MAINT-B", self._ids(after))
        # Boxes without a new scan keep participating on their book remaining slots.
        healthy = next(c for c in after.candidates if c.box_id == "BOX-HEALTHY-1")
        self.assertEqual(healthy.free_slots, 60)
        rec = next(c for c in after.candidates if c.box_id == "BOX-REC-1")
        self.assertEqual(rec.free_slots, 51)

        again = self.matcher.match_slots(q)
        self.assertTrue(again.cache_hit)


class TestReleaseAndSelectionAgreeOnRecord(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"
        self.pipe = BiobankCryoPipeline(state_dir=self.state_dir)
        self.deltas = [
            {
                "event_id": f"EV-{box}", "seq_no": i, "timestamp_utc": f"{DAY}T07:00:00Z",
                "dewar_id": "DEWAR-COLD-01", "rack_id": rack, "box_id": box,
                "zone": "LN2_VAPOR", "biosafety_level": 2, "box_format": "9x9",
                "free_slots": free, "occupied_slots": 81 - free, "reserved_slots": 0,
                "quarantined_slots": 0, "temp_celsius": -190.5,
                "rule_id": "R_SCANNER_SYNC", "rule_priority": 25, "op_type": "UPSERT",
                "specimen_tags": ["pbmc", "oncology"],
                "thermal_signature": [0.95, 0.08, 0.92, 0.94],
            }
            for i, (box, rack, free) in enumerate([
                ("BOX-MAINT-A", "RACK-MAINT-01", 33),
                ("BOX-MAINT-B", "RACK-MAINT-01", 44),
                ("BOX-HEALTHY-1", "RACK-HEALTHY-01", 60),
            ], start=1)
        ]
        self.windows = [
            {
                "window_id": "W-OLD-CLOSE-V1", "target_id": "RACK-MAINT-01",
                "start_utc": f"{DAY}T08:00:00Z", "end_utc": f"{DAY}T12:00:00Z",
                "version_id": 1, "policy_mode": "MASK_ALL", "reason": "old_closure",
            },
            {
                "window_id": "W-NEW-EXEMPT-V2", "target_id": "RACK-MAINT-01",
                "start_utc": f"{DAY}T10:00:00Z", "end_utc": f"{DAY}T14:00:00Z",
                "version_id": 2, "policy_mode": "ALLOW_ONLY", "reason": "new_exemption",
            },
        ]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_commit_release_and_search_share_the_same_winning_record(self) -> None:
        _, commit = self.pipe.commit_deltas(
            expected_generation=0, raw_deltas=self.deltas, raw_windows=self.windows,
            operator_id="maint-shift", commit_ts_utc=f"{DAY}T07:30:00Z",
            reason="maint_overlap_release",
        )
        self.assertTrue(commit.accepted, commit.error_detail)
        self.assertEqual(commit.active_generation_id, 1)

        # Release-time compiled mask carries the schedule-level conflict verdict.
        release_mask = self.pipe.tombstones.current_mask()
        self.assertIsNotNone(release_mask)
        self.assertEqual(len(release_mask.overlap_conflicts), 1)
        release_conflict = release_mask.overlap_conflicts[0]
        self.assertEqual(release_conflict.winning_window_id, "W-NEW-EXEMPT-V2")
        self.assertEqual(release_conflict.winning_version_id, 2)

        # Selection at the overlap time projects the same released schedule and must name
        # exactly the same valid record (v2 exemption) instead of re-arbitrating differently.
        result = self.pipe.search_slots({
            "query_id": "Q-RELEASE-AGREE", "required_zone": "LN2_VAPOR", "required_bsl": 2,
            "tags": ["pbmc"], "top_k": 10, "eval_timestamp_utc": f"{DAY}T11:00:00Z",
        })
        self.assertEqual(result["status_code"], "OK")
        receipt = result["receipt"]
        self.assertTrue(receipt["reconciled"])
        winners = [r for r in receipt["effective_maintenance_records"] if r["target_id"] == "RACK-MAINT-01"]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]["window_id"], release_conflict.winning_window_id)
        self.assertEqual(winners[0]["version_id"], release_conflict.winning_version_id)
        self.assertFalse(winners[0]["blocks_target"])
        self.assertEqual(receipt["overlap_conflicts"][0]["winning_window_id"],
                         release_conflict.winning_window_id)
        # The exemption lifts the old closure inside the overlap: maintained boxes selectable.
        self.assertEqual(
            {c["box_id"] for c in result["candidates"]},
            {"BOX-MAINT-A", "BOX-MAINT-B", "BOX-HEALTHY-1"},
        )

        # Inside the old-only window the release schedule projection blocks the rack.
        inside = self.pipe.search_slots({
            "query_id": "Q-RELEASE-INSIDE", "required_zone": "LN2_VAPOR", "required_bsl": 2,
            "tags": ["pbmc"], "top_k": 10, "eval_timestamp_utc": f"{DAY}T09:00:00Z",
        })
        self.assertEqual({c["box_id"] for c in inside["candidates"]}, {"BOX-HEALTHY-1"})
        self.assertEqual(inside["receipt"]["maintenance_blocked_count"], 2)
        self.assertEqual(inside["masked_filtered_count"], 2)

    def test_rule_update_commit_invalidates_old_result_and_keeps_book_slots(self) -> None:
        self.pipe.commit_deltas(
            expected_generation=0, raw_deltas=self.deltas, raw_windows=self.windows,
            commit_ts_utc=f"{DAY}T07:30:00Z", reason="v1_schedule",
        )
        q = {
            "query_id": "Q-RULE-COMMIT", "required_zone": "LN2_VAPOR", "required_bsl": 2,
            "tags": ["pbmc"], "top_k": 10, "eval_timestamp_utc": f"{DAY}T11:00:00Z",
        }
        first = self.pipe.search_slots(q)
        self.assertFalse(first["cache_hit"])
        self.assertTrue(self.pipe.search_slots(q)["cache_hit"])

        # Rule-only refresh shipped as a new release with identical scanner data (no rescan).
        revised_windows = [
            self.windows[0],
            {
                "window_id": "W-MAINT-REVISED-V3", "target_id": "RACK-MAINT-01",
                "start_utc": f"{DAY}T10:30:00Z", "end_utc": f"{DAY}T13:00:00Z",
                "version_id": 3, "policy_mode": "MASK_ALL", "reason": "revised_closure",
            },
        ]
        _, commit2 = self.pipe.commit_deltas(
            expected_generation=1, raw_deltas=self.deltas, raw_windows=revised_windows,
            commit_ts_utc=f"{DAY}T07:45:00Z", reason="rule_update_without_rescan",
        )
        self.assertTrue(commit2.accepted)
        self.assertEqual(commit2.active_generation_id, 2)

        after = self.pipe.search_slots(q)
        self.assertFalse(after["cache_hit"], "new release must invalidate prior selection")
        self.assertEqual(after["generation_id"], 2)
        self.assertEqual({c["box_id"] for c in after["candidates"]}, {"BOX-HEALTHY-1"})
        # Book remaining slots from the unchanged scan snapshot are still served verbatim.
        healthy = next(c for c in after["candidates"] if c["box_id"] == "BOX-HEALTHY-1")
        self.assertEqual(healthy["free_slots"], 60)
        # Dual index still carries every non-quarantined book box, including un-scanned ones.
        self.assertEqual(self.pipe.dual_index.cache_stats().segment_box_count, 3)

    def test_fresh_pipeline_hydrates_released_snapshot_and_schedule(self) -> None:
        """A new process opening the state dir reconstructs the same余位 + maintenance arrangement."""
        _, commit = self.pipe.commit_deltas(
            expected_generation=0, raw_deltas=self.deltas, raw_windows=self.windows,
            operator_id="maint-shift", commit_ts_utc=f"{DAY}T07:30:00Z",
            reason="persist_for_restart",
        )
        self.assertTrue(commit.accepted, commit.error_detail)

        restarted = BiobankCryoPipeline(state_dir=self.state_dir)
        self.assertEqual(restarted.committer.get_active_generation_id(), 1)
        self.assertEqual(restarted.dual_index.cache_stats().active_generation_id, 1)
        self.assertEqual(restarted.dual_index.cache_stats().segment_box_count, 3)
        self.assertIsNotNone(restarted.tombstones.current_mask())
        # Hydration replays downstream indexes but must not duplicate the audit ledger entry.
        self.assertEqual(len(restarted.ledger.list_entries()), 1)

        inside = restarted.search_slots({
            "query_id": "Q-RESTART-IN", "required_zone": "LN2_VAPOR", "required_bsl": 2,
            "tags": ["pbmc"], "top_k": 10, "eval_timestamp_utc": f"{DAY}T09:00:00Z",
        })
        self.assertEqual(inside["status_code"], "OK")
        self.assertEqual({c["box_id"] for c in inside["candidates"]}, {"BOX-HEALTHY-1"})
        self.assertEqual(inside["receipt"]["maintenance_blocked_count"], 2)

        overlap = restarted.search_slots({
            "query_id": "Q-RESTART-OVERLAP", "required_zone": "LN2_VAPOR", "required_bsl": 2,
            "tags": ["pbmc"], "top_k": 10, "eval_timestamp_utc": f"{DAY}T11:00:00Z",
        })
        self.assertEqual(
            {c["box_id"] for c in overlap["candidates"]},
            {"BOX-MAINT-A", "BOX-MAINT-B", "BOX-HEALTHY-1"},
        )
        winner = overlap["receipt"]["effective_maintenance_records"][0]
        self.assertEqual(winner["window_id"], "W-NEW-EXEMPT-V2")
        self.assertEqual(winner["version_id"], 2)

    def test_http_search_and_tombstone_projection_share_time_semantics(self) -> None:
        server, _ = create_http_server(
            host="127.0.0.1", port=0, state_dir=str(self.state_dir / "http"),
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            commit_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/biobank/commit",
                data=json.dumps({
                    "expected_generation": 0, "deltas": self.deltas, "windows": self.windows,
                    "commit_ts_utc": f"{DAY}T07:30:00Z",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(commit_req, timeout=5) as resp:
                self.assertTrue(json.loads(resp.read())["accepted"])

            def search(ts: str) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/biobank/search",
                    data=json.dumps({
                        "query_id": "Q-HTTP-MAINT", "required_zone": "LN2_VAPOR",
                        "required_bsl": 2, "tags": ["pbmc"], "top_k": 10,
                        "eval_timestamp_utc": ts,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read())

            inside = search(f"{DAY}T09:00:00Z")
            self.assertEqual(inside["status_code"], "OK")
            self.assertEqual([c["box_id"] for c in inside["candidates"]], ["BOX-HEALTHY-1"])
            self.assertTrue(inside["receipt"]["reconciled"])
            self.assertEqual(inside["receipt"]["isolated_box_count"], 2)

            overlap = search(f"{DAY}T11:00:00Z")
            self.assertEqual(
                {c["box_id"] for c in overlap["candidates"]},
                {"BOX-MAINT-A", "BOX-MAINT-B", "BOX-HEALTHY-1"},
            )
            self.assertEqual(overlap["receipt"]["effective_maintenance_records"][0]["window_id"],
                             "W-NEW-EXEMPT-V2")

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/v1/biobank/tombstones"
                f"?eval_timestamp_utc={DAY}T09%3A00%3A00Z",
                timeout=5,
            ) as resp:
                tombstones = json.loads(resp.read())
            self.assertEqual(tombstones["mask_source"], "QUERY_TIME_PROJECTION")
            self.assertIn("RACK-MAINT-01", tombstones["mask"]["masked_racks"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
