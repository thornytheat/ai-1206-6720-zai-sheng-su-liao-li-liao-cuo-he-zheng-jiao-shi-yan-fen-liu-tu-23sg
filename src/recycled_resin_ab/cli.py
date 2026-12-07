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
        self.policy_config = load_json_config(pol_path)
        self.guard_config = load_json_config(grd_path)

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
                "resin_ab_ledger": [],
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

    def run_demo(self) -> dict[str, Any]:
        root = resolve_project_root()
        requests_data = load_json_config(root / "sample_data" / "buyer_pellet_requests.json")
        telemetry_data = load_json_config(root / "sample_data" / "mfi_return_telemetry.json")
        self.ensure_default_flights(DEFAULT_NAMESPACE)
        routed = [self.route_buyer_request(req) for req in requests_data.get("normal_requests", [])]
        guard = self.evaluate_guard(telemetry_data["healthy_window"])
        ledger = self.ledger_service.query_ledger(limit=20).to_dict()
        return {
            "mode": "demo",
            "routed_count": len(routed),
            "verdicts": [r["verdict"] for r in routed],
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
