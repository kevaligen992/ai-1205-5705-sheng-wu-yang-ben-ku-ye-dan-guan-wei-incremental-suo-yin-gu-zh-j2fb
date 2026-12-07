"""Aliquot slot matching, RRF/IPS score fusion, and stabilized LogSumExp calibration subpackage."""

from .contracts import (
    AliquotMatchQuery,
    MatcherCandidate,
    MatchOutcome,
    RetrievalEvalMetrics,
    SelectionReceipt,
)
from .service import AliquotSlotMatcherService

__all__ = [
    "AliquotMatchQuery",
    "AliquotSlotMatcherService",
    "MatchOutcome",
    "MatcherCandidate",
    "RetrievalEvalMetrics",
    "SelectionReceipt",
]
