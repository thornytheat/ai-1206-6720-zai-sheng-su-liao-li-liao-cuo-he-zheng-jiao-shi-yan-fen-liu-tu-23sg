"""Tests for resin_order_feedback: gated gain evaluation, verdict sample lookup,
idempotent callback retries, version pinning after rollback, and withdrawal tombstones.
"""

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
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from recycled_resin_ab.core import ConfigHashRegistry, ResinWalStore
from recycled_resin_ab.cli import ResinPipelineRuntime, main as cli_main
from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest, RouteEligibilityReport
from recycled_resin_ab.resin_ab_ledger import ResinAbLedgerService
from recycled_resin_ab.resin_order_feedback import (
    DEFAULT_READINESS_POLICY,
    ResinOrderFeedbackService,
    evaluate_readiness,
    merge_policy,
)
from recycled_resin_ab.resin_ortho_grid.contracts import ArbitrationDecision, LayerAssignment
from recycled_resin_ab.resin_uplift_cal.contracts import UpliftCalibrationResult
from recycled_resin_ab.server import create_server


def _make_verdict_bundle(
    request_id: str,
    config_hash: str,
    experiment_id: str,
    variant_id: str,
    is_control: bool,
    buyer_id: str = "BUYER-FB-TEST-1",
):
    req = BuyerPelletRequest(
        request_id=request_id,
        buyer_id=buyer_id,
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
        buyer_id=buyer_id,
        eligible=True,
        reason_code="ELIGIBLE",
        polymer_family="rPP",
        request_ts_utc="2026-12-06T00:00:00Z",
        bucket_by_layer={"layer_mfi_rerank": 144},
        active_experiments=[experiment_id],
    )
    arb = ArbitrationDecision(
        request_id=request_id,
        buyer_id=buyer_id,
        config_hash=config_hash,
        decision_status="EXCLUSIVE_ASSIGNED",
        winning_assignment=LayerAssignment(
            experiment_id=experiment_id,
            layer_id="layer_mfi_rerank",
            layer_type="exclusive_domain",
            priority_rank=300,
            bucket_id=144,
            variant_id=variant_id,
            is_control=is_control,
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


class TestReadinessGate(unittest.TestCase):
    def _arm(self, variant, role, samples, deals, exposures, **extra):
        arm = {
            "variant_id": variant,
            "arm_role": role,
            "is_control": role == "control",
            "sample_count": samples,
            "deal_count": deals,
            "exposure_count": exposures,
            "mature_exposure_count": exposures,
        }
        arm.update(extra)
        return arm

    def test_no_data_is_not_ready(self) -> None:
        decision = evaluate_readiness([], DEFAULT_READINESS_POLICY)
        self.assertFalse(decision["ready"])
        self.assertEqual(decision["status"], "NO_DATA")
        self.assertIn("MISSING_CONTROL_ARM", decision["reason_codes"])

    def test_treatment_first_without_control_quorum_blocks_release(self) -> None:
        # The exact speed-bias scenario: treatment callbacks arrived first.
        arms = [self._arm("mfi_narrow_band", "treatment", samples=9, deals=9, exposures=10)]
        decision = evaluate_readiness(arms, DEFAULT_READINESS_POLICY)
        self.assertFalse(decision["ready"])
        self.assertEqual(decision["status"], "NOT_READY")
        self.assertIn("MISSING_CONTROL_ARM", decision["reason_codes"])
        codes = {c["code"] for c in decision["criteria"]}
        self.assertIn("BOTH_ARMS_PRESENT", codes)

    def test_quorum_transitions_to_ready(self) -> None:
        policy = merge_policy({"min_samples_per_arm": 2, "min_total_samples": 4,
                               "min_exposures_per_arm": 1, "min_deals_per_arm": 1})
        partial = [
            self._arm("mfi_ctrl", "control", samples=1, deals=1, exposures=3),
            self._arm("mfi_narrow_band", "treatment", samples=5, deals=5, exposures=5),
        ]
        d1 = evaluate_readiness(partial, policy)
        self.assertFalse(d1["ready"])
        self.assertIn("ARM_SAMPLE_QUORUM_NOT_MET", d1["reason_codes"])

        complete = [
            self._arm("mfi_ctrl", "control", samples=2, deals=1, exposures=5),
            self._arm("mfi_narrow_band", "treatment", samples=5, deals=5, exposures=5),
        ]
        d2 = evaluate_readiness(complete, policy)
        self.assertTrue(d2["ready"], d2["reason_codes"])
        self.assertEqual(d2["status"], "READY")
        self.assertEqual(d2["progress"], 1.0)

    def test_balance_cap_and_maturity_criteria(self) -> None:
        policy = merge_policy({"max_arm_sample_ratio": 2.0})
        skew = [
            self._arm("ctrl", "control", samples=1, deals=1, exposures=1),
            self._arm("treat", "treatment", samples=10, deals=10, exposures=10),
        ]
        d = evaluate_readiness(skew, policy)
        self.assertFalse(d["ready"])
        self.assertIn("ARM_SAMPLE_COUNT_IMBALANCE", d["reason_codes"])

        mature_policy = merge_policy({"maturity_seconds": 3600, "min_mature_exposure_ratio": 1.0})
        immature = [
            self._arm("ctrl", "control", samples=2, deals=2, exposures=4, mature_exposure_count=1),
            self._arm("treat", "treatment", samples=2, deals=2, exposures=4, mature_exposure_count=4),
        ]
        dm = evaluate_readiness(immature, mature_policy, as_of_utc="2026-12-07T12:00:00Z")
        self.assertFalse(dm["ready"])
        self.assertIn("CALLBACK_MATURITY_NOT_REACHED", dm["reason_codes"])

        matured = [
            self._arm("ctrl", "control", samples=2, deals=2, exposures=4, mature_exposure_count=4),
            self._arm("treat", "treatment", samples=2, deals=2, exposures=4, mature_exposure_count=4),
        ]
        self.assertTrue(evaluate_readiness(matured, mature_policy)["ready"])


class TestOrderFeedbackService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "feedback.sqlite3")
        self.store = ResinWalStore(self.db_path)
        self.registry = ConfigHashRegistry("hash-v1")
        self.ledger = ResinAbLedgerService(self.store, registry=self.registry)
        self.service = ResinOrderFeedbackService(self.store, policy={
            "min_samples_per_arm": 1,
            "min_total_samples": 2,
            "min_exposures_per_arm": 1,
            "min_deals_per_arm": 1,
        })
        self.hash = "hash-pinned-v1"

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def _record(self, request_id: str, variant: str, is_control: bool, buyer: str = "BUYER-FB-TEST-1"):
        bundle = _make_verdict_bundle(
            request_id, self.hash, "EXP-FB-001", variant, is_control, buyer_id=buyer
        )
        return self.ledger.record_verdict(*bundle)

    def test_callback_pins_attribution_and_sample_lookup(self) -> None:
        verdict = self._record("REQ-FB-1", "fb_ctrl", True)
        receipt = self.service.ingest_callback({
            "callback_id": "CB-FB-1",
            "verdict_id": verdict.verdict_id,
            "order_id": "ORD-FB-1",
            "deal_amount": 1234.5,
            "callback_utc": "2026-12-06T05:00:00Z",
        })
        self.assertTrue(receipt.applied)
        self.assertFalse(receipt.duplicate)
        self.assertEqual(receipt.pinned_attribution["config_hash"], self.hash)
        self.assertEqual(receipt.pinned_attribution["variant_id"], "fb_ctrl")
        self.assertTrue(receipt.pinned_attribution["is_control"])

        bundle = self.service.query_verdict_samples(verdict.verdict_id)
        self.assertEqual(bundle.adopted_sample_count, 1)
        self.assertEqual(bundle.samples[0]["order_id"], "ORD-FB-1")
        self.assertTrue(bundle.samples[0]["included_in_evaluation"])
        data = bundle.to_dict()
        self.assertEqual(len(data["adopted_samples"]), 1)

    def test_duplicate_retry_acts_once(self) -> None:
        verdict = self._record("REQ-FB-DUP", "fb_treat", False, buyer="BUYER-FB-DUP")
        payload = {
            "callback_id": "CB-DUP-1",
            "verdict_id": verdict.verdict_id,
            "order_id": "ORD-DUP-1",
            "converted": True,
            "deal_amount": 500.0,
        }
        first = self.service.ingest_callback(payload)
        second = self.service.ingest_callback(dict(payload))
        self.assertTrue(first.applied)
        self.assertTrue(second.duplicate)
        self.assertFalse(second.applied)
        self.assertEqual(second.dedup_reason, "SAME_CALLBACK_ID_RETRY")
        rows = self.store.list_order_callbacks(verdict_id=verdict.verdict_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.service.duplicate_count, 1)

        # Identical payload without an explicit callback id derives a stable key.
        payload_no_id = {
            "verdict_id": verdict.verdict_id,
            "order_id": "ORD-DUP-2",
            "converted": True,
            "deal_amount": 7.0,
            "event_utc": "2026-12-06T06:00:00Z",
        }
        r1 = self.service.ingest_callback(dict(payload_no_id))
        r2 = self.service.ingest_callback(dict(payload_no_id))
        self.assertTrue(r1.applied)
        self.assertTrue(r2.duplicate)
        self.assertEqual(len(self.store.list_order_callbacks(order_id="ORD-DUP-2")), 1)

    def test_unknown_verdict_and_missing_fields_raise_structured_errors(self) -> None:
        with self.assertRaises(Exception) as ctx:
            self.service.ingest_callback({"callback_id": "X", "verdict_id": "VRD-MISSING", "order_id": "O"})
        self.assertEqual(ctx.exception.code, "VERDICT_NOT_FOUND")
        with self.assertRaises(Exception) as ctx2:
            self.service.ingest_callback({"verdict_id": "v", "order_id": "o"})  # no verdict exists anyway
        self.assertEqual(ctx2.exception.code, "VERDICT_NOT_FOUND")
        verdict = self._record("REQ-FB-BAD", "fb_ctrl", True)
        with self.assertRaises(Exception) as ctx3:
            self.service.ingest_callback({"verdict_id": verdict.verdict_id})  # missing order_id
        self.assertEqual(ctx3.exception.code, "MISSING_ORDER_ID")

    def test_gain_evaluation_uplift_and_withdrawal_exclusion(self) -> None:
        c1 = self._record("REQ-G-C1", "fb_ctrl", True, buyer="BUYER-G-C1")
        c2 = self._record("REQ-G-C2", "fb_ctrl", True, buyer="BUYER-G-C2")
        t1 = self._record("REQ-G-T1", "fb_treat", False, buyer="BUYER-G-T1")
        t2 = self._record("REQ-G-T2", "fb_treat", False, buyer="BUYER-G-T2")

        # Control: one deal + one explicit no-deal sample -> deal rate 1/2.
        self.service.ingest_callback({"callback_id": "CB-G-C1", "verdict_id": c1.verdict_id,
                                      "order_id": "ORD-G-C1", "converted": True, "deal_amount": 1000})
        self.service.ingest_callback({"callback_id": "CB-G-C2", "verdict_id": c2.verdict_id,
                                      "order_id": "ORD-G-C2", "converted": False})
        # Treatment: both verdicts produce deals -> rate 2/2.
        self.service.ingest_callback({"callback_id": "CB-G-T1", "verdict_id": t1.verdict_id,
                                      "order_id": "ORD-G-T1", "converted": True, "deal_amount": 1300})
        self.service.ingest_callback({"callback_id": "CB-G-T2", "verdict_id": t2.verdict_id,
                                      "order_id": "ORD-G-T2", "converted": True, "deal_amount": 1400})

        report = self.service.evaluate_gain({"experiment_id": "EXP-FB-001"})
        self.assertTrue(report.ready, report.readiness["reason_codes"])
        self.assertIsNotNone(report.comparison)
        comp = report.comparison
        self.assertEqual(comp["control_rate"], 0.5)
        self.assertEqual(comp["treatment_rate"], 1.0)
        self.assertEqual(comp["relative_uplift"], 1.0)
        self.assertEqual(comp["uplift"], comp["absolute_uplift"])
        arm_by_variant = {a["variant_id"]: a for a in report.arms}
        self.assertEqual(arm_by_variant["fb_ctrl"]["sample_count"], 2)
        self.assertEqual(arm_by_variant["fb_ctrl"]["deal_count"], 1)

        # Withdraw the control deal record -> later evaluations exclude it.
        wd = self.service.withdraw_record({"order_id": "ORD-G-C1", "reason": "REFUNDED"})
        self.assertEqual(wd.withdrawn_count, 1)
        self.assertEqual(wd.callback_ids, ["CB-G-C1"])
        wd_retry = self.service.withdraw_record({"order_id": "ORD-G-C1"})
        self.assertTrue(wd_retry.duplicate)
        self.assertEqual(wd_retry.withdrawn_count, 1)

        bundle = self.service.query_verdict_samples(c1.verdict_id)
        self.assertEqual(bundle.withdrawn_sample_count, 1)
        self.assertEqual(bundle.adopted_sample_count, 0)
        self.assertEqual(bundle.samples[0]["status"], "WITHDRAWN")

        # Default strict deal quorum now blocks release because control has 0 deals.
        blocked = self.service.evaluate_gain({"experiment_id": "EXP-FB-001"})
        self.assertFalse(blocked.ready)
        self.assertIsNone(blocked.comparison)
        ctrl_after = next(a for a in blocked.arms if a["variant_id"] == "fb_ctrl")
        self.assertEqual(ctrl_after["deal_count"], 0)
        self.assertEqual(ctrl_after["withdrawn_count"], 1)
        self.assertEqual(ctrl_after["sample_count"], 1)  # the no-deal callback stays adopted

        # Relaxed quorum recomputes with the tombstoned sample excluded: control rate 0/2.
        recomputed = self.service.evaluate_gain({
            "experiment_id": "EXP-FB-001",
            "min_deals_per_arm": 0,
            "min_samples_per_arm": 1,
        })
        self.assertTrue(recomputed.ready)
        self.assertEqual(recomputed.comparison["control_stats"]["deal_count"], 0)
        self.assertEqual(recomputed.comparison["control_rate"], 0.0)

    def test_withdraw_by_callback_id_and_missing_target(self) -> None:
        verdict = self._record("REQ-FB-W", "fb_treat", False, buyer="BUYER-FB-W")
        self.service.ingest_callback({"callback_id": "CB-W-1", "verdict_id": verdict.verdict_id,
                                      "order_id": "ORD-W-1"})
        receipt = self.service.withdraw_record({"callback_id": "CB-W-1"})
        self.assertEqual(receipt.withdrawn_count, 1)
        self.assertEqual(self.service.list_samples(status="WITHDRAWN")[0]["callback_id"], "CB-W-1")
        with self.assertRaises(Exception) as ctx:
            self.service.withdraw_record({"order_id": "ORD-DOES-NOT-EXIST"})
        self.assertEqual(ctx.exception.code, "WITHDRAW_TARGET_NOT_FOUND")

    def test_empty_scope_returns_explicit_no_data_decision(self) -> None:
        report = self.service.evaluate_gain({})
        self.assertFalse(report.ready)
        self.assertEqual(report.status, "NO_DATA")
        self.assertIsNone(report.comparison)
        self.assertEqual(report.readiness["status"], "NO_DATA")
        # The decision is persisted as an auditable report.
        latest = self.service.latest_report()
        self.assertEqual(latest["report_id"], report.report_id)

    def test_callback_encoded_as_withdrawal_event_routes_to_tombstone(self) -> None:
        verdict = self._record("REQ-FB-EVT", "fb_treat", False, buyer="BUYER-FB-EVT")
        self.service.ingest_callback({"callback_id": "CB-E-1", "verdict_id": verdict.verdict_id,
                                      "order_id": "ORD-E-1"})
        result = self.service.ingest_callback({
            "event_type": "WITHDRAW",
            "order_id": "ORD-E-1",
            "withdrawal_id": "WDR-EVT-1",
        })
        self.assertEqual(result.withdrawn_count, 1)
        self.assertEqual(self.service.list_samples(verdict_id=verdict.verdict_id)[0]["status"], "WITHDRAWN")


class TestRollbackVersionPinning(unittest.TestCase):
    """Full runtime flow: late callbacks after rollback stay on the exposed version."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "pin.sqlite3")
        self.rt = ResinPipelineRuntime(db_path=self.db_path)
        self.snap = self.rt.ensure_default_flights()
        self.h1 = self.snap["config_hash"]

    def tearDown(self) -> None:
        self.rt.close()
        self.tmpdir.cleanup()

    def _route(self, buyer: str, request_id: str) -> dict:
        result = self.rt.route_buyer_request({
            "request_id": request_id,
            "buyer_id": buyer,
            "polymer_family": "rPP",
            "polymer_grade": "rPP-INJ-20",
            "target_mfi": 20.0,
            "mfi_tolerance": 2.0,
            "max_ash_pct": 5.0,
            "request_ts": "2026-12-06T01:00:00Z",
            "raw_logits": [2.4, 1.1, -0.5],
        })
        return result["verdict"]

    def test_late_callback_after_rollback_pinned_to_original_version(self) -> None:
        h1 = self.h1
        ctrl = [self._route("BUYER-GAIN-002", "REQ-PIN-C1"),
                self._route("BUYER-GAIN-005", "REQ-PIN-C2")]
        treat_early = [self._route("BUYER-GAIN-003", "REQ-PIN-T1"),
                       self._route("BUYER-GAIN-009", "REQ-PIN-T2")]

        # Treatment callbacks arrive first -> system withholds the result.
        for i, v in enumerate(treat_early):
            self.rt.ingest_order_callback({
                "callback_id": f"CB-PIN-T{i}", "verdict_id": v["verdict_id"],
                "order_id": f"ORD-PIN-T{i}", "deal_amount": 1200})
        early = self.rt.evaluate_order_gain({"experiment_id": "EXP-MFI-AUTO-002"})
        self.assertFalse(early["ready"])
        self.assertIsNone(early["comparison"])

        # Control callbacks catch up -> evaluation released.
        for i, v in enumerate(ctrl):
            self.rt.ingest_order_callback({
                "callback_id": f"CB-PIN-C{i}", "verdict_id": v["verdict_id"],
                "order_id": f"ORD-PIN-C{i}", "deal_amount": 900})
        ready = self.rt.evaluate_order_gain({"experiment_id": "EXP-MFI-AUTO-002"})
        self.assertTrue(ready["ready"], ready["readiness"]["reason_codes"])

        # A further treatment verdict is exposed under h1 immediately before rollback.
        late_verdict = self._route("BUYER-GAIN-014", "REQ-PIN-T-LATE")
        self.assertEqual(late_verdict["config_hash"], self.h1)
        self.assertEqual(late_verdict["winning_variant_id"], "mfi_narrow_band")

        rollback = self.rt.rollback_namespace({
            "namespace": "recycled_resin_ab_q4",
            "experiment_id": "EXP-MFI-AUTO-002",
            "trigger_reason": "TEST_ROLLBACK",
            "expected_version": self.snap["version"],
        })
        h2 = rollback["config_hash"]
        self.assertNotEqual(h1, h2)
        self.assertEqual(self.rt.registry.current_hash, h2)

        # The late real-order callback lands AFTER the config rollback.
        receipt = self.rt.ingest_order_callback({
            "callback_id": "CB-PIN-LATE",
            "verdict_id": late_verdict["verdict_id"],
            "order_id": "ORD-PIN-LATE",
            "deal_amount": 1600,
            "callback_utc": "2026-12-09T00:00:00Z",
        })
        attr = receipt["pinned_attribution"]
        self.assertEqual(attr["config_hash"], self.h1)
        self.assertEqual(attr["pinned_namespace_version"], self.snap["version"])
        self.assertEqual(attr["pinned_revision_action"], "PUBLISH")
        self.assertEqual(attr["experiment_id"], "EXP-MFI-AUTO-002")
        self.assertEqual(attr["variant_id"], "mfi_narrow_band")

        # Evaluation keeps the late sample under the original hash only.
        report = self.rt.evaluate_order_gain({"experiment_id": "EXP-MFI-AUTO-002"})
        treat_arm = next(a for a in report["arms"] if a["variant_id"] == "mfi_narrow_band")
        version_hashes = {row["config_hash"] for row in treat_arm["by_config_hash"]}
        self.assertEqual(version_hashes, {self.h1})
        self.assertEqual(treat_arm["sample_count"], 3)

        bundle = self.rt.query_verdict_samples(late_verdict["verdict_id"])
        self.assertEqual(bundle["pinned_attribution"]["config_hash"], self.h1)
        self.assertEqual(bundle["adopted_sample_count"], 1)

        # New routing after rollback no longer assigns the rolled-back experiment.
        after = self._route("BUYER-GAIN-022", "REQ-PIN-AFTER-RB")
        self.assertEqual(after["config_hash"], h2)
        self.assertNotEqual(after["winning_experiment_id"], "EXP-MFI-AUTO-002")


class TestOrderFeedbackHttpAndCli(unittest.TestCase):
    def test_http_endpoints_callback_samples_evaluate_withdraw(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            srv = create_server(host="127.0.0.1", port=0,
                                 db_path=str(Path(tmpdir) / "fb_http.sqlite3"))
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"

            def call(method, path, body=None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(
                    base + path, data=data,
                    headers={"Content-Type": "application/json"}, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            try:
                with urllib.request.urlopen(f"{base}/routes", timeout=5) as resp:
                    catalog = json.loads(resp.read().decode("utf-8"))["routes"]
                self.assertTrue(any(r["path"] == "/api/resin/order/callback" for r in catalog))
                self.assertTrue(any(r["path"] == "/api/resin/order/evaluate" for r in catalog))

                _, routed = call("POST", "/api/resin/route", {
                    "request_id": "REQ-HTTP-FB-TEST", "buyer_id": "BUYER-GAIN-003",
                    "polymer_family": "rPP", "target_mfi": 20.0,
                    "request_ts": "2026-12-06T01:00:00Z", "raw_logits": [2.4, 1.1, -0.5]})
                vid = routed["verdict"]["verdict_id"]

                status, cb = call("POST", "/api/resin/order/callback", {
                    "callback_id": "CB-HTTP-TEST-1", "verdict_id": vid,
                    "order_id": "ORD-HTTP-TEST-1", "deal_amount": 1200})
                self.assertEqual(status, 200)
                self.assertTrue(cb["applied"])
                self.assertEqual(cb["pinned_attribution"]["arm_role"], "treatment")

                _, dup = call("POST", "/api/resin/order/callback", {
                    "callback_id": "CB-HTTP-TEST-1", "verdict_id": vid,
                    "order_id": "ORD-HTTP-TEST-1"})
                self.assertTrue(dup["duplicate"])

                _, ev = call("POST", "/api/resin/order/evaluate",
                             {"experiment_id": "EXP-MFI-AUTO-002"})
                self.assertFalse(ev["ready"])
                self.assertIsNone(ev["comparison"])

                _, samples = call("GET", f"/api/resin/order/samples?verdict_id={vid}")
                self.assertEqual(samples["adopted_sample_count"], 1)

                _, wd = call("POST", "/api/resin/order/withdraw", {"order_id": "ORD-HTTP-TEST-1"})
                self.assertEqual(wd["withdrawn_count"], 1)
                _, after = call("GET", f"/api/resin/order/samples?verdict_id={vid}")
                self.assertEqual(after["adopted_sample_count"], 0)
                self.assertEqual(after["withdrawn_sample_count"], 1)

                status, err = call("POST", "/api/resin/order/callback", {
                    "callback_id": "BAD", "verdict_id": "VRD-NOPE", "order_id": "O"})
                self.assertEqual(status, 400)
                self.assertEqual(err["error_code"], "VERDICT_NOT_FOUND")
            finally:
                srv.shutdown()
                srv.runtime.close()
                srv.server_close()

    def test_cli_samples_and_gain_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli_fb.sqlite3")
            rt = ResinPipelineRuntime(db_path=db_path)
            try:
                rt.ensure_default_flights()
                verdict = rt.route_buyer_request({
                    "request_id": "REQ-CLI-FB", "buyer_id": "BUYER-GAIN-002",
                    "polymer_family": "rPP", "target_mfi": 20.0,
                    "request_ts": "2026-12-06T01:00:00Z", "raw_logits": [2.4, 1.1, -0.5],
                })["verdict"]
                rt.ingest_order_callback({
                    "callback_id": "CB-CLI-1", "verdict_id": verdict["verdict_id"],
                    "order_id": "ORD-CLI-1", "deal_amount": 888})
            finally:
                rt.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(["--db-path", db_path, "samples", "--verdict-id", verdict["verdict_id"]])
            self.assertEqual(code, 0)
            bundle = json.loads(buf.getvalue())
            self.assertEqual(bundle["adopted_sample_count"], 1)
            self.assertEqual(bundle["samples"][0]["order_id"], "ORD-CLI-1")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                code2 = cli_main(["--db-path", db_path, "gain",
                                  "--experiment-id", "EXP-MFI-AUTO-002",
                                  "--min-samples-per-arm", "1",
                                  "--min-total-samples", "1",
                                  "--min-exposures-per-arm", "1",
                                  "--min-deals-per-arm", "1"])
            self.assertEqual(code2, 0)
            report = json.loads(buf2.getvalue())
            # Only the control arm has data in this CLI seed; gate reports not ready but prints JSON.
            self.assertIn(report["status"], {"NOT_READY", "READY"})
            self.assertEqual(report["experiment_id"], "EXP-MFI-AUTO-002")


if __name__ == "__main__":
    unittest.main()
