"""Unit tests for pellet_req_route bucketing, UTC half-open windows, and OOD screening."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.core import ValidationError
from recycled_resin_ab.pellet_req_route import PelletRequestRouteService


def _load_policy() -> dict:
    path = Path(__file__).resolve().parents[1] / "configs" / "ortho_policy.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _sample_flights() -> list[dict]:
    return [
        {
            "experiment_id": "EXP-A",
            "layer_id": "layer_mfi_rerank",
            "layer_salt": "salt-mfi-v1",
            "start_utc": "2026-12-01T00:00:00Z",
            "end_utc": "2026-12-10T00:00:00Z",
            "slot_start": 0,
            "slot_end": 1000,
        },
        {
            "experiment_id": "EXP-B",
            "layer_id": "layer_recall_blend",
            "layer_salt": "salt-recall-v2",
            "start_utc": "2026-12-01T08:00:00+08:00",
            "end_utc": "2026-12-10T08:00:00+08:00",
            "slot_start": 0,
            "slot_end": 1000,
        },
    ]


class TestPelletReqRoute(unittest.TestCase):
    def setUp(self) -> None:
        self.service = PelletRequestRouteService(_load_policy())

    def test_salted_sha256_bucket_determinism_and_salt_isolation(self) -> None:
        flights = _sample_flights()
        req = {
            "request_id": "R-1",
            "buyer_id": "BUYER-PP-901",
            "polymer_family": "rPP",
            "target_mfi": 22.0,
            "request_ts": "2026-12-05T12:00:00Z",
        }
        _, rep1 = self.service.evaluate_request(req, flights)
        _, rep2 = self.service.evaluate_request(req, flights)
        self.assertEqual(rep1.bucket_by_layer, rep2.bucket_by_layer)
        self.assertIn("layer_mfi_rerank", rep1.bucket_by_layer)
        self.assertIn("layer_recall_blend", rep1.bucket_by_layer)
        self.assertNotEqual(
            rep1.bucket_by_layer["layer_mfi_rerank"],
            rep1.bucket_by_layer["layer_recall_blend"],
        )

    def test_utc_half_open_window_boundary_and_timezone(self) -> None:
        flights = _sample_flights()[:1]
        # Exact start instant in +08:00 equals 2026-12-01T00:00:00Z -> MUST be included.
        req_start = {
            "request_id": "R-START",
            "buyer_id": "BUYER-1",
            "polymer_family": "rPP",
            "target_mfi": 15.0,
            "request_ts": "2026-12-01T08:00:00+08:00",
        }
        _, rep_start = self.service.evaluate_request(req_start, flights)
        self.assertTrue(rep_start.eligible)
        self.assertEqual(rep_start.request_ts_utc, "2026-12-01T00:00:00Z")
        self.assertEqual(rep_start.active_experiments, ["EXP-A"])

        # Exact end instant -> MUST be excluded by strict [start, end) half-open bound.
        req_end = dict(req_start, request_id="R-END", request_ts="2026-12-10T00:00:00Z")
        _, rep_end = self.service.evaluate_request(req_end, flights)
        self.assertEqual(rep_end.active_experiments, [])
        self.assertEqual(rep_end.reason_code, "NO_ACTIVE_FLIGHT_IN_WINDOW")

    def test_naive_timestamp_rejected(self) -> None:
        req = {
            "request_id": "R-NAIVE",
            "buyer_id": "BUYER-1",
            "polymer_family": "rPP",
            "target_mfi": 15.0,
            "request_ts": "2026-12-05T12:00:00",
        }
        with self.assertRaises(ValidationError) as ctx:
            self.service.evaluate_request(req, _sample_flights())
        self.assertEqual(ctx.exception.code, "NAIVE_TIMESTAMP_FORBIDDEN")

    def test_ood_non_resin_polymer_rejected(self) -> None:
        req = {
            "request_id": "R-OOD-POLY",
            "buyer_id": "BUYER-CERAMIC",
            "polymer_family": "CERAMIC_POWDER",
            "target_mfi": 0.0,
            "request_ts": "2026-12-05T12:00:00Z",
        }
        _, rep = self.service.evaluate_request(req, _sample_flights())
        self.assertFalse(rep.eligible)
        self.assertEqual(rep.reason_code, "OOD_POLYMER_UNSUPPORTED")
        self.assertEqual(rep.active_experiments, [])

    def test_out_of_envelope_mfi_rejected(self) -> None:
        req = {
            "request_id": "R-OOD-MFI",
            "buyer_id": "BUYER-MFI-HIGH",
            "polymer_family": "rHDPE",
            "target_mfi": 120.0,
            "request_ts": "2026-12-05T12:00:00Z",
        }
        _, rep = self.service.evaluate_request(req, _sample_flights())
        self.assertFalse(rep.eligible)
        self.assertEqual(rep.reason_code, "OOD_MFI_RANGE_EXCEEDED")

    def test_overlapping_flight_windows_flagged(self) -> None:
        overlapping_flights = [
            {
                "experiment_id": "EXP-OV-1",
                "layer_id": "layer_recall_blend",
                "layer_salt": "salt-1",
                "start_utc": "2026-12-01T00:00:00Z",
                "end_utc": "2026-12-15T00:00:00Z",
                "slot_start": 100,
                "slot_end": 500,
            },
            {
                "experiment_id": "EXP-OV-2",
                "layer_id": "layer_recall_blend",
                "layer_salt": "salt-1",
                "start_utc": "2026-12-10T00:00:00Z",
                "end_utc": "2026-12-20T00:00:00Z",
                "slot_start": 300,
                "slot_end": 700,
            },
        ]
        req = {
            "request_id": "R-OV",
            "buyer_id": "BUYER-OV",
            "polymer_family": "rPP",
            "target_mfi": 20.0,
            "request_ts": "2026-12-12T00:00:00Z",
        }
        _, rep = self.service.evaluate_request(req, overlapping_flights)
        self.assertEqual(len(rep.window_overlaps), 1)
        ov = rep.window_overlaps[0]
        self.assertEqual(ov.overlap_start_utc, "2026-12-10T00:00:00Z")
        self.assertEqual(ov.overlap_end_utc, "2026-12-15T00:00:00Z")
        self.assertEqual((ov.slot_overlap_start, ov.slot_overlap_end), (300, 500))


if __name__ == "__main__":
    unittest.main()
