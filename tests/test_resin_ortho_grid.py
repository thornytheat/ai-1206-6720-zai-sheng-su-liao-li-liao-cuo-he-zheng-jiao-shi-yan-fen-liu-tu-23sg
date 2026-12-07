"""Unit tests for resin_ortho_grid priority arbitration, slot conservation, and cache invalidation."""

from __future__ import annotations

import itertools
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.core import ConfigHashRegistry
from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest, RouteEligibilityReport
from recycled_resin_ab.resin_ortho_grid import ResinOrthoGridService


def _load_policy() -> dict:
    path = Path(__file__).resolve().parents[1] / "configs" / "ortho_policy.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _make_request(polymer: str = "rPP") -> BuyerPelletRequest:
    return BuyerPelletRequest(
        request_id="REQ-GRID-1",
        buyer_id="BUYER-GRID-42",
        polymer_family=polymer,
        polymer_grade="rPP-INJ-20",
        target_mfi=20.0,
        mfi_tolerance=2.0,
        max_ash_pct=5.0,
        request_ts_raw="2026-12-05T00:00:00Z",
        request_ts_utc=datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc),
    )


class TestResinOrthoGrid(unittest.TestCase):
    def test_priority_arbitration_order_invariant(self) -> None:
        base_exps = [
            {
                "experiment_id": "EXP-ORTHO-1",
                "layer_id": "layer_recall_blend",
                "layer_type": "orthogonal_layer",
                "slot_start": 0,
                "slot_end": 1000,
                "variants": [{"variant_id": "v_ortho", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
            {
                "experiment_id": "EXP-EXCL-2",
                "layer_id": "layer_mfi_rerank",
                "layer_type": "exclusive_domain",
                "slot_start": 0,
                "slot_end": 1000,
                "variants": [{"variant_id": "v_excl", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
            {
                "experiment_id": "EXP-HOLD-3",
                "layer_id": "layer_holdback",
                "layer_type": "safety_holdback",
                "slot_start": 0,
                "slot_end": 1000,
                "variants": [{"variant_id": "v_hold", "weight": 1.0, "is_control": True}],
                "status": "ACTIVE",
            },
        ]
        req = _make_request()
        elig = RouteEligibilityReport(
            request_id=req.request_id,
            buyer_id=req.buyer_id,
            eligible=True,
            reason_code="ELIGIBLE",
            polymer_family="rPP",
            request_ts_utc="2026-12-05T00:00:00Z",
            bucket_by_layer={
                "layer_recall_blend": 120,
                "layer_mfi_rerank": 240,
                "layer_holdback": 15,
            },
            active_experiments=["EXP-ORTHO-1", "EXP-EXCL-2", "EXP-HOLD-3"],
        )
        observed_winners = set()
        observed_conflicts = set()
        for perm in itertools.permutations(base_exps):
            svc = ResinOrthoGridService(_load_policy())
            decision = svc.arbitrate(req, elig, list(perm), config_hash="hash-perm")
            observed_winners.add(decision.winning_assignment.experiment_id if decision.winning_assignment else None)
            observed_conflicts.add(len(decision.conflicts))
            self.assertEqual(decision.decision_status, "HOLDBACK_PREEMPTED")
        self.assertEqual(observed_winners, {"EXP-HOLD-3"})
        self.assertEqual(observed_conflicts, {2})

    def test_exclusive_domain_suppresses_orthogonal_layers_with_conflicts(self) -> None:
        svc = ResinOrthoGridService(_load_policy())
        exps = [
            {
                "experiment_id": "EXP-EXCL",
                "layer_id": "layer_mfi_rerank",
                "layer_type": "exclusive_domain",
                "slot_start": 0,
                "slot_end": 500,
                "variants": [{"variant_id": "mfi_treat", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
            {
                "experiment_id": "EXP-ORTHO",
                "layer_id": "layer_recall_blend",
                "layer_type": "orthogonal_layer",
                "slot_start": 0,
                "slot_end": 1000,
                "variants": [{"variant_id": "recall_treat", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
        ]
        req = _make_request()
        elig = RouteEligibilityReport(
            request_id=req.request_id,
            buyer_id=req.buyer_id,
            eligible=True,
            reason_code="ELIGIBLE",
            polymer_family="rPP",
            request_ts_utc="2026-12-05T00:00:00Z",
            bucket_by_layer={"layer_mfi_rerank": 100, "layer_recall_blend": 100},
            active_experiments=["EXP-EXCL", "EXP-ORTHO"],
        )
        dec = svc.arbitrate(req, elig, exps, config_hash="hash-excl")
        self.assertEqual(dec.decision_status, "EXCLUSIVE_ASSIGNED")
        self.assertEqual(dec.winning_assignment.experiment_id, "EXP-EXCL")
        self.assertEqual(len(dec.conflicts), 1)
        self.assertEqual(dec.conflicts[0].conflict_reason, "EXCLUSIVE_DOMAIN_MUTEX")

    def test_multiple_orthogonal_layers_coexist_independently(self) -> None:
        svc = ResinOrthoGridService(_load_policy())
        exps = [
            {
                "experiment_id": "EXP-RECALL",
                "layer_id": "layer_recall_blend",
                "layer_type": "orthogonal_layer",
                "slot_start": 0,
                "slot_end": 1000,
                "variants": [{"variant_id": "r1", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
            {
                "experiment_id": "EXP-ASH",
                "layer_id": "layer_ash_penalty",
                "layer_type": "orthogonal_layer",
                "slot_start": 0,
                "slot_end": 1000,
                "variants": [{"variant_id": "a1", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
        ]
        req = _make_request()
        elig = RouteEligibilityReport(
            request_id=req.request_id,
            buyer_id=req.buyer_id,
            eligible=True,
            reason_code="ELIGIBLE",
            polymer_family="rPP",
            request_ts_utc="2026-12-05T00:00:00Z",
            bucket_by_layer={"layer_recall_blend": 50, "layer_ash_penalty": 700},
            active_experiments=["EXP-RECALL", "EXP-ASH"],
        )
        dec = svc.arbitrate(req, elig, exps, config_hash="hash-ortho")
        self.assertEqual(dec.decision_status, "ORTHOGONAL_MULTI_LAYER")
        self.assertEqual(len(dec.orthogonal_assignments), 2)
        self.assertEqual(dec.conflicts, [])

    def test_hamilton_largest_remainder_slot_conservation(self) -> None:
        svc = ResinOrthoGridService(_load_policy())
        exps = [
            {
                "experiment_id": "EXP-PRIME-SLOTS",
                "layer_id": "layer_recall_blend",
                "layer_type": "orthogonal_layer",
                "slot_start": 10,
                "slot_end": 123,  # Prime span = 113
                "variants": [
                    {"variant_id": "v1", "weight": 0.333, "is_control": True},
                    {"variant_id": "v2", "weight": 0.333, "is_control": False},
                    {"variant_id": "v3", "weight": 0.334, "is_control": False},
                ],
                "status": "ACTIVE",
            }
        ]
        snap = svc.compile_grid("hash-prime", exps)
        allocs = snap.experiment_allocations["EXP-PRIME-SLOTS"]
        total_width = sum(a.slot_end - a.slot_start for a in allocs)
        self.assertEqual(total_width, 113)
        self.assertEqual(allocs[0].slot_start, 10)
        self.assertEqual(allocs[-1].slot_end, 123)

    def test_same_layer_collision_emits_conflict_report(self) -> None:
        svc = ResinOrthoGridService(_load_policy())
        exps = [
            {
                "experiment_id": "EXP-DUP-A",
                "layer_id": "layer_recall_blend",
                "layer_type": "orthogonal_layer",
                "slot_start": 0,
                "slot_end": 500,
                "variants": [{"variant_id": "va", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
            {
                "experiment_id": "EXP-DUP-B",
                "layer_id": "layer_recall_blend",
                "layer_type": "orthogonal_layer",
                "slot_start": 0,
                "slot_end": 500,
                "variants": [{"variant_id": "vb", "weight": 1.0, "is_control": False}],
                "status": "ACTIVE",
            },
        ]
        req = _make_request()
        elig = RouteEligibilityReport(
            request_id=req.request_id,
            buyer_id=req.buyer_id,
            eligible=True,
            reason_code="ELIGIBLE",
            polymer_family="rPP",
            request_ts_utc="2026-12-05T00:00:00Z",
            bucket_by_layer={"layer_recall_blend": 120},
            active_experiments=["EXP-DUP-B", "EXP-DUP-A"],
        )
        dec = svc.arbitrate(req, elig, exps, config_hash="hash-dup")
        self.assertEqual(dec.winning_assignment.experiment_id, "EXP-DUP-A")
        self.assertEqual(len(dec.conflicts), 1)
        self.assertEqual(dec.conflicts[0].conflict_reason, "SAME_LAYER_SLOT_COLLISION")

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        registry = ConfigHashRegistry("h1")
        svc = ResinOrthoGridService(_load_policy(), registry=registry)
        exps = [
            {
                "experiment_id": "EXP-C",
                "layer_id": "layer_recall_blend",
                "layer_type": "orthogonal_layer",
                "slot_start": 0,
                "slot_end": 100,
                "variants": [{"variant_id": "vc", "weight": 1.0, "is_control": True}],
            }
        ]
        s1 = svc.compile_grid("h1", exps)
        s2 = svc.compile_grid("h1", exps)
        self.assertFalse(s1.from_cache)
        self.assertTrue(s2.from_cache)
        registry.propagate("h2", version=2, trigger="publish")
        self.assertEqual(svc.invalidation_count, 1)
        s3 = svc.compile_grid("h1", exps)
        self.assertFalse(s3.from_cache)


if __name__ == "__main__":
    unittest.main()
