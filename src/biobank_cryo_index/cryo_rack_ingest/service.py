"""Public facade service for cryogenic rack delta ingestion and conflict arbitration."""

from __future__ import annotations

from typing import Any, Iterable

from .contracts import (
    CryoZoneSpec,
    IngestBatchReport,
    MaintenanceInterval,
    RackDeltaEvent,
)
from .rack_stream import arbitrate_box_deltas, is_in_half_open_temp


class CryoRackIngestService:
    """Ingests raw or typed rack delta streams and returns conflict-arbitrated states."""

    def __init__(self, zone_specs: dict[str, CryoZoneSpec] | None = None) -> None:
        self._zone_specs = zone_specs

    def ingest_deltas(
        self,
        events: Iterable[RackDeltaEvent | dict[str, Any]],
        maintenance_windows: Iterable[MaintenanceInterval | dict[str, Any]] = (),
        generation_id: int = 0,
    ) -> IngestBatchReport:
        parsed_events = [
            ev if isinstance(ev, RackDeltaEvent) else RackDeltaEvent.from_dict(ev)
            for ev in events
        ]
        parsed_windows = [
            win
            if isinstance(win, MaintenanceInterval)
            else MaintenanceInterval(
                window_id=str(win["window_id"]),
                target_id=str(win["target_id"]),
                start_utc=str(win["start_utc"]),
                end_utc=str(win["end_utc"]),
                reason=str(win.get("reason", "")),
            )
            for win in maintenance_windows
        ]
        return arbitrate_box_deltas(
            events=parsed_events,
            maintenance_windows=parsed_windows,
            zone_specs=self._zone_specs,
            generation_id=generation_id,
        )

    def check_zone_temperature(self, zone: str, temp_celsius: float) -> bool:
        """Check whether temp_celsius falls inside the zone's half-open [min, max) range."""
        return is_in_half_open_temp(zone, temp_celsius, self._zone_specs)
