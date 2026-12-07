"""Unit tests for cryo_rack_ingest: rule arbitration, slot conservation, and half-open windows."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from biobank_cryo_index.cryo_rack_ingest import (
    CryoRackIngestService,
    MaintenanceInterval,
    RackDeltaEvent,
)


def _make_event(**overrides) -> dict:
    base = {
        "event_id": "EV-1",
        "seq_no": 1,
        "timestamp_utc": "2026-12-05T10:30:00Z",
        "dewar_id": "DEWAR-LN2-01",
        "rack_id": "RACK-LN2-A1",
        "box_id": "BOX-LN2-101",
        "zone": "LN2_VAPOR",
        "biosafety_level": 2,
        "box_format": "9x9",
        "free_slots": 40,
        "occupied_slots": 36,
        "reserved_slots": 5,
        "quarantined_slots": 0,
        "temp_celsius": -191.0,
        "rule_id": "R_SYNC",
        "rule_priority": 20,
        "op_type": "UPSERT",
        "specimen_tags": ["pbmc", "oncology"],
        "thermal_signature": [0.95, 0.08, 0.92, 0.94],
    }
    base.update(overrides)
    return base


class TestCryoRackIngest(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CryoRackIngestService()

    def test_rule_conflict_order_invariance(self) -> None:
        """Permuting conflicting rule events must produce identical winning state."""
        ev_low = _make_event(event_id="EV-LOW", seq_no=5, rule_id="R_LOW", rule_priority=20, free_slots=50, occupied_slots=31, reserved_slots=0)
        ev_high = _make_event(event_id="EV-HIGH", seq_no=2, rule_id="R_HIGH", rule_priority=85, op_type="RESERVE", free_slots=30, occupied_slots=31, reserved_slots=20)

        rep_forward = self.svc.ingest_deltas([ev_low, ev_high])
        rep_reverse = self.svc.ingest_deltas([ev_high, ev_low])

        self.assertEqual(len(rep_forward.accepted_states), 1)
        self.assertEqual(rep_forward.accepted_states[0], rep_reverse.accepted_states[0])
        self.assertEqual(rep_forward.accepted_states[0].winning_event_id, "EV-HIGH")
        self.assertEqual(rep_forward.accepted_states[0].free_slots, 30)
        self.assertEqual(len(rep_forward.conflicts), 1)
        self.assertEqual(rep_forward.conflicts[0].overridden_event_id, "EV-LOW")

    def test_half_open_zone_temp_boundary(self) -> None:
        """LN2_VAPOR is half-open [-196.0, -150.0); -150.0 breaches while -196.0 passes."""
        self.assertTrue(self.svc.check_zone_temperature("LN2_VAPOR", -196.0))
        self.assertTrue(self.svc.check_zone_temperature("LN2_VAPOR", -150.01))
        self.assertFalse(self.svc.check_zone_temperature("LN2_VAPOR", -150.0))

        ev_edge = _make_event(event_id="EV-EDGE", temp_celsius=-150.0)
        rep = self.svc.ingest_deltas([ev_edge])
        self.assertEqual(len(rep.accepted_states), 0)
        self.assertEqual(len(rep.quarantined_states), 1)
        self.assertEqual(rep.quarantined_states[0].status_code, "THERMAL_EXCURSION_BREACH")
        self.assertEqual(rep.quarantined_states[0].free_slots, 0)
        self.assertEqual(rep.quarantined_states[0].quarantined_slots, 40)

    def test_half_open_maintenance_window_boundary(self) -> None:
        """Timestamp equal to window end_utc must NOT fall inside [start, end)."""
        win = MaintenanceInterval(
            window_id="WIN-1",
            target_id="RACK-LN2-A1",
            start_utc="2026-12-05T10:00:00Z",
            end_utc="2026-12-05T12:00:00Z",
        )
        ev_inside = _make_event(event_id="EV-IN", box_id="BOX-IN", timestamp_utc="2026-12-05T10:00:00Z")
        ev_end = _make_event(event_id="EV-END", box_id="BOX-END", timestamp_utc="2026-12-05T12:00:00Z")

        rep = self.svc.ingest_deltas([ev_inside, ev_end], maintenance_windows=[win])
        self.assertEqual([s.box_id for s in rep.quarantined_states], ["BOX-IN"])
        self.assertEqual([s.box_id for s in rep.accepted_states], ["BOX-END"])

    def test_box_capacity_conservation_9x9_and_10x10(self) -> None:
        """9x9 requires 81 total slots and 10x10 requires 100 total slots."""
        ev_9x9_bad = _make_event(event_id="EV-BAD-81", box_format="9x9", free_slots=50, occupied_slots=40, reserved_slots=5)
        ev_10x10_ok = _make_event(event_id="EV-OK-100", box_id="BOX-100", box_format="10x10", free_slots=60, occupied_slots=30, reserved_slots=10)
        rep = self.svc.ingest_deltas([ev_9x9_bad, ev_10x10_ok])
        self.assertEqual(len(rep.rejected), 1)
        self.assertEqual(rep.rejected[0].reason_code, "SLOT_CONSERVATION_MISMATCH")
        self.assertEqual(len(rep.accepted_states), 1)
        self.assertEqual(rep.accepted_states[0].capacity, 100)

    def test_negative_slots_and_invalid_zone_rejected(self) -> None:
        ev_neg = _make_event(event_id="EV-NEG", free_slots=-1, occupied_slots=82, reserved_slots=0)
        ev_zone = _make_event(event_id="EV-ZONE", zone="LN2_LIQUID_INVALID")
        rep = self.svc.ingest_deltas([ev_neg, ev_zone])
        codes = {r.event_id: r.reason_code for r in rep.rejected}
        self.assertEqual(codes["EV-NEG"], "NEGATIVE_SLOT_COUNT")
        self.assertEqual(codes["EV-ZONE"], "UNKNOWN_CRYO_ZONE")

    def test_explicit_quarantine_op_precedes_upsert(self) -> None:
        """Equal priority QUARANTINE overrides UPSERT deterministically via op precedence."""
        ev_up = RackDeltaEvent.from_dict(_make_event(event_id="EV-UP", seq_no=10, rule_priority=50, op_type="UPSERT"))
        ev_q = RackDeltaEvent.from_dict(_make_event(event_id="EV-Q", seq_no=1, rule_priority=50, op_type="QUARANTINE"))
        rep = self.svc.ingest_deltas([ev_up, ev_q])
        self.assertEqual(len(rep.accepted_states), 0)
        self.assertEqual(len(rep.quarantined_states), 1)
        self.assertEqual(rep.quarantined_states[0].status_code, "EXPLICIT_QUARANTINE")


if __name__ == "__main__":
    unittest.main()
