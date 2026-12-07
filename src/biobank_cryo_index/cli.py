"""Command-line interface for biobank cryogenic indexing and thermal-abort rollback."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from biobank_cryo_index.core.cryo_sqlite import load_json
from biobank_cryo_index.pipeline import BiobankCryoPipeline
from biobank_cryo_index.server import run_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="biobank-cryo-index",
        description="Biobank cryogenic dewar incremental indexer, BSL-isolated retriever, and thermal abort reverter.",
    )
    parser.add_argument("--config", help="Path to biobank_cryo.json config")
    parser.add_argument("--state-dir", help="Writable directory for SQLite WAL DB and snapshots")
    parser.add_argument("--sample-dir", help="Directory containing sample_data/*.json")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run baseline ingest, commit, hybrid search, and ledger audit")
    sub.add_parser("degraded", help="Run degraded dirty-delta, thermal-breach, and abort-rollback flow")
    sub.add_parser("audit", help="Verify ledger hash chain and slot conservation")

    ingest_p = sub.add_parser("ingest", help="Validate and arbitrate a rack-delta JSON file")
    ingest_p.add_argument("--deltas", required=True, help="Path to JSON containing delta events")

    search_p = sub.add_parser("search", help="Run aliquot slot retrieval from a query JSON file")
    search_p.add_argument("--query", required=True, help="Path to single query JSON object")

    revert_p = sub.add_parser("revert", help="Execute optimistic rollback to a target generation")
    revert_p.add_argument("--expected-gen", type=int, required=True)
    revert_p.add_argument("--target-gen", type=int)
    revert_p.add_argument("--excursions", help="Optional JSON file with excursion events")
    revert_p.add_argument("--reason", default="manual_thermal_abort")

    serve_p = sub.add_parser("serve", help="Start HTTP API server")
    serve_p.add_argument("--host", default="0.0.0.0")
    serve_p.add_argument("--port", type=int, default=8000)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "serve":
        run_server(
            host=args.host,
            port=args.port,
            config_path=args.config,
            state_dir=args.state_dir,
            sample_dir=args.sample_dir,
        )
        return 0

    pipeline = BiobankCryoPipeline(
        config_path=args.config,
        state_dir=args.state_dir,
        sample_dir=args.sample_dir,
    )

    if args.command == "demo":
        out = pipeline.run_demo()
    elif args.command == "degraded":
        out = pipeline.run_degraded()
    elif args.command == "audit":
        out = {
            "active_generation_id": pipeline.committer.get_active_generation_id(),
            "generations": pipeline.committer.list_snapshots(),
            "ledger_audit": pipeline.ledger.verify_audit_chain().to_dict(),
        }
    elif args.command == "ingest":
        raw = load_json(args.deltas)
        events = raw if isinstance(raw, list) else raw.get("baseline_deltas", raw.get("deltas", []))
        report = pipeline.ingest_deltas(events)
        out = {
            "accepted": len(report.accepted_states),
            "quarantined": len(report.quarantined_states),
            "conflicts": len(report.conflicts),
            "rejected": [
                {"event_id": r.event_id, "box_id": r.box_id, "reason_code": r.reason_code}
                for r in report.rejected
            ],
            "zone_free_slots": report.zone_free_slots,
        }
    elif args.command == "search":
        q = load_json(args.query)
        out = pipeline.search_slots(q)
    elif args.command == "revert":
        exc_list = []
        if args.excursions:
            raw_exc = load_json(args.excursions)
            exc_list = raw_exc if isinstance(raw_exc, list) else raw_exc.get("critical_excursions", [])
        order = pipeline.rollback_on_excursion(
            expected_active_generation=args.expected_gen,
            target_generation_id=args.target_gen,
            raw_excursions=exc_list,
            reason=args.reason,
        )
        out = order.to_dict()
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if order.accepted else 2
    else:
        parser.error(f"Unknown command {args.command}")
        return 2

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
