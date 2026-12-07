"""Data contracts for biosafety-isolated inverted and numeric range dual index."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState


@dataclass(frozen=True)
class DualQuerySpec:
    """Query constraints across cryo zone, biosafety level, temp interval, and specimen tags."""

    query_id: str
    required_zone: str
    required_bsl: int
    min_free_slots: int = 1
    temp_low_c: float | None = None
    temp_high_c: float | None = None
    tags: tuple[str, ...] = ()
    strict_bsl_isolation: bool = True
    generation_id: int | None = None
    config_hash: str | None = None

    def signature(self) -> str:
        tags_str = ",".join(sorted(t.lower().strip() for t in self.tags))
        return (
            f"{self.required_zone}|{self.required_bsl}|{self.min_free_slots}|"
            f"{self.temp_low_c}|{self.temp_high_c}|{tags_str}|{int(self.strict_bsl_isolation)}"
        )


@dataclass(frozen=True)
class DualCandidateHit:
    """Candidate cryobox retrieved by dual inverted + numeric range index."""

    state: ArbitratedRackState
    bm25_score: float
    matched_tags: tuple[str, ...]
    doc_len: int


@dataclass
class DualIndexSegment:
    """Immutable generation-bound inverted + sorted numeric segment."""

    generation_id: int
    config_hash: str
    upstream_digest: str
    bm25_k1: float
    bm25_b: float
    states_by_box: dict[str, ArbitratedRackState]
    zone_postings: dict[str, set[str]]
    bsl_postings: dict[int, set[str]]
    tag_postings: dict[str, set[str]]
    dewar_postings: dict[str, set[str]]
    sorted_temps: list[tuple[float, str]]
    sorted_free: list[tuple[int, str]]
    doc_tokens: dict[str, tuple[str, ...]]
    doc_freq: dict[str, int]
    avg_doc_len: float


@dataclass(frozen=True)
class DualQueryOutcome:
    """Result returned by dual index query including cache diagnostic metadata."""

    generation_id: int
    config_hash: str
    cache_hit: bool
    status_code: str
    hits: tuple[DualCandidateHit, ...]
    rejected_reason: str = ""


@dataclass(frozen=True)
class IndexCacheStats:
    """Observability snapshot of segment generation binding and cache invalidations."""

    active_generation_id: int
    active_config_hash: str
    cached_queries: int
    cache_hits: int
    cache_misses: int
    invalidations: int
    stale_rejects: int
    segment_box_count: int = 0
    extra: dict[str, Any] = field(default_factory=dict)
