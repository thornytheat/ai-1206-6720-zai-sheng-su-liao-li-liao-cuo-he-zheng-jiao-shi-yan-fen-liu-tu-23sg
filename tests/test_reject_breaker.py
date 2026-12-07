"""Unit tests for reject_breaker FSM transitions, voucher emission, and cache invalidation."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.core import ConfigHashRegistry
from recycled_resin_ab.reject_breaker import RejectBreakerService
from recycled_resin_ab.resin_srm_stat.contracts import (
    GuardStatisticalReport,
    SrmDiagnostic,
    WelfordSnapshot,
)


def _load_guard() -> dict:
    path = Path(__file__).resolve().parents[1] / "configs" / "guard_thresholds.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _make_report(
    exp_id: str = "EXP-MFI-AUTO-002",
    srm_detected: bool = False,
    p_value: float = 0.72,
    curr_rate: float = 0.015,
    mean_rate: float = 0.012,
    z_score: float = 1.0,
) -> GuardStatisticalReport:
    return GuardStatisticalReport(
        experiment_id=exp_id,
        srm=SrmDiagnostic(
            status="SRM_DETECTED" if srm_detected else "BALANCED",
            total_observed=1000,
            degrees_of_freedom=1,
            chi_square=20.0 if srm_detected else 0.12,
            p_value=p_value,
            alpha=0.001,
            srm_detected=srm_detected,
            expected_counts=[500.0, 500.0],
        ),
        welford=WelfordSnapshot(
            status="OK",
            count=15,
            mean=mean_rate,
            sample_variance=1e-6,
            safe_std=0.001,
            current_value=curr_rate,
            z_score=z_score,
            zero_variance=False,
        ),
        anomaly_flags=[],
    )


class TestRejectBreaker(unittest.TestCase):
    def test_immediate_trip_on_mfi_return_spike_emits_voucher(self) -> None:
        svc = RejectBreakerService(_load_guard())
        ev = svc.evaluate(_make_report(curr_rate=0.088, z_score=8.5), config_hash="cfg-1")
        self.assertTrue(ev.tripped)
        self.assertEqual(ev.new_state, "OPEN")
        self.assertTrue(ev.failover_to_control)
        self.assertIn("MFI_RETURN_SPIKE", ev.trigger_reasons)
        self.assertIsNotNone(ev.voucher)
        self.assertTrue(ev.voucher.voucher_id.startswith("VCH-"))

    def test_immediate_trip_on_srm_breach_fails_over_to_control(self) -> None:
        svc = RejectBreakerService(_load_guard())
        ev = svc.evaluate(_make_report(srm_detected=True, p_value=1e-6, curr_rate=0.013), config_hash="cfg-2")
        self.assertTrue(ev.tripped)
        self.assertEqual(ev.new_state, "OPEN")
        self.assertIn("SRM_DRIFT_BREACH", ev.trigger_reasons)
        self.assertEqual(ev.fallback_arm, "control")

    def test_consecutive_warnings_transition_closed_half_open_open(self) -> None:
        svc = RejectBreakerService(_load_guard())
        ev1 = svc.evaluate(_make_report(curr_rate=0.036, z_score=2.0), config_hash="cfg-w")
        self.assertFalse(ev1.tripped)
        self.assertEqual(ev1.new_state, "HALF_OPEN")
        ev2 = svc.evaluate(_make_report(curr_rate=0.037, z_score=2.2), config_hash="cfg-w")
        self.assertTrue(ev2.tripped)
        self.assertEqual(ev2.new_state, "OPEN")
        self.assertIsNotNone(ev2.voucher)

    def test_healthy_window_resets_half_open_streak(self) -> None:
        svc = RejectBreakerService(_load_guard())
        ev1 = svc.evaluate(_make_report(curr_rate=0.036, z_score=2.0), config_hash="cfg-r")
        self.assertEqual(ev1.new_state, "HALF_OPEN")
        ev2 = svc.evaluate(_make_report(curr_rate=0.012, z_score=0.1), config_hash="cfg-r")
        self.assertEqual(ev2.new_state, "CLOSED")
        self.assertFalse(ev2.tripped)
        self.assertEqual(svc.get_state("EXP-MFI-AUTO-002").breach_streak, 0)

    def test_open_breaker_stays_failover_without_duplicate_voucher(self) -> None:
        svc = RejectBreakerService(_load_guard())
        ev1 = svc.evaluate(_make_report(curr_rate=0.090), config_hash="cfg-o")
        self.assertIsNotNone(ev1.voucher)
        ev2 = svc.evaluate(_make_report(curr_rate=0.012), config_hash="cfg-o")
        self.assertTrue(ev2.tripped)
        self.assertTrue(ev2.failover_to_control)
        self.assertIsNone(ev2.voucher)

    def test_breaker_policy_cache_invalidates_on_config_hash_change(self) -> None:
        registry = ConfigHashRegistry("h1")
        svc = RejectBreakerService(_load_guard(), registry=registry)
        svc.get_policy("h1")
        svc.get_policy("h1")
        self.assertEqual(svc.cache_hits, 1)
        self.assertEqual(svc.cache_misses, 1)
        registry.propagate("h2", version=2, trigger="rollback")
        self.assertEqual(svc.invalidation_count, 1)
        svc.get_policy("h1")
        self.assertEqual(svc.cache_misses, 2)


if __name__ == "__main__":
    unittest.main()
