"""SQLite WAL connection, atomic JSON I/O, config hashing, and read-only path fallback."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cryo_generations (
    generation_id INTEGER PRIMARY KEY,
    parent_generation_id INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    box_count INTEGER NOT NULL,
    masked_count INTEGER NOT NULL,
    committed_at_utc TEXT NOT NULL,
    operator_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    snapshot_path TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cryo_active_pointer (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    active_generation_id INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cryo_ledger_entries (
    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT UNIQUE NOT NULL,
    idempotency_key TEXT UNIQUE NOT NULL,
    event_type TEXT NOT NULL,
    from_generation_id INTEGER NOT NULL,
    to_generation_id INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    total_capacity INTEGER NOT NULL,
    free_slots INTEGER NOT NULL,
    occupied_slots INTEGER NOT NULL,
    reserved_slots INTEGER NOT NULL,
    quarantined_slots INTEGER NOT NULL,
    masked_boxes INTEGER NOT NULL,
    prev_entry_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    recorded_at_utc TEXT NOT NULL,
    details_json TEXT NOT NULL
);
"""


def project_root() -> Path:
    """Return repository root inferred from src/biobank_cryo_index/core/cryo_sqlite.py."""
    return Path(__file__).resolve().parents[3]


def resolve_project_path(rel_or_env: str, env_var: str | None = None) -> Path:
    """Resolve config or sample path safely inside repo or container."""
    if env_var:
        env_val = os.environ.get(env_var)
        if env_val:
            return Path(env_val)
    candidate = Path(rel_or_env)
    if candidate.is_absolute():
        return candidate
    return project_root() / candidate


def resolve_writable_state_dir(preferred: str | Path | None = None) -> Path:
    """Resolve a writable state directory, falling back to temp dir when /work is read-only."""
    candidates: list[Path] = []
    if preferred is not None:
        candidates.append(Path(preferred))
    env_dir = os.environ.get("BIOBANK_STATE_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(project_root() / ".state")
    candidates.append(Path(tempfile.gettempdir()) / "biobank_cryo_index_state")

    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return candidate
        except OSError:
            continue
    fallback = Path(tempfile.mkdtemp(prefix="biobank_cryo_"))
    return fallback


def open_wal_db(db_path: str | Path) -> sqlite3.Connection:
    """Open SQLite connection with WAL journaling and strict schema initialization."""
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(SCHEMA_SQL)
    return conn


def compute_payload_hash(payload: Any) -> str:
    """Compute canonical SHA-256 digest over JSON-serializable object."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_config_hash(config: dict[str, Any]) -> str:
    """Compute deterministic short hash for indexing/biosafety configuration."""
    return compute_payload_hash(config)[:16]


def load_json(path: str | Path) -> Any:
    """Load JSON file with UTF-8 encoding."""
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json_atomic(path: str | Path, payload: Any) -> Path:
    """Write JSON atomically via same-directory temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target
