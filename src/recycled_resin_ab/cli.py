"""CLI entrypoint and shared pipeline runtime for recycled_resin_ab."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from recycled_resin_ab.core import (
    ConfigHashRegistry,
    ResinDomainError,
    ResinWalStore,
    ValidationError,
)
from recycled_resin_ab.pellet_req_route import PelletRequestRouteService
from recycled_resin_ab.reject_breaker import RejectBreakerService
from recycled_resin_ab.resin_ab_ledger import ResinAbLedgerService
from recycled_resin_ab.resin_exp_vault import ResinExpVaultService
from recycled_resin_ab.resin_order_feedback import ResinOrderFeedbackService
from recycled_resin_ab.resin_ortho_grid import ResinOrthoGridService
from recycled_resin_ab.resin_srm_stat import ResinSrmStatService
from recycled_resin_ab.resin_uplift_cal import ResinUpliftCalService

DEFAULT_NAMESPACE = "recycled_resin_ab_q4"


def resolve_project_root() -> Path:
    """Resolve repository root directory relative to this source file."""
    return Path(__file__).resolve().parents[2]


def load_json_config(path_value: str | Path) -> dict[str, Any]:
    path = Path(path_value)
    if not path.is_absolute():
        candidate = resolve_project_root() / path
        if candidate.is_file():
            path = candidate
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


class ResinPipelineRuntime:
    """Coordinates the seven independent subpackages through their public service facades."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        guard_path: str | Path | None = None,
    ) -> None:
        root = resolve_project_root()
        pol_path = policy_path or os.environ.get("RRA_POLICY_PATH") or (root / "configs" / "ortho_policy.json")
        grd_path = guard_path or os.environ.get("RRA_GUARD_PATH") or (root / "configs" / "guard_thresholds.json")
        fb_path = os.environ.get("RRA_FEEDBACK_POLICY_PATH") or (root / "configs" / "order_feedback_policy.json")
        self.policy_config = load_json_config(pol_path)
        self.guard_config = load_json_config(grd_path)
        try:
            self.feedback_policy = load_json_config(fb_path) if Path(fb_path).is_file() else {}
        except (OSError, json.JSONDecodeError):
            self.feedback_policy = {}

        self.store = ResinWalStore(db_path=db_path)
        self.registry = ConfigHashRegistry(initial_hash="bootstrap-0000")
        self.registry.register_stage_edges(
            {
                "pellet_req_route": ["resin_ortho_grid", "resin_uplift_cal"],
                "resin_ortho_grid": ["resin_ab_ledger"],
                "resin_uplift_cal": ["resin_ab_ledger"],
                "resin_srm_stat": ["reject_breaker"],
                "reject_breaker": ["resin_ab_ledger"],
                "resin_exp_vault": ["resin_ortho_grid", "reject_breaker", "resin_ab_ledger"],
                "resin_ab_ledger": ["resin_order_feedback"],
                "resin_order_feedback": [],
            }
        )

        self.route_service = PelletRequestRouteService(self.policy_config)
        self.grid_service = ResinOrthoGridService(self.policy_config, registry=self.registry)
        self.srm_service = ResinSrmStatService(self.guard_config)
        self.breaker_service = RejectBreakerService(self.guard_config, registry=self.registry)
        self.uplift_service = ResinUpliftCalService(self.guard_config)
        self.vault_service = ResinExpVaultService(
            store=self.store,
            registry=self.registry,
            policy_config=self.policy_config,
            guard_config=self.guard_config,
        )
        self.ledger_service = ResinAbLedgerService(store=self.store, registry=self.registry)
        self.order_feedback_service = ResinOrderFeedbackService(
            store=self.store,
            policy=self.feedback_policy,
            registry=self.registry,
        )
        # Vocabulary aliases sharing the exact same service instance.
        self.order_callback_service = self.order_feedback_service
        self.gain_evaluation_service = self.order_feedback_service

    def ensure_default_flights(self, namespace: str = DEFAULT_NAMESPACE) -> dict[str, Any]:
        snap = self.vault_service.get_active_snapshot(namespace)
        if snap is not None:
            return snap
        flights_path = resolve_project_root() / "sample_data" / "pellet_experiment_flights.json"
        if flights_path.is_file():
            data = load_json_config(flights_path)
            experiments = list(data.get("experiments", []))
        else:
            experiments = []
        if experiments:
            self.vault_service.publish(
                namespace=namespace,
                experiments=experiments,
                expected_version=0,
            )
            snap = self.vault_service.get_active_snapshot(namespace)
            if snap is not None:
                return snap
        return {
            "namespace": namespace,
            "version": 0,
            "config_hash": self.registry.current_hash,
            "payload": {"experiments": []},
        }

    def route_buyer_request(
        self,
        raw_request: dict[str, Any],
        namespace: str = DEFAULT_NAMESPACE,
    ) -> dict[str, Any]:
        snap = self.ensure_default_flights(namespace)
        experiments = list(snap["payload"].get("experiments", []))
        config_hash = str(snap["config_hash"])
        req, eligibility = self.route_service.evaluate_request(raw_request, experiments)
        calibration = self.uplift_service.calibrate_request(req)
        arbitration = self.grid_service.arbitrate(
            request=req,
            eligibility=eligibility,
            experiments=experiments,
            config_hash=config_hash,
        )
        verdict = self.ledger_service.record_verdict(
            request=req,
            eligibility=eligibility,
            arbitration=arbitration,
            calibration=calibration,
        )
        return {
            "verdict": verdict.to_dict(),
            "eligibility": eligibility.to_dict(),
            "arbitration": arbitration.to_dict(),
            "calibration": calibration.to_dict(),
        }

    def evaluate_guard(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("MALFORMED_PAYLOAD", "Guard payload must be a JSON object.")
        experiment_id = str(payload.get("experiment_id", "")).strip()
        if not experiment_id:
            raise ValidationError("MISSING_EXPERIMENT_ID", "experiment_id is required.")
        observed_counts = payload.get("observed_counts")
        expected_weights = payload.get("expected_weights")
        mfi_return_rates = payload.get("mfi_return_rates")
        if not isinstance(observed_counts, list) or not isinstance(expected_weights, list):
            raise ValidationError("INVALID_SRM_INPUT", "observed_counts and expected_weights must be lists.")
        if not isinstance(mfi_return_rates, list):
            raise ValidationError("INVALID_RETURN_SERIES", "mfi_return_rates must be a list of floats.")
        if "current_return_rate" not in payload:
            raise ValidationError("MISSING_RETURN_RATE", "current_return_rate is required.")

        namespace = str(payload.get("namespace", DEFAULT_NAMESPACE))
        snap = self.ensure_default_flights(namespace)
        config_hash = str(snap["config_hash"])
        ns_version = int(snap["version"])
        auto_rollback = bool(payload.get("auto_rollback", True))
        fallback_arm = str(payload.get("fallback_arm", "control"))

        stat_report = self.srm_service.evaluate_window(
            experiment_id=experiment_id,
            observed_counts=[int(x) for x in observed_counts],
            expected_weights=[float(x) for x in expected_weights],
            mfi_return_rates=[float(x) for x in mfi_return_rates],
            current_return_rate=float(payload["current_return_rate"]),
        )
        breaker_eval = self.breaker_service.evaluate(
            stat_report=stat_report,
            config_hash=config_hash,
            namespace=namespace,
            namespace_version=ns_version,
            fallback_arm=fallback_arm,
        )
        self.store.upsert_breaker_state(
            self.breaker_service.get_state(experiment_id, config_hash).to_dict()
        )
        rollback_result: dict[str, Any] | None = None
        if breaker_eval.tripped and auto_rollback:
            exp_ids = {str(e.get("experiment_id")) for e in snap["payload"].get("experiments", [])}
            if experiment_id in exp_ids:
                rb = self.vault_service.rollback_experiment(
                    namespace=namespace,
                    experiment_id=experiment_id,
                    trigger_reason="+".join(breaker_eval.trigger_reasons) or "GUARD_TRIP",
                    expected_version=ns_version,
                    fallback_arm=fallback_arm,
                    metrics={
                        "p_value": stat_report.srm.p_value,
                        "chi_square": stat_report.srm.chi_square,
                        "current_return_rate": stat_report.welford.current_value,
                        "welford_z_score": stat_report.welford.z_score,
                    },
                )
                rollback_result = rb.to_dict()
            elif breaker_eval.voucher is not None:
                self.ledger_service.record_voucher(breaker_eval.voucher)

        return {
            "statistics": stat_report.to_dict(),
            "breaker": breaker_eval.to_dict(),
            "rollback": rollback_result,
            "active_config_hash": self.registry.current_hash,
        }

    def publish_namespace(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("MALFORMED_PAYLOAD", "Publish payload must be a JSON object.")
        namespace = str(payload.get("namespace", DEFAULT_NAMESPACE)).strip()
        experiments = payload.get("experiments")
        if not namespace or not isinstance(experiments, list):
            raise ValidationError("INVALID_PUBLISH_PAYLOAD", "namespace and experiments list are required.")
        if "expected_version" not in payload:
            raise ValidationError("MISSING_EXPECTED_VERSION", "expected_version is required for optimistic locking.")
        result = self.vault_service.publish(
            namespace=namespace,
            experiments=experiments,
            expected_version=int(payload["expected_version"]),
            effective_start_utc=str(payload.get("effective_start_utc", "2026-11-01T00:00:00Z")),
            effective_end_utc=str(payload.get("effective_end_utc", "2026-12-31T00:00:00Z")),
            reject_on_overlap=bool(payload.get("reject_on_overlap", False)),
        )
        return result.to_dict()

    def rollback_namespace(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("MALFORMED_PAYLOAD", "Rollback payload must be a JSON object.")
        namespace = str(payload.get("namespace", DEFAULT_NAMESPACE)).strip()
        experiment_id = str(payload.get("experiment_id", "")).strip()
        if not namespace or not experiment_id:
            raise ValidationError("INVALID_ROLLBACK_PAYLOAD", "namespace and experiment_id are required.")
        expected_version = payload.get("expected_version")
        result = self.vault_service.rollback_experiment(
            namespace=namespace,
            experiment_id=experiment_id,
            trigger_reason=str(payload.get("trigger_reason", "MANUAL_ROLLBACK")),
            expected_version=int(expected_version) if expected_version is not None else None,
            fallback_arm=str(payload.get("fallback_arm", "control")),
            metrics=payload.get("metrics") if isinstance(payload.get("metrics"), dict) else None,
        )
        return result.to_dict()

    # ------------------------------------------------------------------ #
    # Real-order callback -> gated gain evaluation (resin_order_feedback)
    # ------------------------------------------------------------------ #
    def ingest_order_callback(self, raw: dict[str, Any]) -> dict[str, Any]:
        self.ensure_default_flights(DEFAULT_NAMESPACE)
        return self.order_feedback_service.ingest_callback(raw).to_dict()

    def withdraw_order_record(self, raw: dict[str, Any]) -> dict[str, Any]:
        return self.order_feedback_service.withdraw_record(raw).to_dict()

    def evaluate_order_gain(self, raw: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(raw or {})
        payload.setdefault("namespace", DEFAULT_NAMESPACE)
        self.ensure_default_flights(payload["namespace"])
        return self.order_feedback_service.evaluate_gain(payload).to_dict()

    def query_verdict_samples(self, verdict_id: str) -> dict[str, Any]:
        return self.order_feedback_service.query_verdict_samples(verdict_id).to_dict()

    def query_order_samples(self, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        params = params or {}
        return self.order_feedback_service.list_samples(
            verdict_id=params.get("verdict_id"),
            order_id=params.get("order_id"),
            experiment_id=params.get("experiment_id"),
            status=params.get("status"),
            config_hash=params.get("config_hash"),
            limit=int(params.get("limit", 200)),
        )

    def run_feedback_demo(self) -> dict[str, Any]:
        """Deterministic walkthrough of callback gating, idempotency, pinning, withdrawal."""
        ctrl_buyers = ["BUYER-GAIN-002", "BUYER-GAIN-005"]
        treat_buyers = ["BUYER-GAIN-003", "BUYER-GAIN-009"]

        def route(buyer: str, tag: str) -> dict[str, Any]:
            return self.route_buyer_request(
                {
                    "request_id": f"REQ-FB-DEMO-{tag}",
                    "buyer_id": buyer,
                    "polymer_family": "rPP",
                    "polymer_grade": "rPP-INJ-20",
                    "target_mfi": 20.0,
                    "mfi_tolerance": 2.0,
                    "max_ash_pct": 5.0,
                    "request_ts": "2026-12-06T01:00:00Z",
                    "raw_logits": [2.4, 1.1, -0.5],
                }
            )["verdict"]

        ctrl = [route(b, f"C{i}") for i, b in enumerate(ctrl_buyers)]
        treat = [route(b, f"T{i}") for i, b in enumerate(treat_buyers)]

        # Experiment-group deal callbacks arrive first.
        for i, verdict in enumerate(treat):
            self.order_feedback_service.ingest_callback(
                {
                    "callback_id": f"CB-FB-DEMO-T{i}",
                    "verdict_id": verdict["verdict_id"],
                    "order_id": f"ORD-FB-DEMO-T{i}",
                    "converted": True,
                    "deal_amount": 1200 + i * 50,
                    "callback_utc": "2026-12-06T02:00:00Z",
                }
            )
        first = self.order_feedback_service.evaluate_gain(
            {"experiment_id": "EXP-MFI-AUTO-002", "namespace": DEFAULT_NAMESPACE}
        ).to_dict()

        # Control callbacks catch up (one deal, one explicit no-deal outcome).
        self.order_feedback_service.ingest_callback(
            {"callback_id": "CB-FB-DEMO-C0", "verdict_id": ctrl[0]["verdict_id"],
             "order_id": "ORD-FB-DEMO-C0", "converted": True, "deal_amount": 980,
             "callback_utc": "2026-12-06T03:00:00Z"}
        )
        self.order_feedback_service.ingest_callback(
            {"callback_id": "CB-FB-DEMO-C1", "verdict_id": ctrl[1]["verdict_id"],
             "order_id": "ORD-FB-DEMO-C1", "converted": False,
             "callback_utc": "2026-12-06T03:05:00Z"}
        )
        released = self.order_feedback_service.evaluate_gain(
            {"experiment_id": "EXP-MFI-AUTO-002", "namespace": DEFAULT_NAMESPACE}
        ).to_dict()

        # Same retry payload is deduped.
        duplicate = self.order_feedback_service.ingest_callback(
            {
                "callback_id": "CB-FB-DEMO-T0",
                "verdict_id": treat[0]["verdict_id"],
                "order_id": "ORD-FB-DEMO-T0",
                "converted": True,
                "deal_amount": 1200,
            }
        ).to_dict()

        # Withdraw the control deal; the next evaluation drops the sample.
        withdrawal = self.order_feedback_service.withdraw_record(
            {"order_id": "ORD-FB-DEMO-C0", "reason": "DEMO_BUYER_CANCELLED"}
        ).to_dict()
        post_withdraw = self.order_feedback_service.evaluate_gain(
            {"experiment_id": "EXP-MFI-AUTO-002", "namespace": DEFAULT_NAMESPACE}
        ).to_dict()
        sample_lookup = self.order_feedback_service.query_verdict_samples(ctrl[0]["verdict_id"]).to_dict()

        return {
            "experiment_id": "EXP-MFI-AUTO-002",
            "exposure_verdicts": {"control": len(ctrl), "treatment": len(treat)},
            "treatment_first_evaluation": {
                "ready": first["ready"],
                "status": first["status"],
                "reason_codes": first["readiness"]["reason_codes"],
                "comparison_released": first["comparison"] is not None,
            },
            "released_evaluation": {
                "ready": released["ready"],
                "status": released["status"],
                "control_rate": released["comparison"]["control_rate"] if released["comparison"] else None,
                "treatment_rate": released["comparison"]["treatment_rate"] if released["comparison"] else None,
                "relative_uplift": released["comparison"]["relative_uplift"] if released["comparison"] else None,
                "direction": released["comparison"]["direction"] if released["comparison"] else None,
                "report_id": released["report_id"],
            },
            "duplicate_retry": {
                "duplicate": duplicate["duplicate"],
                "applied": duplicate["applied"],
                "dedup_reason": duplicate["dedup_reason"],
            },
            "withdrawal": withdrawal,
            "post_withdrawal_evaluation": {
                "ready": post_withdraw["ready"],
                "status": post_withdraw["status"],
                "reason_codes": post_withdraw["readiness"]["reason_codes"],
            },
            "verdict_sample_lookup": {
                "verdict_id": ctrl[0]["verdict_id"],
                "adopted_sample_count": sample_lookup["adopted_sample_count"],
                "withdrawn_sample_count": sample_lookup["withdrawn_sample_count"],
                "pinned_config_hash": sample_lookup["pinned_attribution"]["config_hash"],
            },
        }

    def run_demo(self) -> dict[str, Any]:
        root = resolve_project_root()
        requests_data = load_json_config(root / "sample_data" / "buyer_pellet_requests.json")
        telemetry_data = load_json_config(root / "sample_data" / "mfi_return_telemetry.json")
        self.ensure_default_flights(DEFAULT_NAMESPACE)
        feedback_demo = self.run_feedback_demo()
        routed = [self.route_buyer_request(req) for req in requests_data.get("normal_requests", [])]
        guard = self.evaluate_guard(telemetry_data["healthy_window"])
        ledger = self.ledger_service.query_ledger(limit=20).to_dict()
        return {
            "mode": "demo",
            "routed_count": len(routed),
            "verdicts": [r["verdict"] for r in routed],
            "feedback_demo": feedback_demo,
            "guard": guard,
            "ledger_summary": {
                "verdict_count": ledger["verdict_count"],
                "voucher_count": ledger["voucher_count"],
                "decision_breakdown": ledger["decision_breakdown"],
            },
        }

    def run_degraded(self) -> dict[str, Any]:
        root = resolve_project_root()
        requests_data = load_json_config(root / "sample_data" / "buyer_pellet_requests.json")
        telemetry_data = load_json_config(root / "sample_data" / "mfi_return_telemetry.json")
        self.ensure_default_flights(DEFAULT_NAMESPACE)
        degraded_routed = [self.route_buyer_request(req) for req in requests_data.get("degraded_requests", [])]
        zero_var_guard = self.evaluate_guard(telemetry_data["degraded_zero_variance_and_empty"])
        spike_guard = self.evaluate_guard(telemetry_data["degraded_srm_and_spike"])
        return {
            "mode": "degraded",
            "degraded_verdicts": [r["verdict"] for r in degraded_routed],
            "zero_variance_and_empty_guard": zero_var_guard,
            "srm_spike_breaker_guard": spike_guard,
            "cache_invalidations": {
                "resin_ortho_grid": self.grid_service.invalidation_count,
                "reject_breaker": self.breaker_service.invalidation_count,
                "resin_ab_ledger": self.ledger_service.invalidation_count,
            },
        }

    def close(self) -> None:
        self.store.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recycled-resin-ab",
        description="Recycled plastic pellet orthogonal A/B routing and MFI return-rate breaker CLI.",
    )
    parser.add_argument("--db-path", default=None, help="SQLite WAL file path (defaults to env or :memory:)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end healthy matching & guard scenario")
    sub.add_parser("degraded", help="Run degraded OOD, extreme-logit, zero-variance, and SRM trip scenario")

    p_route = sub.add_parser("route", help="Route a modified-plastic buyer request")
    p_route.add_argument("--request-id", default="REQ-CLI-001")
    p_route.add_argument("--buyer-id", required=True)
    p_route.add_argument("--polymer-family", default="rPP")
    p_route.add_argument("--polymer-grade", default="rPP-INJ-20")
    p_route.add_argument("--target-mfi", type=float, default=20.0)
    p_route.add_argument("--mfi-tolerance", type=float, default=2.0)
    p_route.add_argument("--max-ash-pct", type=float, default=5.0)
    p_route.add_argument("--request-ts", default="2026-12-06T01:00:00Z")
    p_route.add_argument("--logits", default="2.4,1.0,-0.4")
    p_route.add_argument("--namespace", default=DEFAULT_NAMESPACE)

    p_guard = sub.add_parser("guard", help="Evaluate SRM chi-square and Welford MFI return rate")
    p_guard.add_argument("--experiment-id", default="EXP-MFI-AUTO-002")
    p_guard.add_argument("--observed-counts", required=True, help="Comma-separated counts e.g. 500,500")
    p_guard.add_argument("--expected-weights", required=True, help="Comma-separated weights e.g. 0.5,0.5")
    p_guard.add_argument("--mfi-returns", required=True, help="Comma-separated historical return rates")
    p_guard.add_argument("--current-return-rate", type=float, required=True)
    p_guard.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    p_guard.add_argument("--no-auto-rollback", action="store_true")

    p_pub = sub.add_parser("publish", help="Optimistic-locked experiment namespace publish")
    p_pub.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    p_pub.add_argument("--flights-file", required=True)
    p_pub.add_argument("--expected-version", type=int, required=True)
    p_pub.add_argument("--effective-start", default="2026-11-01T00:00:00Z")
    p_pub.add_argument("--effective-end", default="2026-12-31T00:00:00Z")

    p_rb = sub.add_parser("rollback", help="Roll back an experiment and emit rollback voucher")
    p_rb.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    p_rb.add_argument("--experiment-id", required=True)
    p_rb.add_argument("--reason", default="CLI_MANUAL_ROLLBACK")
    p_rb.add_argument("--expected-version", type=int, default=None)
    p_rb.add_argument("--fallback-arm", default="control")

    p_led = sub.add_parser("ledger", help="Inspect archived verdicts/vouchers or export atomic JSON")
    p_led.add_argument("--limit", type=int, default=50)
    p_led.add_argument("--config-hash", default=None)
    p_led.add_argument("--export-path", default=None)

    p_cb = sub.add_parser("callback", help="Ingest an idempotent real-order callback bound to a verdict")
    p_cb.add_argument("--verdict-id", required=True)
    p_cb.add_argument("--order-id", required=True)
    p_cb.add_argument("--callback-id", default=None, help="Retry-stable idempotency key; derived if omitted")
    p_cb.add_argument("--converted", dest="converted", action="store_true", default=True)
    p_cb.add_argument("--no-converted", dest="converted", action="store_false")
    p_cb.add_argument("--amount", type=float, default=0.0)
    p_cb.add_argument("--event-utc", default=None)
    p_cb.add_argument("--callback-utc", default=None)
    p_cb.add_argument("--payload-file", default=None, help="Full JSON callback payload (overrides explicit flags)")

    p_wd = sub.add_parser("withdraw", help="Withdraw a deal record so later evaluations exclude it")
    p_wd.add_argument("--order-id", default=None)
    p_wd.add_argument("--callback-id", default=None)
    p_wd.add_argument("--verdict-id", default=None)
    p_wd.add_argument("--withdrawal-id", default=None)
    p_wd.add_argument("--reason", default="ORDER_RECORD_WITHDRAWN")

    p_gain = sub.add_parser("gain", help="Run the system readiness gate and experiment/control gain evaluation")
    p_gain.add_argument("--experiment-id", default=None)
    p_gain.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    p_gain.add_argument("--config-hash", default=None)
    p_gain.add_argument("--control-variant-id", default=None)
    p_gain.add_argument("--treatment-variant-id", default=None)
    p_gain.add_argument("--min-samples-per-arm", type=int, default=None)
    p_gain.add_argument("--min-total-samples", type=int, default=None)
    p_gain.add_argument("--min-exposures-per-arm", type=int, default=None)
    p_gain.add_argument("--min-deals-per-arm", type=int, default=None)
    p_gain.add_argument("--maturity-seconds", type=int, default=None)
    p_gain.add_argument("--alpha", type=float, default=None)
    p_gain.add_argument("--as-of-utc", default=None)
    p_gain.add_argument("--payload-file", default=None)

    p_smp = sub.add_parser("samples", help="Query adopted callback samples by verdict_id or filters")
    p_smp.add_argument("--verdict-id", default=None)
    p_smp.add_argument("--order-id", default=None)
    p_smp.add_argument("--experiment-id", default=None)
    p_smp.add_argument("--status", default=None)
    p_smp.add_argument("--limit", type=int, default=200)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    runtime = ResinPipelineRuntime(db_path=args.db_path)
    try:
        if args.command == "demo":
            result = runtime.run_demo()
        elif args.command == "degraded":
            result = runtime.run_degraded()
        elif args.command == "route":
            logits = [float(x.strip()) for x in str(args.logits).split(",") if x.strip()]
            result = runtime.route_buyer_request(
                {
                    "request_id": args.request_id,
                    "buyer_id": args.buyer_id,
                    "polymer_family": args.polymer_family,
                    "polymer_grade": args.polymer_grade,
                    "target_mfi": args.target_mfi,
                    "mfi_tolerance": args.mfi_tolerance,
                    "max_ash_pct": args.max_ash_pct,
                    "request_ts": args.request_ts,
                    "raw_logits": logits,
                },
                namespace=args.namespace,
            )
        elif args.command == "guard":
            obs = [int(x.strip()) for x in str(args.observed_counts).split(",") if x.strip()]
            wts = [float(x.strip()) for x in str(args.expected_weights).split(",") if x.strip()]
            rets = [float(x.strip()) for x in str(args.mfi_returns).split(",") if x.strip()]
            result = runtime.evaluate_guard(
                {
                    "experiment_id": args.experiment_id,
                    "observed_counts": obs,
                    "expected_weights": wts,
                    "mfi_return_rates": rets,
                    "current_return_rate": args.current_return_rate,
                    "namespace": args.namespace,
                    "auto_rollback": not args.no_auto_rollback,
                }
            )
        elif args.command == "publish":
            data = load_json_config(args.flights_file)
            result = runtime.publish_namespace(
                {
                    "namespace": args.namespace,
                    "experiments": data.get("experiments", []),
                    "expected_version": args.expected_version,
                    "effective_start_utc": args.effective_start,
                    "effective_end_utc": args.effective_end,
                }
            )
        elif args.command == "rollback":
            result = runtime.rollback_namespace(
                {
                    "namespace": args.namespace,
                    "experiment_id": args.experiment_id,
                    "trigger_reason": args.reason,
                    "expected_version": args.expected_version,
                    "fallback_arm": args.fallback_arm,
                }
            )
        elif args.command == "ledger":
            runtime.ensure_default_flights(DEFAULT_NAMESPACE)
            snap = runtime.ledger_service.query_ledger(
                limit=args.limit,
                config_hash=args.config_hash,
            ).to_dict()
            if args.export_path:
                receipt = runtime.ledger_service.export_json(
                    target_path=args.export_path,
                    limit=args.limit,
                    config_hash=args.config_hash,
                )
                snap["export_receipt"] = receipt.to_dict()
            result = snap
        elif args.command == "callback":
            if args.payload_file:
                payload = load_json_config(args.payload_file)
            else:
                payload = {
                    "verdict_id": args.verdict_id,
                    "order_id": args.order_id,
                    "callback_id": args.callback_id,
                    "converted": args.converted,
                    "deal_amount": args.amount,
                    "event_utc": args.event_utc,
                    "callback_utc": args.callback_utc,
                }
            result = runtime.ingest_order_callback(payload)
        elif args.command == "withdraw":
            result = runtime.withdraw_order_record(
                {
                    "order_id": args.order_id,
                    "callback_id": args.callback_id,
                    "verdict_id": args.verdict_id,
                    "withdrawal_id": args.withdrawal_id,
                    "reason": args.reason,
                }
            )
        elif args.command == "gain":
            if args.payload_file:
                payload = load_json_config(args.payload_file)
            else:
                payload = {
                    "experiment_id": args.experiment_id,
                    "namespace": args.namespace,
                    "config_hash": args.config_hash,
                    "control_variant_id": args.control_variant_id,
                    "treatment_variant_id": args.treatment_variant_id,
                    "as_of_utc": args.as_of_utc,
                }
                for key, value in (
                    ("min_samples_per_arm", args.min_samples_per_arm),
                    ("min_total_samples", args.min_total_samples),
                    ("min_exposures_per_arm", args.min_exposures_per_arm),
                    ("min_deals_per_arm", args.min_deals_per_arm),
                    ("maturity_seconds", args.maturity_seconds),
                    ("alpha", args.alpha),
                ):
                    if value is not None:
                        payload[key] = value
            result = runtime.evaluate_order_gain(payload)
        elif args.command == "samples":
            if args.verdict_id:
                result = runtime.query_verdict_samples(args.verdict_id)
            else:
                result = {
                    "samples": runtime.query_order_samples(
                        {
                            "order_id": args.order_id,
                            "experiment_id": args.experiment_id,
                            "status": args.status,
                            "limit": args.limit,
                        }
                    )
                }
        else:
            raise ValidationError("UNKNOWN_COMMAND", f"Unsupported CLI command: {args.command}")
        print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
        return 0
    except ResinDomainError as exc:
        print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        runtime.close()


if __name__ == "__main__":
    raise SystemExit(main())
