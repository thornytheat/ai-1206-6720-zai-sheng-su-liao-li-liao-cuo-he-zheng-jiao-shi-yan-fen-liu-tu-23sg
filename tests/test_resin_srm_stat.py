"""Unit tests for resin_srm_stat chi-square SRM detector and Welford variance monitor."""

from __future__ import annotations

import json
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.core import ValidationError
from recycled_resin_ab.resin_srm_stat import ResinSrmStatService


def _load_guard() -> dict:
    path = Path(__file__).resolve().parents[1] / "configs" / "guard_thresholds.json"
    return json.loads(path.read_text(encoding="utf-8"))


class TestResinSrmStat(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ResinSrmStatService(_load_guard())

    def test_chi_square_p_value_matches_analytical_reference(self) -> None:
        # 500 + 500 split with observed [531, 469] => chi2 = (31^2)/500 * 2 = 3.844, df=1, p ≈ 0.05
        diag = self.service.evaluate_srm([531, 469], [0.5, 0.5])
        self.assertAlmostEqual(diag.chi_square, 3.844, places=3)
        self.assertAlmostEqual(diag.p_value, 0.049924, places=4)
        self.assertFalse(diag.srm_detected)
        self.assertEqual(diag.status, "BALANCED")

    def test_srm_detects_skewed_traffic_ratio(self) -> None:
        diag = self.service.evaluate_srm([640, 360], [0.5, 0.5])
        self.assertTrue(diag.srm_detected)
        self.assertEqual(diag.status, "SRM_DETECTED")
        self.assertLess(diag.p_value, 0.001)

    def test_srm_empty_bucket_and_zero_traffic_safe(self) -> None:
        zero_diag = self.service.evaluate_srm([0, 0], [0.5, 0.5])
        self.assertEqual(zero_diag.status, "EMPTY_TRAFFIC")
        self.assertEqual(zero_diag.p_value, 1.0)
        self.assertFalse(zero_diag.srm_detected)

        empty_list = self.service.evaluate_srm([], [])
        self.assertEqual(empty_list.status, "EMPTY_BUCKET_LIST")
        self.assertEqual(empty_list.p_value, 1.0)

    def test_srm_zero_expected_bucket_with_traffic_flagged(self) -> None:
        diag = self.service.evaluate_srm([500, 10], [1.0, 0.0])
        self.assertTrue(diag.srm_detected)
        self.assertEqual(diag.status, "ZERO_EXPECTED_BUCKET_TRAFFIC")
        self.assertEqual(diag.p_value, 0.0)

    def test_welford_large_offset_and_zero_variance_safe(self) -> None:
        # Large constant offset 1e5 + tiny deltas that break naive E[x^2] - E[x]^2 in float64.
        offset_series = [100000.0 + (i % 3) * 1e-6 for i in range(30)]
        snap = self.service.evaluate_welford(offset_series, 100000.0 + 5e-6)
        self.assertGreaterEqual(snap.sample_variance, 0.0)
        self.assertTrue(math.isfinite(snap.safe_std))
        self.assertTrue(math.isfinite(snap.z_score))

        # Exact zero-variance constant stream must never divide by zero.
        const_series = [100000.015] * 12
        const_snap = self.service.evaluate_welford(const_series, 100000.015)
        self.assertTrue(const_snap.zero_variance)
        self.assertEqual(const_snap.sample_variance, 0.0)
        self.assertEqual(const_snap.status, "ZERO_VARIANCE_STREAM")
        self.assertEqual(const_snap.z_score, 0.0)

    def test_welford_empty_and_single_sample_streams_safe(self) -> None:
        empty_snap = self.service.evaluate_welford([], 0.02)
        self.assertEqual(empty_snap.status, "EMPTY_RETURN_STREAM")
        self.assertEqual(empty_snap.z_score, 0.0)

        single_snap = self.service.evaluate_welford([0.015], 0.025)
        self.assertEqual(single_snap.status, "INSUFFICIENT_VARIANCE_SAMPLES")
        self.assertTrue(math.isfinite(single_snap.z_score))

        with self.assertRaises(ValidationError):
            self.service.evaluate_welford([float("nan")], 0.01)


if __name__ == "__main__":
    unittest.main()
