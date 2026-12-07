"""Unit tests for cryo_gen_committer: SQLite WAL optimistic lock and state propagation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from biobank_cryo_index.aliquot_slot_matcher import AliquotMatchQuery, AliquotSlotMatcherService
from biobank_cryo_index.biobank_index_ledger import BiobankIndexLedgerService
from biobank_cryo_index.biosafety_dual_index import BiosafetyDualIndexService
from biobank_cryo_index.cryo_gen_committer import CommitRequest, CryoGenCommitterService
from biobank_cryo_index.cryo_rack_ingest import ArbitratedRackState


def _rack_state(box_id: str, free_slots: int = 40) -> ArbitratedRackState:
    return ArbitratedRackState(
        box_id=box_id,
        dewar_id="DEWAR-LN2-01",
        rack_id="RACK-A1",
        zone="LN2_VAPOR",
        biosafety_level=2,
        box_format="9x9",
        capacity=81,
        free_slots=free_slots,
        occupied_slots=81 - free_slots,
        reserved_slots=0,
        quarantined_slots=0,
        temp_celsius=-190.2,
        is_quarantined=False,
        status_code="READY",
        specimen_tags=("pbmc", "oncology"),
        thermal_signature=(0.95, 0.08, 0.90, 0.92),
        winning_event_id=f"EV-{box_id}",
        winning_rule_id="R_SYNC",
        updated_at_utc="2026-12-05T10:00:00Z",
    )


class TestCryoGenCommitter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "cryo.sqlite3"
        self.snap_dir = Path(self.tmp.name) / "snapshots"
        from biobank_cryo_index.dewar_tombstone_map import DewarTombstoneService

        self.dual = BiosafetyDualIndexService()
        self.tomb = DewarTombstoneService()
        self.matcher = AliquotSlotMatcherService(self.dual, self.tomb)
        self.ledger = BiobankIndexLedgerService(self.db_path)
        self.committer = CryoGenCommitterService(
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            dual_index=self.dual,
            tombstones=self.tomb,
            matcher=self.matcher,
            ledger=self.ledger,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sequential_commit_persists_atomic_json_and_wal(self) -> None:
        res1 = self.committer.commit_generation(
            CommitRequest(
                expected_generation=0,
                rack_states=(_rack_state("BOX-1", 40),),
                config_params={"k": 1},
                commit_ts_utc="2026-12-05T10:00:00Z",
            )
        )
        self.assertTrue(res1.accepted)
        self.assertEqual(res1.active_generation_id, 1)
        self.assertTrue(Path(res1.snapshot.snapshot_path).is_file())

        res2 = self.committer.commit_generation(
            CommitRequest(
                expected_generation=1,
                rack_states=(_rack_state("BOX-1", 32),),
                config_params={"k": 1},
                commit_ts_utc="2026-12-05T10:15:00Z",
            )
        )
        self.assertTrue(res2.accepted)
        self.assertEqual(res2.active_generation_id, 2)
        self.assertEqual(self.committer.get_active_generation_id(), 2)

    def test_stale_generation_commit_is_rejected(self) -> None:
        """Concurrent/stale commit claiming expected_generation=0 after gen=1 fails cleanly."""
        self.committer.commit_generation(
            CommitRequest(expected_generation=0, rack_states=(_rack_state("BOX-1", 40),), config_params={"v": 1})
        )
        stale = self.committer.commit_generation(
            CommitRequest(expected_generation=0, rack_states=(_rack_state("BOX-1", 10),), config_params={"v": 1})
        )
        self.assertFalse(stale.accepted)
        self.assertEqual(stale.status_code, "STALE_GENERATION_CONFLICT")
        self.assertEqual(stale.active_generation_id, 1)
        loaded = self.committer.get_snapshot(1)
        self.assertEqual(loaded.rack_states[0].free_slots, 40)

    def test_commit_propagates_to_dual_tombstone_matcher_and_ledger(self) -> None:
        res = self.committer.commit_generation(
            CommitRequest(expected_generation=0, rack_states=(_rack_state("BOX-1", 45),), config_params={"v": 1})
        )
        self.assertIsNotNone(res.propagation)
        self.assertEqual(
            set(res.propagation.propagated_modules),
            {"dewar_tombstone_map", "biosafety_dual_index", "aliquot_slot_matcher", "biobank_index_ledger"},
        )
        self.assertEqual(self.dual.cache_stats().active_generation_id, 1)
        self.assertEqual(len(self.ledger.list_entries()), 1)

    def test_commit_invalidates_prior_matcher_cache(self) -> None:
        self.committer.commit_generation(
            CommitRequest(expected_generation=0, rack_states=(_rack_state("BOX-1", 45),), config_params={"v": 1})
        )
        q = AliquotMatchQuery("Q1", "LN2_VAPOR", 2, tags=("pbmc",))
        m1 = self.matcher.match_slots(q)
        m2 = self.matcher.match_slots(q)
        self.assertFalse(m1.cache_hit)
        self.assertTrue(m2.cache_hit)

        self.committer.commit_generation(
            CommitRequest(expected_generation=1, rack_states=(_rack_state("BOX-1", 25),), config_params={"v": 1})
        )
        m3 = self.matcher.match_slots(q)
        self.assertFalse(m3.cache_hit)
        self.assertEqual(m3.generation_id, 2)
        self.assertEqual(m3.candidates[0].free_slots, 25)

    def test_reload_snapshot_after_reopening_db(self) -> None:
        self.committer.commit_generation(
            CommitRequest(expected_generation=0, rack_states=(_rack_state("BOX-9", 55),), config_params={"v": 2})
        )
        fresh = CryoGenCommitterService(self.db_path, self.snap_dir)
        self.assertEqual(fresh.get_active_generation_id(), 1)
        snap = fresh.get_snapshot(1)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.rack_states[0].box_id, "BOX-9")

    def test_list_snapshots_tracks_superseded_status(self) -> None:
        self.committer.commit_generation(CommitRequest(0, (_rack_state("BOX-1"),), config_params={"v": 1}))
        self.committer.commit_generation(CommitRequest(1, (_rack_state("BOX-2"),), config_params={"v": 1}))
        snaps = self.committer.list_snapshots()
        self.assertEqual(len(snaps), 2)
        self.assertEqual(snaps[0]["status"], "SUPERSEDED")
        self.assertEqual(snaps[1]["status"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
