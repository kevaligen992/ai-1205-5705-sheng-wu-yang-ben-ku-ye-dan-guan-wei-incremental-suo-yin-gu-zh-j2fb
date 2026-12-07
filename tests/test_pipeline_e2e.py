"""End-to-end tests for CLI, HTTP API server, sample_data pipeline, and read-only path safety."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from biobank_cryo_index.core.cryo_sqlite import resolve_writable_state_dir
from biobank_cryo_index.pipeline import BiobankCryoPipeline
from biobank_cryo_index.server import create_http_server


class TestPipelineE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "state"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pipeline_demo_with_sample_data(self) -> None:
        pipe = BiobankCryoPipeline(state_dir=self.state_dir)
        out = pipe.run_demo()
        self.assertEqual(out["active_generation_id"], 1)
        self.assertEqual(out["ingest_summary"]["conflicts_arbitrated"], 1)
        self.assertTrue(out["ledger_audit"]["chain_valid"])
        self.assertTrue(out["ledger_audit"]["conservation_valid"])
        self.assertGreater(out["retrieval_eval"]["mean_ndcg_at_k"], 0.9)

    def test_pipeline_degraded_triggers_stale_reject_and_rollback(self) -> None:
        pipe = BiobankCryoPipeline(state_dir=self.state_dir)
        out = pipe.run_degraded()
        self.assertFalse(out["stale_commit_rejected"]["accepted"])
        self.assertEqual(out["stale_commit_rejected"]["status_code"], "STALE_GENERATION_CONFLICT")
        self.assertEqual(out["degraded_eval"]["empty_relevant_count"], 1)
        self.assertTrue(out["rollback_order"]["accepted"])
        self.assertEqual(out["active_generation_after_rollback"], 1)
        self.assertIn("DEWAR-LN2-02", out["tombstone_after_rollback"]["masked_dewars"])
        self.assertTrue(out["ledger_audit"]["chain_valid"])

    def test_cli_demo_and_degraded_subprocesses(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        for cmd in ("demo", "degraded"):
            proc = subprocess.run(
                [sys.executable, "-m", "biobank_cryo_index.cli", "--state-dir", str(self.state_dir / cmd), cmd],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["mode"], cmd)
            self.assertTrue(parsed["ledger_audit"]["chain_valid"])

    def test_http_server_routes_commit_search_and_revert(self) -> None:
        server, _ = create_http_server(host="127.0.0.1", port=0, state_dir=str(self.state_dir))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
                paths = {r["path"] for r in routes}
                self.assertIn("/api/v1/biobank/commit", paths)
                self.assertIn("/api/v1/biobank/revert", paths)

            req_demo = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/biobank/demo",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_demo, timeout=5) as resp:
                demo_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(demo_res["active_generation_id"], 1)

            req_search = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/biobank/search",
                data=json.dumps(
                    {"query_id": "Q-HTTP", "required_zone": "LN2_VAPOR", "required_bsl": 2, "tags": ["pbmc"]}
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_search, timeout=5) as resp:
                search_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(search_res["status_code"], "OK")
                self.assertGreaterEqual(len(search_res["candidates"]), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_server_returns_409_on_stale_commit(self) -> None:
        server, _ = create_http_server(host="127.0.0.1", port=0, state_dir=str(self.state_dir))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/biobank/demo", data=b"{}", method="POST"),
                timeout=5,
            ).read()

            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/biobank/commit",
                data=json.dumps({"expected_generation": 0, "deltas": []}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(stale_req, timeout=5)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()

    def test_readonly_preferred_dir_falls_back_cleanly(self) -> None:
        ro_target = Path(self.tmp.name) / "non_writable_parent"
        ro_target.mkdir()
        ro_target.chmod(0o555)
        blocker_file = Path(self.tmp.name) / "blocker_file"
        blocker_file.write_text("readonly-sentinel", encoding="utf-8")
        fallback_target = Path(self.tmp.name) / "fallback_env_state"
        prev_env = os.environ.get("BIOBANK_STATE_DIR")
        os.environ["BIOBANK_STATE_DIR"] = str(fallback_target)
        try:
            # A regular file blocking mkdir fails deterministically even under uid 0 (root) in containers
            resolved_blocked = resolve_writable_state_dir(blocker_file / "nested_state")
            self.assertEqual(resolved_blocked, fallback_target)
            self.assertTrue(resolved_blocked.exists())

            resolved = resolve_writable_state_dir(ro_target / "nested_state")
            if os.geteuid() != 0:
                self.assertEqual(resolved, fallback_target)
            self.assertTrue(resolved.exists())
            probe = resolved / "probe.txt"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        finally:
            if prev_env is None:
                os.environ.pop("BIOBANK_STATE_DIR", None)
            else:
                os.environ["BIOBANK_STATE_DIR"] = prev_env
            ro_target.chmod(0o755)


if __name__ == "__main__":
    unittest.main()
