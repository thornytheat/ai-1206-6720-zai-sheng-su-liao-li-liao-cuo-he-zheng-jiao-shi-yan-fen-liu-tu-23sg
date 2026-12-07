"""End-to-end integration tests for CLI subcommands, HTTP ThreadingHTTPServer, and version propagation."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.cli import ResinPipelineRuntime, main as cli_main
from recycled_resin_ab.server import create_server


class TestEndToEnd(unittest.TestCase):
    def test_cli_demo_subcommand_outputs_valid_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["mode"], "demo")
        self.assertEqual(data["routed_count"], 3)
        self.assertFalse(data["guard"]["breaker"]["tripped"])

    def test_cli_degraded_subcommand_trips_breaker_and_invalidates_caches(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["mode"], "degraded")
        self.assertTrue(data["srm_spike_breaker_guard"]["breaker"]["tripped"])
        self.assertIsNotNone(data["srm_spike_breaker_guard"]["rollback"])
        invalidations = data["cache_invalidations"]
        self.assertGreaterEqual(invalidations["resin_ortho_grid"], 2)
        self.assertGreaterEqual(invalidations["reject_breaker"], 2)
        self.assertGreaterEqual(invalidations["resin_ab_ledger"], 2)

    def test_cli_route_guard_publish_rollback_ledger_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli.sqlite3")
            export_path = str(Path(tmpdir) / "ledger_export.json")
            flights_path = str(Path(__file__).resolve().parents[1] / "sample_data" / "pellet_experiment_flights.json")

            for argv in (
                ["--db-path", db_path, "publish", "--namespace", "ns_cli", "--flights-file", flights_path, "--expected-version", "0"],
                ["--db-path", db_path, "route", "--buyer-id", "BUYER-CLI-88", "--namespace", "ns_cli"],
                ["--db-path", db_path, "guard", "--experiment-id", "EXP-MFI-AUTO-002", "--observed-counts", "650,350", "--expected-weights", "0.5,0.5", "--mfi-returns", "0.01,0.012,0.011", "--current-return-rate", "0.09", "--namespace", "ns_cli"],
                ["--db-path", db_path, "rollback", "--namespace", "ns_cli", "--experiment-id", "EXP-RECALL-003", "--reason", "MANUAL_CHECK"],
                ["--db-path", db_path, "ledger", "--limit", "10", "--export-path", export_path],
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = cli_main(argv)
                self.assertEqual(code, 0)
            exported = json.loads(Path(export_path).read_text(encoding="utf-8"))
            self.assertGreaterEqual(exported["ledger"]["verdict_count"], 1)
            self.assertGreaterEqual(exported["ledger"]["voucher_count"], 2)

    def test_http_server_healthz_routes_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            srv = create_server(host="127.0.0.1", port=0, db_path=str(Path(tmpdir) / "http.sqlite3"))
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    routes = json.loads(resp.read().decode("utf-8"))["routes"]
                    self.assertGreaterEqual(len(routes), 7)

                req_payload = json.dumps(
                    {
                        "request_id": "REQ-HTTP-1",
                        "buyer_id": "BUYER-HTTP-101",
                        "polymer_family": "rPP",
                        "polymer_grade": "rPP-INJ-20",
                        "target_mfi": 20.0,
                        "request_ts": "2026-12-06T08:00:00+08:00",
                        "raw_logits": [2.5, 0.8, -0.4],
                    }
                ).encode("utf-8")
                http_req = urllib.request.Request(
                    f"{base}/api/resin/route",
                    data=req_payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(http_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    routed = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(routed["verdict"]["buyer_id"], "BUYER-HTTP-101")

                with urllib.request.urlopen(f"{base}/api/resin/ledger?limit=10", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    ledger = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(ledger["verdict_count"], 1)
            finally:
                srv.shutdown()
                srv.runtime.close()
                srv.server_close()

    def test_http_server_malformed_and_stale_requests_return_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            srv = create_server(host="127.0.0.1", port=0, db_path=str(Path(tmpdir) / "http_err.sqlite3"))
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                bad_req = urllib.request.Request(
                    f"{base}/api/resin/route",
                    data=b"{bad-json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)
                err_body = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertEqual(err_body["error_code"], "MALFORMED_JSON")

                stale_pub = urllib.request.Request(
                    f"{base}/api/resin/exp/publish",
                    data=json.dumps(
                        {
                            "namespace": "recycled_resin_ab_q4",
                            "expected_version": 0,
                            "experiments": [
                                {
                                    "experiment_id": "EXP-X",
                                    "layer_id": "layer_recall_blend",
                                    "start_utc": "2026-12-01T00:00:00Z",
                                    "end_utc": "2026-12-10T00:00:00Z",
                                    "variants": [{"variant_id": "v1", "weight": 1.0, "is_control": True}],
                                }
                            ],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(stale_pub, timeout=3)
                self.assertEqual(ctx2.exception.code, 400)
                err2 = json.loads(ctx2.exception.read().decode("utf-8"))
                self.assertEqual(err2["error_code"], "STALE_VERSION_CONFLICT")
            finally:
                srv.shutdown()
                srv.runtime.close()
                srv.server_close()

    def test_cross_module_version_propagation_recomputes_downstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rt = ResinPipelineRuntime(db_path=str(Path(tmpdir) / "prop.sqlite3"))
            try:
                snap1 = rt.ensure_default_flights()
                h1 = snap1["config_hash"]
                r1 = rt.route_buyer_request(
                    {
                        "request_id": "REQ-PROP-1",
                        "buyer_id": "BUYER-AUTO-PP-1001",
                        "polymer_family": "rPP",
                        "target_mfi": 20.0,
                        "request_ts": "2026-12-06T01:00:00Z",
                        "raw_logits": [2.4, 1.1, -0.5],
                    }
                )
                self.assertEqual(r1["verdict"]["config_hash"], h1)
                self.assertEqual(r1["verdict"]["winning_experiment_id"], "EXP-MFI-AUTO-002")

                # Trigger circuit-breaker rollback on EXP-MFI-AUTO-002 -> rotates config_hash and invalidates caches.
                guard_res = rt.evaluate_guard(
                    {
                        "experiment_id": "EXP-MFI-AUTO-002",
                        "observed_counts": [700, 300],
                        "expected_weights": [0.5, 0.5],
                        "mfi_return_rates": [0.011, 0.012, 0.013],
                        "current_return_rate": 0.095,
                    }
                )
                h2 = guard_res["active_config_hash"]
                self.assertNotEqual(h1, h2)
                self.assertGreaterEqual(rt.grid_service.invalidation_count, 2)
                self.assertGreaterEqual(rt.breaker_service.invalidation_count, 2)
                self.assertGreaterEqual(rt.ledger_service.invalidation_count, 2)

                # Subsequent buyer request routes under new config_hash without paused EXP-MFI-AUTO-002.
                r2 = rt.route_buyer_request(
                    {
                        "request_id": "REQ-PROP-2",
                        "buyer_id": "BUYER-AUTO-PP-1001",
                        "polymer_family": "rPP",
                        "target_mfi": 20.0,
                        "request_ts": "2026-12-06T02:00:00Z",
                        "raw_logits": [2.4, 1.1, -0.5],
                    }
                )
                self.assertEqual(r2["verdict"]["config_hash"], h2)
                self.assertNotEqual(r2["verdict"]["winning_experiment_id"], "EXP-MFI-AUTO-002")
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main()
