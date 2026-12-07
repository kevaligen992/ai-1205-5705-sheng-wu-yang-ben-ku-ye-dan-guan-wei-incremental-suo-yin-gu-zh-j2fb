"""Unit tests for biobank_index_ledger: hash chain integrity, idempotency, and conservation."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from biobank_cryo_index.biobank_index_ledger import (
    BiobankIndexLedgerService,
    LedgerAppendRequest,
)


def _req(idem: str, from_g: int = 0, to_g: int = 1, free: int = 40, occ: int = 41) -> LedgerAppendRequest:
    return LedgerAppendRequest(
        idempotency_key=idem,
        event_type="COMMIT",
        from_generation_id=from_g,
        to_generation_id=to_g,
        config_hash="cfg_abc",
        state_hash="state_xyz",
        total_capacity=81,
        free_slots=free,
        occupied_slots=occ,
        reserved_slots=0,
        quarantined_slots=0,
        masked_boxes=0,
        recorded_at_utc="2026-12-05T10:30:00Z",
        details={"note": "test"},
    )


class TestBiobankIndexLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "ledger.sqlite3"
        self.ledger = BiobankIndexLedgerService(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hash_chain_links_sequential_entries(self) -> None:
        e1 = self.ledger.append_entry(_req("k1", 0, 1))
        e2 = self.ledger.append_entry(_req("k2", 1, 2, free=35, occ=46))
        self.assertEqual(e2.prev_entry_hash, e1.entry_hash)
        audit = self.ledger.verify_audit_chain()
        self.assertTrue(audit.chain_valid)
        self.assertTrue(audit.conservation_valid)
        self.assertEqual(audit.total_entries, 2)

    def test_idempotent_append_returns_existing_without_duplicate(self) -> None:
        first = self.ledger.append_entry(_req("same-key", 0, 1))
        second = self.ledger.append_entry(_req("same-key", 0, 1))
        self.assertFalse(first.was_idempotent_replay)
        self.assertTrue(second.was_idempotent_replay)
        self.assertEqual(first.entry_hash, second.entry_hash)
        self.assertEqual(len(self.ledger.list_entries()), 1)

    def test_slot_conservation_violation_raises_value_error(self) -> None:
        bad = LedgerAppendRequest(
            idempotency_key="bad-sum",
            event_type="COMMIT",
            from_generation_id=0,
            to_generation_id=1,
            config_hash="cfg",
            state_hash="st",
            total_capacity=81,
            free_slots=50,
            occupied_slots=50,
            reserved_slots=0,
            quarantined_slots=0,
            masked_boxes=0,
            recorded_at_utc="2026-12-05T10:30:00Z",
        )
        with self.assertRaises(ValueError):
            self.ledger.append_entry(bad)

    def test_tampered_row_detected_by_verify_audit_chain(self) -> None:
        self.ledger.append_entry(_req("k1", 0, 1))
        self.ledger.append_entry(_req("k2", 1, 2))
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE cryo_ledger_entries SET free_slots = 999 WHERE seq_no = 1")
        conn.commit()
        conn.close()

        audit = self.ledger.verify_audit_chain()
        self.assertFalse(audit.chain_valid)
        self.assertFalse(audit.conservation_valid)
        self.assertGreaterEqual(len(audit.broken_links), 1)
        self.assertGreaterEqual(len(audit.conservation_errors), 1)

    def test_export_audit_bundle_writes_valid_json(self) -> None:
        self.ledger.append_entry(_req("k1", 0, 1))
        out_path = Path(self.tmp.name) / "audit_export.json"
        self.ledger.export_audit_bundle(out_path, extra_summary={"facility": "Shanghai-Cryo-1"})
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(data["audit"]["chain_valid"])
        self.assertEqual(len(data["entries"]), 1)
        self.assertEqual(data["summary"]["facility"], "Shanghai-Cryo-1")

    def test_unsupported_event_type_rejected(self) -> None:
        bad_type = LedgerAppendRequest(
            idempotency_key="bad-ev",
            event_type="DROP_TABLE",
            from_generation_id=0,
            to_generation_id=1,
            config_hash="c",
            state_hash="s",
            total_capacity=81,
            free_slots=81,
            occupied_slots=0,
            reserved_slots=0,
            quarantined_slots=0,
            masked_boxes=0,
            recorded_at_utc="2026-12-05T10:30:00Z",
        )
        with self.assertRaises(ValueError):
            self.ledger.append_entry(bad_type)


if __name__ == "__main__":
    unittest.main()
