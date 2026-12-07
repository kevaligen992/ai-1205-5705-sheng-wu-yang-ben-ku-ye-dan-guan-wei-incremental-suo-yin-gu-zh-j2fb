"""Pure stdlib ThreadingHTTPServer JSON API for biobank cryogenic indexing and rollback."""

from __future__ import annotations

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from biobank_cryo_index.pipeline import BiobankCryoPipeline

ROUTE_INDEX = [
    {"method": "GET", "path": "/healthz", "description": "Service liveness and active generation pointer"},
    {"method": "GET", "path": "/routes", "description": "Machine-readable route index"},
    {"method": "GET", "path": "/api/v1/biobank/generations", "description": "List generation snapshots"},
    {"method": "GET", "path": "/api/v1/biobank/ledger", "description": "List ledger entries and hash-chain audit"},
    {"method": "GET", "path": "/api/v1/biobank/tombstones", "description": "Active dewar/rack tombstone mask"},
    {"method": "GET", "path": "/api/v1/biobank/cache-stats", "description": "Generation-bound cache invalidation stats"},
    {"method": "POST", "path": "/api/v1/biobank/ingest", "description": "Arbitrate rack delta stream"},
    {"method": "POST", "path": "/api/v1/biobank/commit", "description": "Optimistic-lock commit new generation"},
    {"method": "POST", "path": "/api/v1/biobank/search", "description": "Hybrid BSL-isolated aliquot slot retrieval"},
    {"method": "POST", "path": "/api/v1/biobank/revert", "description": "Thermal-excursion abort rollback"},
    {"method": "POST", "path": "/api/v1/biobank/demo", "description": "Run baseline demo scenario"},
    {"method": "POST", "path": "/api/v1/biobank/degraded", "description": "Run degraded thermal-abort scenario"},
]


def make_handler(pipeline: BiobankCryoPipeline) -> type[BaseHTTPRequestHandler]:
    """Bind a ThreadingHTTPServer handler class to a shared BiobankCryoPipeline."""

    class BiobankRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            length = int(raw_len) if raw_len.isdigit() else 0
            if length <= 0:
                return {}
            data = self.rfile.read(length)
            if not data:
                return {}
            parsed = json.loads(data.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                stats = pipeline.dual_index.cache_stats()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "biobank-cryo-index",
                        "active_generation_id": pipeline.committer.get_active_generation_id(),
                        "active_config_hash": stats.active_config_hash,
                        "indexed_boxes": stats.segment_box_count,
                    },
                )
            elif path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_INDEX})
            elif path == "/api/v1/biobank/generations":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "active_generation_id": pipeline.committer.get_active_generation_id(),
                        "generations": pipeline.committer.list_snapshots(),
                    },
                )
            elif path == "/api/v1/biobank/ledger":
                entries = [e.to_dict() for e in pipeline.ledger.list_entries()]
                audit = pipeline.ledger.verify_audit_chain().to_dict()
                self._send_json(HTTPStatus.OK, {"audit": audit, "entries": entries})
            elif path == "/api/v1/biobank/tombstones":
                query = self.path.split("?", 1)[1] if "?" in self.path else ""
                params = dict(part.split("=", 1) for part in query.split("&") if "=" in part)
                eval_ts = params.get("eval_timestamp_utc") or params.get("at_utc")
                if eval_ts:
                    from urllib.parse import unquote

                    eval_ts = unquote(eval_ts)
                    mask = pipeline.tombstones.resolve_mask_at(eval_ts)
                    mask_source = "QUERY_TIME_PROJECTION"
                else:
                    mask = pipeline.tombstones.current_mask()
                    mask_source = "RELEASE_ANCHOR"
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "invalidations": pipeline.tombstones.invalidation_count(),
                        "mask_source": mask_source,
                        "eval_timestamp_utc": eval_ts or (mask.eval_timestamp_utc if mask else None),
                        "mask": mask.to_dict() if mask else None,
                    },
                )
            elif path == "/api/v1/biobank/cache-stats":
                ds = pipeline.dual_index.cache_stats()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "dual_index": {
                            "active_generation_id": ds.active_generation_id,
                            "active_config_hash": ds.active_config_hash,
                            "cached_queries": ds.cached_queries,
                            "cache_hits": ds.cache_hits,
                            "cache_misses": ds.cache_misses,
                            "invalidations": ds.invalidations,
                            "stale_rejects": ds.stale_rejects,
                        },
                        "tombstone_invalidations": pipeline.tombstones.invalidation_count(),
                        "matcher_invalidations": pipeline.matcher.invalidation_count(),
                    },
                )
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON body: {exc}"})
                return

            try:
                if path == "/api/v1/biobank/ingest":
                    report = pipeline.ingest_deltas(
                        body.get("deltas", []),
                        raw_windows=body.get("windows", []),
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "accepted": [s.to_dict() for s in report.accepted_states],
                            "quarantined": [s.to_dict() for s in report.quarantined_states],
                            "conflicts": [
                                {
                                    "box_id": c.box_id,
                                    "winning_event_id": c.winning_event_id,
                                    "overridden_event_id": c.overridden_event_id,
                                    "reason": c.arbitration_reason,
                                }
                                for c in report.conflicts
                            ],
                            "rejected": [
                                {"event_id": r.event_id, "box_id": r.box_id, "reason_code": r.reason_code}
                                for r in report.rejected
                            ],
                        },
                    )
                elif path == "/api/v1/biobank/commit":
                    expected = int(body.get("expected_generation", pipeline.committer.get_active_generation_id()))
                    _, result = pipeline.commit_deltas(
                        expected_generation=expected,
                        raw_deltas=body.get("deltas", []),
                        raw_excursions=body.get("excursions", []),
                        raw_windows=body.get("windows", []),
                        operator_id=str(body.get("operator_id", "api_client")),
                        commit_ts_utc=str(body.get("commit_ts_utc", "2026-12-05T12:00:00Z")),
                        reason=str(body.get("reason", "api_commit")),
                    )
                    code = HTTPStatus.OK if result.accepted else HTTPStatus.CONFLICT
                    self._send_json(code, result.to_dict())
                elif path == "/api/v1/biobank/search":
                    res = pipeline.search_slots(body)
                    self._send_json(HTTPStatus.OK, res)
                elif path == "/api/v1/biobank/revert":
                    expected = int(
                        body.get("expected_active_generation", pipeline.committer.get_active_generation_id())
                    )
                    target = body.get("target_generation_id")
                    order = pipeline.rollback_on_excursion(
                        expected_active_generation=expected,
                        target_generation_id=int(target) if target is not None else None,
                        raw_excursions=body.get("excursions", []),
                        reason=str(body.get("reason", "api_thermal_abort")),
                        operator_id=str(body.get("operator_id", "api_safety_operator")),
                        abort_ts_utc=str(body.get("abort_ts_utc", "2026-12-05T12:05:00Z")),
                    )
                    code = HTTPStatus.OK if order.accepted else HTTPStatus.CONFLICT
                    self._send_json(code, order.to_dict())
                elif path == "/api/v1/biobank/demo":
                    self._send_json(HTTPStatus.OK, pipeline.run_demo())
                elif path == "/api/v1/biobank/degraded":
                    self._send_json(HTTPStatus.OK, pipeline.run_degraded())
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
            except KeyError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Missing required field: {exc}"})
            except ValueError as exc:
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})

    return BiobankRequestHandler


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    config_path: str | None = None,
    state_dir: str | None = None,
    sample_dir: str | None = None,
) -> tuple[ThreadingHTTPServer, BiobankCryoPipeline]:
    pipeline = BiobankCryoPipeline(
        config_path=config_path,
        state_dir=state_dir,
        sample_dir=sample_dir,
    )
    handler = make_handler(pipeline)
    server = ThreadingHTTPServer((host, port), handler)
    return server, pipeline


def run_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    config_path: str | None = None,
    state_dir: str | None = None,
    sample_dir: str | None = None,
) -> None:
    server, _ = create_http_server(
        host=host,
        port=port,
        config_path=config_path,
        state_dir=state_dir,
        sample_dir=sample_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Biobank Cryo Index HTTP Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--config", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--sample-dir", default=None)
    args = parser.parse_args()
    run_server(
        host=args.host,
        port=args.port,
        config_path=args.config,
        state_dir=args.state_dir,
        sample_dir=args.sample_dir,
    )


if __name__ == "__main__":
    main()
