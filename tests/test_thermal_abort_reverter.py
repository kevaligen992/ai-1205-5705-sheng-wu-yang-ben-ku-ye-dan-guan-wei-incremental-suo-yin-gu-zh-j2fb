"""Unit tests for thermal_abort_reverter: breach assessment, optimistic rollback, and cache reset."""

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
from biobank_cryo_index.dewar_tombstone_map import (
    DewarTombstoneService,
    ThermalExcursionEvent,
)
from biobank_cryo_index.thermal_abort_reverter import (
    RollbackRequest,
    ThermalAbortReverterService,
)


def _make_state(box_id: str, dewar_id: str, free_slots: int, bsl: int = 2) -> ArbitratedRackState:
    return ArbitratedRackState(
        box_id=box_id,
        dewar_id=dewar_id,
        rack_id=f"RACK-{box_id}",
        zone="LN2_VAPOR",
        biosafety_level=bsl,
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
        thermal_signature=(0.95, 0.08, 0.91, 0.94),
        winning_event_id=f"EV-{box_id}",
        winning_rule_id="R_SYNC",
        updated_at_utc="2026-12-05T10:00:00Z",
    )


class TestThermalAbortReverter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "cryo.sqlite3"
        self.snap_dir = Path(self.tmp.name) / "snapshots"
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
        self.reverter = ThermalAbortReverterService(self.committer)

        self.gen1_states = (
            _make_state("BOX-1", "DEWAR-LN2-01", 40, bsl=2),
            _make_state("BOX-2", "DEWAR-LN2-02", 50, bsl=3),
        )
        self.gen2_states = (
            _make_state("BOX-1", "DEWAR-LN2-01", 20, bsl=2),
            _make_state("BOX-2", "DEWAR-LN2-02", 48, bsl=3),
        )
        self.committer.commit_generation(CommitRequest(0, self.gen1_states, config_params={"v": 1}))
        self.committer.commit_generation(CommitRequest(1, self.gen2_states, config_params={"v": 1}))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_assess_excursions_identifies_breaching_dewars_and_boxes(self) -> None:
        exc_breach = ThermalExcursionEvent("EXC-1", "DEWAR-LN2-02", None, "LN2_VAPOR", -147.0, -150.0, "2026-12-05T12:00:00Z")
        exc_ok = ThermalExcursionEvent("EXC-2", "DEWAR-LN2-01", None, "LN2_VAPOR", -185.0, -150.0, "2026-12-05T12:00:00Z")
        assessment = self.reverter.assess_excursions([exc_breach, exc_ok], self.gen2_states)
        self.assertTrue(assessment.breach_detected)
        self.assertEqual(assessment.compromised_dewars, ("DEWAR-LN2-02",))
        self.assertEqual(assessment.affected_box_ids, ("BOX-2",))

    def test_rollback_restores_parent_generation_and_preserves_excursion_mask(self) -> None:
        """Rollback reverts active gen 2 -> 1, invalidates caches, and keeps compromised dewar masked."""
        q = AliquotMatchQuery("Q-PRE", "LN2_VAPOR", 2, tags=("pbmc",))
        pre_match = self.matcher.match_slots(q)
        self.assertEqual(pre_match.generation_id, 2)
        self.assertEqual(pre_match.candidates[0].free_slots, 20)

        exc = ThermalExcursionEvent("EXC-1", "DEWAR-LN2-02", None, "LN2_VAPOR", -146.0, -150.0, "2026-12-05T12:02:00Z")
        order = self.reverter.revert_on_abort(
            RollbackRequest(
                expected_active_generation=2,
                target_generation_id=None,
                trigger_excursions=(exc,),
            )
        )
        self.assertTrue(order.accepted)
        self.assertEqual(order.from_generation_id, 2)
        self.assertEqual(order.to_generation_id, 1)
        self.assertEqual(order.evacuated_box_ids, ("BOX-2",))
        self.assertEqual(self.committer.get_active_generation_id(), 1)
        self.assertTrue(self.tomb.is_masked("BOX-2", "DEWAR-LN2-02", "RACK-BOX-2"))

        post_match = self.matcher.match_slots(q)
        self.assertFalse(post_match.cache_hit)
        self.assertEqual(post_match.generation_id, 1)
        self.assertEqual(post_match.candidates[0].free_slots, 40)

    def test_stale_rollback_rejected_on_generation_mismatch(self) -> None:
        """Rollback with wrong expected_active_generation fails with STALE_ROLLBACK_REJECTED."""
        order = self.reverter.revert_on_abort(
            RollbackRequest(expected_active_generation=1, target_generation_id=1)
        )
        self.assertFalse(order.accepted)
        self.assertEqual(order.status_code, "STALE_ROLLBACK_REJECTED")
        self.assertEqual(self.committer.get_active_generation_id(), 2)

    def test_rollback_without_clean_ancestor_is_rejected(self) -> None:
        self.reverter.revert_on_abort(RollbackRequest(expected_active_generation=2, target_generation_id=1))
        order = self.reverter.revert_on_abort(RollbackRequest(expected_active_generation=1, target_generation_id=None))
        self.assertFalse(order.accepted)
        self.assertEqual(order.status_code, "NO_CLEAN_ANCESTOR_GENERATION")

    def test_rollback_records_ledger_receipt(self) -> None:
        order = self.reverter.revert_on_abort(
            RollbackRequest(expected_active_generation=2, target_generation_id=1)
        )
        self.assertTrue(order.ledger_entry_id)
        entries = self.ledger.list_entries()
        self.assertEqual(entries[-1].event_type, "ROLLBACK")
        self.assertEqual(entries[-1].from_generation_id, 2)
        self.assertEqual(entries[-1].to_generation_id, 1)

    def test_rollback_order_to_dict_serializable(self) -> None:
        order = self.reverter.revert_on_abort(
            RollbackRequest(expected_active_generation=2, target_generation_id=1)
        )
        payload = order.to_dict()
        self.assertEqual(payload["status_code"], "ROLLBACK_COMPLETED")
        self.assertEqual(payload["to_generation_id"], 1)


if __name__ == "__main__":
    unittest.main()
