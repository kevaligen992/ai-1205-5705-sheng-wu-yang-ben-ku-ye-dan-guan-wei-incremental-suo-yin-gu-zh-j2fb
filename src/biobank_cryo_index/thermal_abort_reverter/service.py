"""Public facade service for thermal-excursion assessment and generation rollback."""

from __future__ import annotations

from typing import Iterable

from biobank_cryo_index.cryo_gen_committer.service import CryoGenCommitterService
from biobank_cryo_index.cryo_rack_ingest.contracts import ArbitratedRackState
from biobank_cryo_index.dewar_tombstone_map.contracts import ThermalExcursionEvent

from .abort_rollback import assess_thermal_excursions, execute_thermal_abort
from .contracts import ExcursionAssessment, RollbackOrder, RollbackRequest


class ThermalAbortReverterService:
    """Assesses thermal excursions and reverts generation pointers atomically."""

    def __init__(self, committer: CryoGenCommitterService) -> None:
        self._committer = committer

    def assess_excursions(
        self,
        excursions: Iterable[ThermalExcursionEvent],
        rack_states: Iterable[ArbitratedRackState],
    ) -> ExcursionAssessment:
        return assess_thermal_excursions(excursions, rack_states)

    def revert_on_abort(self, request: RollbackRequest) -> RollbackOrder:
        return execute_thermal_abort(request, self._committer)
