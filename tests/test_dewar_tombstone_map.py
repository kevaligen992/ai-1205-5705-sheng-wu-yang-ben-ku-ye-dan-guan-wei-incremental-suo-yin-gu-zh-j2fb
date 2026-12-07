"""Unit tests for dewar_tombstone_map: thermal cascading and half-open maintenance windows."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from biobank_cryo_index.cryo_rack_ingest import ArbitratedRackState
from biobank_cryo_index.dewar_tombstone_map import (
    DewarMaintenanceWindow,
    DewarTombstoneService,
    ThermalExcursionEvent,
)


def _state(box_id: str, dewar_id: str, rack_id: str) -> ArbitratedRackState:
    return ArbitratedRackState(
        box_id=box_id,
        dewar_id=dewar_id,
        rack_id=rack_id,
        zone="LN2_VAPOR",
        biosafety_level=2,
        box_format="9x9",
        capacity=81,
        free_slots=40,
        occupied_slots=41,
        reserved_slots=0,
        quarantined_slots=0,
        temp_celsius=-190.5,
        is_quarantined=False,
        status_code="READY",
        specimen_tags=("pbmc",),
        thermal_signature=(0.9, 0.1, 0.9, 0.9),
        winning_event_id=f"EV-{box_id}",
        winning_rule_id="R_SYNC",
        updated_at_utc="2026-12-05T10:00:00Z",
    )


class TestDewarTombstoneMap(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = DewarTombstoneService()
        self.states = [
            _state("BOX-1", "DEWAR-LN2-01", "RACK-A1"),
            _state("BOX-2", "DEWAR-LN2-02", "RACK-B1"),
            _state("BOX-3", "DEWAR-LN2-02", "RACK-B2"),
        ]

    def test_excursion_breach_cascades_dewar_to_boxes(self) -> None:
        exc = ThermalExcursionEvent(
            excursion_id="EXC-1",
            dewar_id="DEWAR-LN2-02",
            rack_id=None,
            zone="LN2_VAPOR",
            measured_temp_c=-148.5,
            breach_threshold_c=-150.0,
            detected_at_utc="2026-12-05T11:50:00Z",
        )
        mask = self.svc.on_generation_updated(1, "cfg1", self.states, excursions=[exc])
        self.assertIn("DEWAR-LN2-02", mask.masked_dewars)
        self.assertTrue(self.svc.is_masked("BOX-2", "DEWAR-LN2-02", "RACK-B1"))
        self.assertTrue(self.svc.is_masked("BOX-3", "DEWAR-LN2-02", "RACK-B2"))
        self.assertFalse(self.svc.is_masked("BOX-1", "DEWAR-LN2-01", "RACK-A1"))

    def test_nominal_temp_below_breach_does_not_tombstone(self) -> None:
        exc = ThermalExcursionEvent(
            excursion_id="EXC-OK",
            dewar_id="DEWAR-LN2-02",
            rack_id=None,
            zone="LN2_VAPOR",
            measured_temp_c=-182.0,
            breach_threshold_c=-150.0,
            detected_at_utc="2026-12-05T11:50:00Z",
        )
        mask = self.svc.on_generation_updated(1, "cfg1", self.states, excursions=[exc])
        self.assertEqual(len(mask.masked_dewars), 0)
        self.assertFalse(self.svc.is_masked("BOX-2", "DEWAR-LN2-02", "RACK-B1"))

    def test_adjacent_half_open_windows_no_overlap_at_boundary(self) -> None:
        """Adjacent [08:00, 10:00) and [10:00, 12:00) have zero overlap and partition 10:00."""
        w1 = DewarMaintenanceWindow("W1", "RACK-A1", "2026-12-05T08:00:00Z", "2026-12-05T10:00:00Z", version_id=1, policy_mode="MASK_ALL")
        w2 = DewarMaintenanceWindow("W2", "RACK-A1", "2026-12-05T10:00:00Z", "2026-12-05T12:00:00Z", version_id=1, policy_mode="ALLOW_ONLY")

        mask_at_10 = self.svc.on_generation_updated(
            1, "cfg1", self.states, windows=[w1, w2], eval_timestamp_utc="2026-12-05T10:00:00Z"
        )
        self.assertEqual(mask_at_10.overlap_conflicts, ())
        self.assertEqual(mask_at_10.active_window_ids, ("W2",))
        self.assertFalse(self.svc.is_masked("BOX-1", "DEWAR-LN2-01", "RACK-A1"))

    def test_overlapping_windows_detected_and_resolved_by_version(self) -> None:
        """Overlapping windows on same target report conflict and pick highest version_id."""
        w_v1 = DewarMaintenanceWindow("WIN-V1", "RACK-B1", "2026-12-05T11:00:00Z", "2026-12-05T13:00:00Z", version_id=1, policy_mode="ALLOW_ONLY")
        w_v2 = DewarMaintenanceWindow("WIN-V2", "RACK-B1", "2026-12-05T11:30:00Z", "2026-12-05T14:00:00Z", version_id=2, policy_mode="MASK_ALL")

        mask = self.svc.on_generation_updated(
            2, "cfg1", self.states, windows=[w_v1, w_v2], eval_timestamp_utc="2026-12-05T12:00:00Z"
        )
        self.assertEqual(len(mask.overlap_conflicts), 1)
        conflict = mask.overlap_conflicts[0]
        self.assertEqual(conflict.status_code, "WINDOW_OVERLAP_CONFLICT")
        self.assertEqual(conflict.winning_window_id, "WIN-V2")
        self.assertEqual(conflict.overridden_window_id, "WIN-V1")
        self.assertTrue(self.svc.is_masked("BOX-2", "DEWAR-LN2-02", "RACK-B1"))

    def test_rack_level_excursion_does_not_mask_sibling_rack(self) -> None:
        exc = ThermalExcursionEvent("EXC-R", "DEWAR-LN2-02", "RACK-B1", "LN2_VAPOR", -149.0, -150.0, "2026-12-05T11:50:00Z")
        self.svc.on_generation_updated(1, "cfg1", self.states, excursions=[exc])
        self.assertTrue(self.svc.is_masked("BOX-2", "DEWAR-LN2-02", "RACK-B1"))
        self.assertFalse(self.svc.is_masked("BOX-3", "DEWAR-LN2-02", "RACK-B2"))

    def test_generation_refresh_increments_invalidation_counter(self) -> None:
        self.svc.on_generation_updated(1, "cfg1", self.states)
        c1 = self.svc.invalidation_count()
        self.svc.on_generation_updated(2, "cfg2", self.states)
        self.assertEqual(self.svc.invalidation_count(), c1 + 1)


if __name__ == "__main__":
    unittest.main()
