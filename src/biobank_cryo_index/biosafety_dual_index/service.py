"""Public facade service for biosafety-isolated dual inverted and numeric indexing."""

from __future__ import annotations

from typing import Iterable

from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState

from .contracts import DualQueryOutcome, DualQuerySpec, IndexCacheStats
from .dual_segment import GenerationBoundDualIndex, build_dual_segment


class BiosafetyDualIndexService:
    """Manages generation-bound dual index segments and BSL-isolated candidate queries."""

    def __init__(self, bm25_k1: float = 1.4, bm25_b: float = 0.72) -> None:
        self._bm25_k1 = bm25_k1
        self._bm25_b = bm25_b
        self._engine = GenerationBoundDualIndex()

    def on_generation_updated(
        self,
        generation_id: int,
        config_hash: str,
        states: Iterable[ArbitratedRackState],
        bm25_k1: float | None = None,
        bm25_b: float | None = None,
    ) -> int:
        k1 = self._bm25_k1 if bm25_k1 is None else bm25_k1
        b = self._bm25_b if bm25_b is None else bm25_b
        segment = build_dual_segment(
            states=states,
            generation_id=generation_id,
            config_hash=config_hash,
            bm25_k1=k1,
            bm25_b=b,
        )
        return self._engine.activate_segment(segment)

    def query_candidates(self, spec: DualQuerySpec) -> DualQueryOutcome:
        return self._engine.query(spec)

    def cache_stats(self) -> IndexCacheStats:
        return self._engine.stats()
