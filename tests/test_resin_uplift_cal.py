"""Unit tests for resin_uplift_cal LogSumExp, Decimal conservation, ECE, and Helmholtz OOD."""

from __future__ import annotations

import json
import math
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest
from recycled_resin_ab.resin_uplift_cal import ResinUpliftCalService


def _load_guard() -> dict:
    path = Path(__file__).resolve().parents[1] / "configs" / "guard_thresholds.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _make_req(req_id: str, logits: tuple[float, ...]) -> BuyerPelletRequest:
    return BuyerPelletRequest(
        request_id=req_id,
        buyer_id="BUYER-CAL-1",
        polymer_family="rPP",
        polymer_grade="rPP-INJ-20",
        target_mfi=20.0,
        mfi_tolerance=2.0,
        max_ash_pct=5.0,
        request_ts_raw="2026-12-05T00:00:00Z",
        request_ts_utc=datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc),
        raw_logits=logits,
    )


class TestResinUpliftCal(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ResinUpliftCalService(_load_guard())

    def test_extreme_logits_logsumexp_softmax_decimal_oracle(self) -> None:
        req = _make_req("REQ-EXT", (500.0, 498.5, -500.0))
        res = self.service.calibrate_request(req)
        self.assertTrue(all(math.isfinite(p) for p in res.probabilities))
        self.assertEqual(Decimal(res.decimal_sum), Decimal("1.000000"))

        # High-precision Decimal oracle on shifted logits [0, -1.5/T, -1000/T]
        temp = Decimal(str(self.service.temperature))
        shifted = [Decimal("0"), Decimal("-1.5") / temp, Decimal("-1000") / temp]
        exps = [val.exp() for val in shifted]
        denom = sum(exps)
        oracle_p0 = float(exps[0] / denom)
        oracle_p1 = float(exps[1] / denom)
        self.assertLess(abs(res.probabilities[0] - oracle_p0), 1e-6)
        self.assertLess(abs(res.probabilities[1] - oracle_p1), 1e-6)
        self.assertLess(res.probabilities[2], 1e-12)

    def test_quota_basis_points_largest_remainder_conservation(self) -> None:
        req = _make_req("REQ-BPS", (1.2, 1.19, 1.18))
        res = self.service.calibrate_request(req)
        self.assertEqual(sum(res.quota_bps), 10000)
        self.assertEqual(Decimal(res.decimal_sum), Decimal("1.000000"))

    def test_temperature_calibration_ece_and_helmholtz_ood_rejection(self) -> None:
        # Overconfident miscalibrated batch: high logits [3.5, 0.0] with 70% positive rate.
        logits_batch = [[3.5, 0.0]] * 10
        labels = [1, 1, 1, 1, 1, 1, 1, 0, 0, 0]
        diag = self.service.evaluate_batch(logits_batch, labels, temperature=3.5)
        self.assertLess(diag.calibrated_ece, diag.raw_ece)

        in_dist = self.service.calibrate_request(_make_req("REQ-IN", (2.6, 0.9, -0.5)))
        self.assertFalse(in_dist.ood_rejected)
        self.assertEqual(in_dist.reason_code, "CALIBRATED_IN_DIST")

        ood_flat = self.service.calibrate_request(_make_req("REQ-OOD", (0.1, 0.1, 0.05)))
        self.assertTrue(ood_flat.ood_rejected)
        self.assertEqual(ood_flat.reason_code, "OOD_ENERGY_REJECTED")

    def test_all_negative_empty_positive_batch_safe(self) -> None:
        diag = self.service.evaluate_batch([[2.0, 0.1], [-1.0, 2.0]], [0, 0])
        self.assertEqual(diag.status, "EMPTY_POSITIVE_CLASS")
        self.assertEqual(diag.positive_count, 0)
        self.assertIsNone(diag.recall_at_half)

    def test_empty_eval_batch_safe(self) -> None:
        diag = self.service.evaluate_batch([], [])
        self.assertEqual(diag.status, "EMPTY_EVAL_BATCH")
        self.assertEqual(diag.sample_count, 0)
        self.assertIsNone(diag.precision_at_half)

    def test_batch_invariance_per_request_calibration(self) -> None:
        items = [
            _make_req("REQ-B1", (3.0, 1.0, -0.5)),
            _make_req("REQ-B2", (0.2, 0.1, 0.0)),
            _make_req("REQ-B3", (410.0, 408.0, -300.0)),
        ]
        single_probs = [self.service.calibrate_request(item).probabilities for item in items]
        batch_probs = [self.service.calibrate_request(item).probabilities for item in reversed(items)]
        self.assertEqual(single_probs, list(reversed(batch_probs)))


if __name__ == "__main__":
    unittest.main()
