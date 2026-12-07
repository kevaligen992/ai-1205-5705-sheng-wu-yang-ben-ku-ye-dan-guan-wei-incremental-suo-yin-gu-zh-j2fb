"""Public facade service for biobank generation ledger recording and auditing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .contracts import LedgerAppendRequest, LedgerAuditReport, LedgerEntry
from .cryo_ledger import CryoLedgerStore


class BiobankIndexLedgerService:
    """Records immutable commit/rollback receipts and verifies slot conservation."""

    def __init__(self, db_path: str | Path) -> None:
        self._store = CryoLedgerStore(db_path)

    def append_entry(self, request: LedgerAppendRequest) -> LedgerEntry:
        return self._store.append(request)

    def list_entries(self) -> list[LedgerEntry]:
        return self._store.list_entries()

    def verify_audit_chain(self) -> LedgerAuditReport:
        return self._store.verify_chain()

    def export_audit_bundle(
        self,
        output_path: str | Path,
        extra_summary: dict[str, Any] | None = None,
    ) -> Path:
        return self._store.export_receipt(output_path, extra_summary=extra_summary)
