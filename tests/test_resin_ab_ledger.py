"""Unit tests for resin_ab_ledger verdict archive, cache invalidation, and atomic JSON export."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.core import ConfigHashRegistry, ResinWalStore
from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest, RouteEligibilityReport
from recycled_resin_ab.reject_breaker.contracts import RollbackVoucher
from recycled_resin_ab.resin_ab_ledger import ResinAbLedgerService
from recycled_resin_ab.resin_ortho_grid.contracts import ArbitrationDecision, LayerAssignment
from recycled_resin_ab.resin_uplift_cal.contracts import UpliftCalibrationResult


def _sample_bundle(request_id: str, config_hash: str):
    req = BuyerPelletRequest(
        request_id=request_id,
        buyer_id="BUYER-LEDGER-77",
        polymer_family="rPP",
        polymer_grade="rPP-INJ-20",
        target_mfi=20.0,
        mfi_tolerance=2.0,
        max_ash_pct=5.0,
        request_ts_raw="2026-12-06T00:00:00Z",
        request_ts_utc=datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc),
    )
    elig = RouteEligibilityReport(
        request_id=request_id,
        buyer_id="BUYER-LEDGER-77",
        eligible=True,
        reason_code="ELIGIBLE",
        polymer_family="rPP",
        request_ts_utc="2026-12-06T00:00:00Z",
        bucket_by_layer={"layer_mfi_rerank": 144},
        active_experiments=["EXP-MFI-AUTO-002"],
    )
    arb = ArbitrationDecision(
        request_id=request_id,
        buyer_id="BUYER-LEDGER-77",
        config_hash=config_hash,
        decision_status="EXCLUSIVE_ASSIGNED",
        winning_assignment=LayerAssignment(
            experiment_id="EXP-MFI-AUTO-002",
            layer_id="layer_mfi_rerank",
            layer_type="exclusive_domain",
            priority_rank=300,
            bucket_id=144,
            variant_id="mfi_narrow_band",
            is_control=False,
            status="CANDIDATE",
        ),
    )
    cal = UpliftCalibrationResult(
        request_id=request_id,
        temperature=1.65,
        logsumexp=1.82,
        helmholtz_energy=-3.01,
        energy_threshold=-2.15,
        ood_rejected=False,
        reason_code="CALIBRATED_IN_DIST",
        probabilities=[0.72, 0.28],
        decimal_probabilities=["0.720000", "0.280000"],
        decimal_sum="1.000000",
        quota_bps=[7200, 2800],
    )
    return req, elig, arb, cal


class TestResinAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "ledger.sqlite3"
        self.store = ResinWalStore(self.db_path)
        self.registry = ConfigHashRegistry("hash-v1")
        self.ledger = ResinAbLedgerService(self.store, registry=self.registry)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_verdict_bound_to_config_hash_and_persisted_in_wal(self) -> None:
        req, elig, arb, cal = _sample_bundle("REQ-L1", "hash-v1")
        verdict = self.ledger.record_verdict(req, elig, arb, cal)
        self.assertEqual(verdict.config_hash, "hash-v1")
        snap = self.ledger.query_ledger(limit=10, config_hash="hash-v1")
        self.assertEqual(snap.verdict_count, 1)
        self.assertEqual(snap.verdicts[0]["verdict_id"], verdict.verdict_id)

    def test_voucher_archiving_and_query(self) -> None:
        voucher = RollbackVoucher(
            voucher_id="VCH-1234567890ABCDEF",
            experiment_id="EXP-MFI-AUTO-002",
            namespace="recycled_resin_ab_q4",
            previous_version=1,
            new_version=2,
            config_hash="hash-v2",
            trigger_reason="MFI_RETURN_SPIKE",
            fallback_arm="control",
            metrics={"current_return_rate": 0.089},
            issued_utc="2026-12-06T01:00:00Z",
        )
        self.ledger.record_voucher(voucher)
        snap = self.ledger.query_ledger(limit=10)
        self.assertEqual(snap.voucher_count, 1)
        self.assertEqual(snap.vouchers[0]["voucher_id"], "VCH-1234567890ABCDEF")

    def test_ledger_summary_cache_hit_and_config_hash_invalidation(self) -> None:
        req, elig, arb, cal = _sample_bundle("REQ-L2", "hash-v1")
        self.ledger.record_verdict(req, elig, arb, cal)
        s1 = self.ledger.query_ledger(limit=20, config_hash="hash-v1")
        s2 = self.ledger.query_ledger(limit=20, config_hash="hash-v1")
        self.assertFalse(s1.summary_from_cache)
        self.assertTrue(s2.summary_from_cache)

        self.registry.propagate("hash-v2", version=2, trigger="publish")
        self.assertEqual(self.ledger.invalidation_count, 1)
        s3 = self.ledger.query_ledger(limit=20, config_hash="hash-v1")
        self.assertFalse(s3.summary_from_cache)

    def test_atomic_json_export_roundtrip(self) -> None:
        req, elig, arb, cal = _sample_bundle("REQ-EXP", "hash-v1")
        self.ledger.record_verdict(req, elig, arb, cal)
        out_path = Path(self.tmpdir.name) / "export" / "ledger_dump.json"
        receipt = self.ledger.export_json(out_path)
        self.assertTrue(receipt.written)
        self.assertFalse(receipt.fallback_used)
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["ledger"]["verdict_count"], 1)

    def test_unwritable_export_path_returns_fallback_diagnostics(self) -> None:
        # Regular file used as parent directory deterministically triggers NotADirectoryError even as UID 0.
        blocker = Path(self.tmpdir.name) / "blocker_file"
        blocker.write_text("occupied", encoding="utf-8")
        receipt = self.ledger.export_json(blocker / "nested" / "ledger.json")
        self.assertFalse(receipt.written)
        self.assertTrue(receipt.fallback_used)
        self.assertIsNotNone(receipt.error)

    def test_wal_store_unwritable_db_path_falls_back_cleanly(self) -> None:
        blocker = Path(self.tmpdir.name) / "db_blocker"
        blocker.write_text("occupied", encoding="utf-8")
        fallback_store = ResinWalStore(blocker / "nested.sqlite3", allow_fallback=True)
        try:
            self.assertTrue(fallback_store.fallback_used)
            self.assertIsNotNone(fallback_store.fallback_reason)
            fallback_ledger = ResinAbLedgerService(fallback_store)
            req, elig, arb, cal = _sample_bundle("REQ-FB", "hash-fb")
            fallback_ledger.record_verdict(req, elig, arb, cal)
            self.assertEqual(fallback_ledger.query_ledger().verdict_count, 1)
        finally:
            fallback_store.close()


if __name__ == "__main__":
    unittest.main()
