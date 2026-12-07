"""Hash-chained SQLite WAL ledger, idempotent append, and slot-conservation auditing."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from biobank_cryo_index.core.cryo_sqlite import compute_payload_hash, open_wal_db, write_json_atomic

from .contracts import LedgerAppendRequest, LedgerAuditReport, LedgerEntry

GENESIS_HASH = "0" * 64
VALID_EVENT_TYPES = {"COMMIT", "ROLLBACK", "EXCURSION_ALERT", "RECONCILE"}


def _compute_entry_hash(prev_hash: str, req: LedgerAppendRequest) -> str:
    body = {
        "prev_entry_hash": prev_hash,
        "idempotency_key": req.idempotency_key,
        "event_type": req.event_type,
        "from_generation_id": req.from_generation_id,
        "to_generation_id": req.to_generation_id,
        "config_hash": req.config_hash,
        "state_hash": req.state_hash,
        "total_capacity": req.total_capacity,
        "free_slots": req.free_slots,
        "occupied_slots": req.occupied_slots,
        "reserved_slots": req.reserved_slots,
        "quarantined_slots": req.quarantined_slots,
        "masked_boxes": req.masked_boxes,
        "recorded_at_utc": req.recorded_at_utc,
        "details": req.details,
    }
    return compute_payload_hash(body)


def _row_to_entry(row: sqlite3.Row, replay: bool = False) -> LedgerEntry:
    return LedgerEntry(
        seq_no=int(row["seq_no"]),
        entry_id=str(row["entry_id"]),
        idempotency_key=str(row["idempotency_key"]),
        event_type=str(row["event_type"]),
        from_generation_id=int(row["from_generation_id"]),
        to_generation_id=int(row["to_generation_id"]),
        config_hash=str(row["config_hash"]),
        state_hash=str(row["state_hash"]),
        total_capacity=int(row["total_capacity"]),
        free_slots=int(row["free_slots"]),
        occupied_slots=int(row["occupied_slots"]),
        reserved_slots=int(row["reserved_slots"]),
        quarantined_slots=int(row["quarantined_slots"]),
        masked_boxes=int(row["masked_boxes"]),
        prev_entry_hash=str(row["prev_entry_hash"]),
        entry_hash=str(row["entry_hash"]),
        recorded_at_utc=str(row["recorded_at_utc"]),
        details=json.loads(str(row["details_json"])),
        was_idempotent_replay=replay,
    )


class CryoLedgerStore:
    """Append-only cryptographic ledger backed by SQLite WAL."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        conn = open_wal_db(self.db_path)
        conn.close()

    def append(self, req: LedgerAppendRequest) -> LedgerEntry:
        if req.event_type not in VALID_EVENT_TYPES:
            raise ValueError(f"Unsupported ledger event_type: {req.event_type}")
        slot_sum = req.free_slots + req.occupied_slots + req.reserved_slots + req.quarantined_slots
        if slot_sum != req.total_capacity:
            raise ValueError(
                f"Slot conservation violation on append: {slot_sum} != {req.total_capacity}"
            )

        conn = open_wal_db(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT * FROM cryo_ledger_entries WHERE idempotency_key = ?",
                (req.idempotency_key,),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT;")
                return _row_to_entry(existing, replay=True)

            last_row = conn.execute(
                "SELECT entry_hash FROM cryo_ledger_entries ORDER BY seq_no DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last_row["entry_hash"]) if last_row is not None else GENESIS_HASH
            entry_hash = _compute_entry_hash(prev_hash, req)
            entry_id = f"led-{uuid.uuid5(uuid.NAMESPACE_URL, req.idempotency_key).hex[:12]}"
            details_json = json.dumps(req.details, sort_keys=True, ensure_ascii=False)

            conn.execute(
                """
                INSERT INTO cryo_ledger_entries (
                    entry_id, idempotency_key, event_type,
                    from_generation_id, to_generation_id, config_hash, state_hash,
                    total_capacity, free_slots, occupied_slots, reserved_slots, quarantined_slots,
                    masked_boxes, prev_entry_hash, entry_hash, recorded_at_utc, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    req.idempotency_key,
                    req.event_type,
                    req.from_generation_id,
                    req.to_generation_id,
                    req.config_hash,
                    req.state_hash,
                    req.total_capacity,
                    req.free_slots,
                    req.occupied_slots,
                    req.reserved_slots,
                    req.quarantined_slots,
                    req.masked_boxes,
                    prev_hash,
                    entry_hash,
                    req.recorded_at_utc,
                    details_json,
                ),
            )
            inserted = conn.execute(
                "SELECT * FROM cryo_ledger_entries WHERE entry_id = ?",
                (entry_id,),
            ).fetchone()
            conn.execute("COMMIT;")
            return _row_to_entry(inserted, replay=False)
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def list_entries(self) -> list[LedgerEntry]:
        conn = open_wal_db(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM cryo_ledger_entries ORDER BY seq_no ASC").fetchall()
            return [_row_to_entry(r) for r in rows]
        finally:
            conn.close()

    def verify_chain(self) -> LedgerAuditReport:
        entries = self.list_entries()
        broken: list[str] = []
        conservation_errors: list[str] = []
        expected_prev = GENESIS_HASH

        for entry in entries:
            if entry.prev_entry_hash != expected_prev:
                broken.append(
                    f"seq={entry.seq_no} ({entry.entry_id}): expected prev {expected_prev[:12]}, got {entry.prev_entry_hash[:12]}"
                )
            reconstructed = _compute_entry_hash(
                entry.prev_entry_hash,
                LedgerAppendRequest(
                    idempotency_key=entry.idempotency_key,
                    event_type=entry.event_type,
                    from_generation_id=entry.from_generation_id,
                    to_generation_id=entry.to_generation_id,
                    config_hash=entry.config_hash,
                    state_hash=entry.state_hash,
                    total_capacity=entry.total_capacity,
                    free_slots=entry.free_slots,
                    occupied_slots=entry.occupied_slots,
                    reserved_slots=entry.reserved_slots,
                    quarantined_slots=entry.quarantined_slots,
                    masked_boxes=entry.masked_boxes,
                    recorded_at_utc=entry.recorded_at_utc,
                    details=entry.details,
                ),
            )
            if reconstructed != entry.entry_hash:
                broken.append(
                    f"seq={entry.seq_no} ({entry.entry_id}): payload hash mismatch"
                )
            slot_sum = entry.free_slots + entry.occupied_slots + entry.reserved_slots + entry.quarantined_slots
            if slot_sum != entry.total_capacity:
                conservation_errors.append(
                    f"seq={entry.seq_no} ({entry.entry_id}): sum={slot_sum} != capacity={entry.total_capacity}"
                )
            expected_prev = entry.entry_hash

        latest_gen = entries[-1].to_generation_id if entries else None
        latest_hash = entries[-1].entry_hash if entries else GENESIS_HASH
        return LedgerAuditReport(
            total_entries=len(entries),
            chain_valid=not broken,
            conservation_valid=not conservation_errors,
            broken_links=tuple(broken),
            conservation_errors=tuple(conservation_errors),
            latest_generation_id=latest_gen,
            latest_entry_hash=latest_hash,
        )

    def export_receipt(self, output_path: str | Path, extra_summary: dict[str, Any] | None = None) -> Path:
        report = self.verify_chain()
        entries = [entry.to_dict() for entry in self.list_entries()]
        payload = {
            "audit": report.to_dict(),
            "entries": entries,
            "summary": extra_summary or {},
        }
        return write_json_atomic(output_path, payload)
