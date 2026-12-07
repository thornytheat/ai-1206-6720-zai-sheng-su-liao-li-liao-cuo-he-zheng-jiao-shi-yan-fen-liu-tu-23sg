"""Unit tests for resin_exp_vault optimistic locking, overlap detection, and config_hash broadcast."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.core import (
    ConfigHashRegistry,
    DependencyCycleError,
    ResinWalStore,
    StaleVersionError,
    ValidationError,
)
from recycled_resin_ab.reject_breaker import RejectBreakerService
from recycled_resin_ab.resin_ab_ledger import ResinAbLedgerService
from recycled_resin_ab.resin_exp_vault import ResinExpVaultService
from recycled_resin_ab.resin_ortho_grid import ResinOrthoGridService


def _sample_experiments() -> list[dict]:
    return [
        {
            "experiment_id": "EXP-MFI-AUTO-002",
            "layer_id": "layer_mfi_rerank",
            "layer_type": "exclusive_domain",
            "layer_salt": "salt-mfi",
            "start_utc": "2026-11-15T00:00:00Z",
            "end_utc": "2026-12-20T00:00:00Z",
            "slot_start": 0,
            "slot_end": 500,
            "variants": [
                {"variant_id": "ctrl", "weight": 0.5, "is_control": True},
                {"variant_id": "treat", "weight": 0.5, "is_control": False},
            ],
            "status": "ACTIVE",
        }
    ]


class TestResinExpVault(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "vault.sqlite3"
        self.store = ResinWalStore(self.db_path)
        self.registry = ConfigHashRegistry("init")
        self.vault = ResinExpVaultService(self.store, self.registry)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_optimistic_lock_rejects_stale_version(self) -> None:
        res = self.vault.publish("ns_resin", _sample_experiments(), expected_version=0)
        self.assertEqual(res.version, 1)
        with self.assertRaises(StaleVersionError) as ctx:
            self.vault.publish("ns_resin", _sample_experiments(), expected_version=0)
        self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")

    def test_sequential_publish_increments_version_and_hash(self) -> None:
        r1 = self.vault.publish("ns_resin", _sample_experiments(), expected_version=0)
        exps2 = _sample_experiments()
        exps2[0]["slot_end"] = 700
        r2 = self.vault.publish("ns_resin", exps2, expected_version=1)
        self.assertEqual(r2.version, 2)
        self.assertNotEqual(r1.config_hash, r2.config_hash)

    def test_overlapping_effective_window_flagged(self) -> None:
        self.vault.publish(
            "ns_resin",
            _sample_experiments(),
            expected_version=0,
            effective_start_utc="2026-11-01T00:00:00Z",
            effective_end_utc="2026-12-15T00:00:00Z",
        )
        r2 = self.vault.publish(
            "ns_resin",
            _sample_experiments(),
            expected_version=1,
            effective_start_utc="2026-12-10T00:00:00Z",
            effective_end_utc="2026-12-31T00:00:00Z",
        )
        self.assertTrue(r2.has_window_overlap)
        self.assertEqual(len(r2.overlapping_versions), 1)
        self.assertEqual(r2.overlapping_versions[0].overlap_start_utc, "2026-12-10T00:00:00Z")

        with self.assertRaises(ValidationError) as ctx:
            self.vault.publish(
                "ns_resin",
                _sample_experiments(),
                expected_version=2,
                effective_start_utc="2026-12-12T00:00:00Z",
                effective_end_utc="2026-12-20T00:00:00Z",
                reject_on_overlap=True,
            )
        self.assertEqual(ctx.exception.code, "EFFECTIVE_WINDOW_OVERLAP")

    def test_rollback_pauses_experiment_issues_voucher_and_rotates_hash(self) -> None:
        pub = self.vault.publish("ns_resin", _sample_experiments(), expected_version=0)
        rb = self.vault.rollback_experiment(
            namespace="ns_resin",
            experiment_id="EXP-MFI-AUTO-002",
            trigger_reason="MFI_RETURN_SPIKE",
            expected_version=1,
        )
        self.assertEqual(rb.version, 2)
        self.assertNotEqual(pub.config_hash, rb.config_hash)
        self.assertEqual(rb.voucher.experiment_id, "EXP-MFI-AUTO-002")
        snap = self.vault.get_active_snapshot("ns_resin")
        self.assertEqual(snap["payload"]["experiments"][0]["status"], "ROLLED_BACK")

    def test_config_hash_propagation_invalidates_downstream_caches(self) -> None:
        root = Path(__file__).resolve().parents[1]
        policy = json.loads((root / "configs" / "ortho_policy.json").read_text(encoding="utf-8"))
        guard = json.loads((root / "configs" / "guard_thresholds.json").read_text(encoding="utf-8"))

        grid = ResinOrthoGridService(policy, registry=self.registry)
        breaker = RejectBreakerService(guard, registry=self.registry)
        ledger = ResinAbLedgerService(self.store, registry=self.registry)

        pub = self.vault.publish("ns_resin", _sample_experiments(), expected_version=0)
        self.assertEqual(set(pub.invalidated_modules), {"reject_breaker", "resin_ab_ledger", "resin_ortho_grid"})
        self.assertEqual(grid.invalidation_count, 1)
        self.assertEqual(breaker.invalidation_count, 1)
        self.assertEqual(ledger.invalidation_count, 1)

        self.vault.rollback_experiment("ns_resin", "EXP-MFI-AUTO-002", "SRM_DRIFT_BREACH")
        self.assertEqual(grid.invalidation_count, 2)
        self.assertEqual(breaker.invalidation_count, 2)
        self.assertEqual(ledger.invalidation_count, 2)

    def test_dependency_cycle_detection_blocks_cyclic_cache_graph(self) -> None:
        with self.assertRaises(DependencyCycleError) as ctx:
            self.registry.register_stage_edges(
                {
                    "resin_ortho_grid": ["resin_exp_vault"],
                    "resin_exp_vault": ["reject_breaker"],
                    "reject_breaker": ["resin_ortho_grid"],
                }
            )
        self.assertEqual(ctx.exception.code, "STAGE_DEPENDENCY_CYCLE")


if __name__ == "__main__":
    unittest.main()
