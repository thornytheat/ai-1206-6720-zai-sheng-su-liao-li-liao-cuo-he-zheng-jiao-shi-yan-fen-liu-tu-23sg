"""Public facade for real-order callback ingestion, withdrawal, and gated gain eval.

The service is the only entry point the CLI/HTTP runtime uses. It deliberately
does **not** register a ``ConfigHashRegistry`` invalidation listener: sample
attribution is pinned to the verdict's exposure config_hash at ingestion and
must survive publish/rollback propagation.
"""

from __future__ import annotations

import hashlib
import threading
from datetime import datetime, timezone
from typing import Any

from recycled_resin_ab.core import ResinWalStore, ValidationError, utc_now_iso

from .contracts import (
    CallbackReceipt,
    GainEvaluationReport,
    VerdictSampleBundle,
    WithdrawalReceipt,
    parse_callback_payload,
    parse_iso_to_dt,
    parse_withdrawal_payload,
    sample_id_for_callback,
)
from .gain_evaluator import evaluate_experiment
from .readiness import merge_policy


class ResinOrderFeedbackService:
    """Ingest idempotent order callbacks, honor withdrawals, and gate uplift release."""

    def __init__(
        self,
        store: ResinWalStore,
        policy: dict[str, Any] | None = None,
        registry: Any | None = None,  # accepted for wiring symmetry; intentionally unused
    ) -> None:
        self.store = store
        self.policy = merge_policy(base=policy)
        self._lock = threading.RLock()
        self.registry = registry
        self.ingest_count = 0
        self.duplicate_count = 0
        self.withdrawal_count = 0
        self.withdrawal_duplicate_count = 0
        self.evaluation_count = 0

    # ------------------------------------------------------------------ #
    # Attribution pinning
    # ------------------------------------------------------------------ #
    def _resolve_attribution(self, verdict: dict[str, Any]) -> dict[str, Any]:
        """Pin the callback to the verdict's original exposure version/arm."""
        exp_id = verdict.get("winning_experiment_id")
        variant_id = verdict.get("winning_variant_id")
        if not exp_id or not variant_id or verdict.get("ood_rejected"):
            raise ValidationError(
                "VERDICT_NOT_ASSIGNED",
                f"Verdict {verdict.get('verdict_id')} has no winning experiment variant; "
                "an order callback can only be bound to an assigned routing verdict.",
                {"verdict_id": verdict.get("verdict_id")},
            )
        config_hash = str(verdict.get("config_hash") or "")
        is_control: bool | None = verdict.get("winning_is_control")
        pinned_version: int | None = None
        pinned_action: str | None = None

        # Authoritative arm role from the exact revision that owned this hash.
        revision = self.store.get_revision_by_config_hash(config_hash) if config_hash else None
        if revision is not None:
            pinned_version = revision.get("version")
            pinned_action = revision.get("action")
            for exp in revision.get("payload", {}).get("experiments", []) or []:
                if str(exp.get("experiment_id")) == str(exp_id):
                    for variant in exp.get("variants", []) or []:
                        if str(variant.get("variant_id")) == str(variant_id):
                            if variant.get("is_control") is not None:
                                is_control = bool(variant["is_control"])
                    break

        if is_control is None:
            for assignment in verdict.get("orthogonal_assignments", []) or []:
                if (
                    str(assignment.get("experiment_id")) == str(exp_id)
                    and str(assignment.get("variant_id")) == str(variant_id)
                    and assignment.get("is_control") is not None
                ):
                    is_control = bool(assignment["is_control"])
                    break

        if is_control is None:
            from .contracts import infer_control_by_variant_name

            is_control = infer_control_by_variant_name(str(variant_id))
        if is_control is None:
            is_control = False

        return {
            "experiment_id": str(exp_id),
            "variant_id": str(variant_id),
            "is_control": bool(is_control),
            "arm_role": "control" if is_control else "treatment",
            "config_hash": config_hash,
            "pinned_namespace_version": pinned_version,
            "pinned_revision_action": pinned_action,
            "buyer_id": verdict.get("buyer_id"),
            "verdict_created_utc": verdict.get("created_utc"),
        }

    def _variant_role_map(self, verdicts: list[dict[str, Any]]) -> dict[tuple[str, str, str], bool]:
        """Build (experiment, config_hash, variant) -> is_control from pinned revisions."""
        role_map: dict[tuple[str, str, str], bool] = {}
        hashes = {str(v.get("config_hash") or "") for v in verdicts if v.get("config_hash")}
        for config_hash in hashes:
            revision = self.store.get_revision_by_config_hash(config_hash)
            if revision is None:
                continue
            for exp in revision.get("payload", {}).get("experiments", []) or []:
                exp_id = str(exp.get("experiment_id") or "")
                for variant in exp.get("variants", []) or []:
                    if variant.get("is_control") is not None:
                        role_map[(exp_id, config_hash, str(variant.get("variant_id") or ""))] = bool(variant["is_control"])
        return role_map

    # ------------------------------------------------------------------ #
    # Callback ingestion (idempotent)
    # ------------------------------------------------------------------ #
    def ingest_callback(self, payload: dict[str, Any]) -> CallbackReceipt | WithdrawalReceipt:
        # Some upstream gateways encode a withdrawal/revocation as a callback
        # event with event_type/action instead of calling the withdraw endpoint.
        action = str(payload.get("event_type") or payload.get("action") or payload.get("type") or "").strip().lower()
        if action in {"withdraw", "withdrawal", "withdraw_record", "revoke", "revoked", "recall", "cancel", "cancelled"}:
            return self.withdraw_record(payload)

        parsed = parse_callback_payload(payload)
        with self._lock:
            verdict = self.store.get_routing_verdict(parsed["verdict_id"])
            if verdict is None:
                raise ValidationError(
                    "VERDICT_NOT_FOUND",
                    f"Routing verdict '{parsed['verdict_id']}' does not exist; callback must reference an archived 裁决单.",
                    {"verdict_id": parsed["verdict_id"]},
                )
            attribution = self._resolve_attribution(verdict)
            now = utc_now_iso()
            callback_id = parsed["callback_id"]
            record = {
                "sample_id": sample_id_for_callback(callback_id),
                "callback_id": callback_id,
                "idempotency_key": callback_id,
                "verdict_id": parsed["verdict_id"],
                "order_id": parsed["order_id"],
                "converted": parsed["converted"],
                "deal_amount": parsed["deal_amount"],
                "event_utc": parsed["event_utc"],
                "callback_utc": parsed["callback_utc"],
                "received_utc": now,
                "status": "ACTIVE",
                "withdrawal_id": None,
                "withdrawn_utc": None,
                "experiment_id": attribution["experiment_id"],
                "variant_id": attribution["variant_id"],
                "is_control": attribution["is_control"],
                "arm_role": attribution["arm_role"],
                "config_hash": attribution["config_hash"],
                "pinned_version": attribution["pinned_namespace_version"],
                "pinned_action": attribution["pinned_revision_action"],
                "buyer_id": attribution["buyer_id"],
                "verdict_created_utc": attribution["verdict_created_utc"],
                "source_payload": parsed["source_payload"],
                "created_utc": now,
            }
            outcome = self.store.insert_order_callback(record)
            if outcome == "duplicate":
                existing = self.store.get_order_callback(callback_id) or record
                self.duplicate_count += 1
                adopted = existing.get("status", "ACTIVE") == "ACTIVE"
                return CallbackReceipt(
                    accepted=True,
                    applied=False,
                    duplicate=True,
                    callback_id=callback_id,
                    sample_id=existing.get("sample_id", record["sample_id"]),
                    verdict_id=parsed["verdict_id"],
                    order_id=existing.get("order_id", parsed["order_id"]),
                    status=existing.get("status", "ACTIVE"),
                    adopted=adopted,
                    pinned_attribution={
                        "experiment_id": existing.get("experiment_id"),
                        "variant_id": existing.get("variant_id"),
                        "is_control": bool(existing.get("is_control")),
                        "arm_role": existing.get("arm_role"),
                        "config_hash": existing.get("config_hash"),
                        "pinned_namespace_version": existing.get("pinned_version"),
                        "pinned_revision_action": existing.get("pinned_action"),
                    },
                    dedup_reason="SAME_CALLBACK_ID_RETRY",
                    message="Identical callback retry was already recorded; it is counted exactly once.",
                    received_utc=existing.get("received_utc", now),
                )

            self.ingest_count += 1
            return CallbackReceipt(
                accepted=True,
                applied=True,
                duplicate=False,
                callback_id=callback_id,
                sample_id=record["sample_id"],
                verdict_id=parsed["verdict_id"],
                order_id=parsed["order_id"],
                status="ACTIVE",
                adopted=True,
                pinned_attribution=attribution,
                dedup_reason=None,
                message="Order callback recorded and pinned to the original exposure version.",
                received_utc=now,
            )

    # Convenience aliases for callers using alternative vocabulary.
    receive_callback = ingest_callback
    record_order_callback = ingest_callback
    handle_order_callback = ingest_callback

    # ------------------------------------------------------------------ #
    # Withdrawal (tombstone; idempotent)
    # ------------------------------------------------------------------ #
    def withdraw_record(self, payload: dict[str, Any]) -> WithdrawalReceipt:
        parsed = parse_withdrawal_payload(payload)
        wid = parsed["withdrawal_id"]
        with self._lock:
            existing_withdrawal = self.store.get_order_withdrawal(wid)
            if existing_withdrawal is not None:
                self.withdrawal_duplicate_count += 1
                return WithdrawalReceipt(
                    withdrawal_id=wid,
                    duplicate=True,
                    target_type=existing_withdrawal.get("target_type", parsed["target_type"]),
                    target_key=existing_withdrawal.get("target_key", parsed["target_key"]),
                    withdrawn_count=int(existing_withdrawal.get("applied_count", 0)),
                    callback_ids=list(existing_withdrawal.get("callback_ids", [])),
                    status="WITHDRAWN",
                    reason=existing_withdrawal.get("reason", parsed["reason"]),
                    received_utc=existing_withdrawal.get("received_utc", parsed["received_utc"]),
                )

            matched = self.store.list_order_callbacks(
                order_id=parsed["order_id"],
                callback_id=parsed["callback_id"],
                verdict_id=parsed["verdict_id"],
            )
            if not matched:
                raise ValidationError(
                    "WITHDRAW_TARGET_NOT_FOUND",
                    "No order callback matches the withdrawal target; nothing to withdraw.",
                    {
                        "target_type": parsed["target_type"],
                        "target_key": parsed["target_key"],
                    },
                )

            updated = self.store.withdraw_order_callbacks(
                withdrawal_id=wid,
                withdrawn_utc=parsed["received_utc"],
                order_id=parsed["order_id"],
                callback_id=parsed["callback_id"],
                verdict_id=parsed["verdict_id"],
            )
            callback_ids = [str(row.get("callback_id")) for row in updated]
            withdrawal_record = {
                "withdrawal_id": wid,
                "target_type": parsed["target_type"],
                "target_key": parsed["target_key"],
                "order_id": parsed["order_id"],
                "callback_id": parsed["callback_id"],
                "verdict_id": parsed["verdict_id"],
                "reason": parsed["reason"],
                "applied_count": len(updated),
                "callback_ids": callback_ids,
                "received_utc": parsed["received_utc"],
                "source_payload": parsed["source_payload"],
            }
            self.store.save_order_withdrawal(withdrawal_record)
            self.withdrawal_count += 1
            return WithdrawalReceipt(
                withdrawal_id=wid,
                duplicate=False,
                target_type=parsed["target_type"],
                target_key=parsed["target_key"],
                withdrawn_count=len(updated),
                callback_ids=callback_ids,
                status="WITHDRAWN",
                reason=parsed["reason"],
                received_utc=parsed["received_utc"],
            )

    withdraw_order = withdraw_record
    withdraw_callback = withdraw_record

    # ------------------------------------------------------------------ #
    # Sample lookup by verdict
    # ------------------------------------------------------------------ #
    def query_verdict_samples(self, verdict_id: str) -> VerdictSampleBundle:
        verdict = self.store.get_routing_verdict(str(verdict_id))
        if verdict is None:
            raise ValidationError(
                "VERDICT_NOT_FOUND",
                f"Routing verdict '{verdict_id}' does not exist.",
                {"verdict_id": verdict_id},
            )
        rows = self.store.list_order_callbacks(verdict_id=str(verdict_id))
        attribution: dict[str, Any] = {}
        try:
            attribution = self._resolve_attribution(verdict)
        except ValidationError:
            attribution = {
                "experiment_id": verdict.get("winning_experiment_id"),
                "variant_id": verdict.get("winning_variant_id"),
                "config_hash": verdict.get("config_hash"),
                "is_control": verdict.get("winning_is_control"),
                "arm_role": None,
            }
        samples: list[dict[str, Any]] = []
        adopted = 0
        withdrawn = 0
        for row in rows:
            sample = dict(row)
            sample["adopted"] = row.get("status", "ACTIVE") == "ACTIVE"
            sample["included_in_evaluation"] = sample["adopted"]
            samples.append(sample)
            if sample["adopted"]:
                adopted += 1
            elif sample.get("status") == "WITHDRAWN":
                withdrawn += 1
        return VerdictSampleBundle(
            verdict_id=str(verdict_id),
            verdict_found=True,
            pinned_attribution=attribution,
            samples=samples,
            adopted_sample_count=adopted,
            withdrawn_sample_count=withdrawn,
        )

    samples_for_verdict = query_verdict_samples
    get_samples_by_verdict = query_verdict_samples

    def list_samples(
        self,
        verdict_id: str | None = None,
        order_id: str | None = None,
        experiment_id: str | None = None,
        status: str | None = None,
        config_hash: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        rows = self.store.list_order_callbacks(
            verdict_id=verdict_id,
            order_id=order_id,
            experiment_id=experiment_id,
            status=status,
            config_hash=config_hash,
            limit=max(1, min(int(limit or 200), 10000)),
        )
        for row in rows:
            row["adopted"] = row.get("status", "ACTIVE") == "ACTIVE"
            row["included_in_evaluation"] = row["adopted"]
        return rows

    # ------------------------------------------------------------------ #
    # Gated gain evaluation
    # ------------------------------------------------------------------ #
    def evaluate_gain(self, payload: dict[str, Any] | None = None) -> GainEvaluationReport:
        payload = payload or {}
        if not isinstance(payload, dict):
            raise ValidationError("MALFORMED_PAYLOAD", "Gain evaluation payload must be a JSON object.")

        policy_overrides = {
            k: v for k, v in payload.items()
            if k in set(self.policy.keys()) and v is not None
        }
        policy = merge_policy(base=self.policy, overrides=policy_overrides)

        requested_experiment = str(payload.get("experiment_id") or "").strip() or None
        namespace = str(payload.get("namespace") or "").strip() or None
        config_hash_filter = str(payload.get("config_hash") or "").strip() or None
        control_variant_id = str(payload.get("control_variant_id") or "").strip() or None
        treatment_variant_id = str(payload.get("treatment_variant_id") or "").strip() or None
        as_of_utc = payload.get("as_of_utc")
        as_of_dt = parse_iso_to_dt(str(as_of_utc)) if as_of_utc else datetime.now(timezone.utc)

        since = parse_iso_to_dt(str(payload["since_utc"])) if payload.get("since_utc") else None
        until = parse_iso_to_dt(str(payload["until_utc"])) if payload.get("until_utc") else None

        with self._lock:
            all_verdicts = self.store.query_all_verdicts()
            all_callbacks = self.store.list_order_callbacks()

            allowed_hashes: set[str] | None = None
            if namespace:
                allowed_hashes = set(self.store.list_config_hashes_for_namespace(namespace))

            def verdict_in_scope(verdict: dict[str, Any]) -> bool:
                if not verdict.get("winning_experiment_id") or not verdict.get("winning_variant_id"):
                    return False
                if allowed_hashes is not None and str(verdict.get("config_hash") or "") not in allowed_hashes:
                    return False
                if config_hash_filter and str(verdict.get("config_hash") or "") != config_hash_filter:
                    return False
                created = parse_iso_to_dt(str(verdict.get("created_utc") or ""))
                if created is not None:
                    if since is not None and created < since:
                        return False
                    if until is not None and created > until:
                        return False
                return True

            scoped_verdicts = [v for v in all_verdicts if verdict_in_scope(v)]

            # Determine which experiments have data in scope.
            experiment_ids = sorted({
                str(v["winning_experiment_id"]) for v in scoped_verdicts
            } | {
                str(c["experiment_id"]) for c in all_callbacks
                if c.get("experiment_id")
                and (allowed_hashes is None or str(c.get("config_hash") or "") in allowed_hashes)
                and (not config_hash_filter or str(c.get("config_hash") or "") == config_hash_filter)
                and (not requested_experiment or str(c.get("experiment_id")) == requested_experiment)
            })
            if requested_experiment:
                experiment_ids = [e for e in experiment_ids if e == requested_experiment]
                if requested_experiment not in experiment_ids:
                    # Still evaluate it so the gate reports NO_DATA explicitly.
                    experiment_ids = [requested_experiment]

            role_map = self._variant_role_map(scoped_verdicts)

            experiment_reports: list[dict[str, Any]] = []
            primary: dict[str, Any] | None = None
            for exp_id in experiment_ids:
                exp_result = evaluate_experiment(
                    experiment_id=exp_id,
                    verdicts=scoped_verdicts,
                    callbacks=all_callbacks,
                    policy=policy,
                    as_of_utc=str(as_of_utc) if as_of_utc else None,
                    as_of_dt=as_of_dt,
                    control_variant_id=control_variant_id if exp_id == requested_experiment else None,
                    treatment_variant_id=treatment_variant_id if exp_id == requested_experiment else None,
                    config_hash_filter=config_hash_filter,
                    role_map=role_map,
                )
                experiment_reports.append(exp_result)
                if requested_experiment == exp_id or (requested_experiment is None and primary is None):
                    primary = exp_result

            now = utc_now_iso()
            if primary is None:
                # No experiments at all: synthesize an explicit NO_DATA decision.
                empty_readiness = _empty_readiness(policy, now)
                primary = {
                    "experiment_id": requested_experiment or "*",
                    "config_hash": config_hash_filter,
                    "ready": False,
                    "status": "NO_DATA",
                    "released": False,
                    "readiness": empty_readiness,
                    "arms": [],
                    "comparisons": [],
                    "comparison": None,
                    "speed_bias_guard": None,
                    "version_breakdown": [],
                    "adopted_sample_ids": [],
                }

            scope_key = ":".join([
                namespace or "*",
                requested_experiment or "*",
                config_hash_filter or "*",
                control_variant_id or "*",
                treatment_variant_id or "*",
            ])
            report_id = "RPT-" + hashlib.sha256(
                f"{now}:{self.evaluation_count}:{scope_key}:{primary.get('status')}:{len(primary.get('arms', []))}".encode("utf-8")
            ).hexdigest()[:16].upper()

            report = GainEvaluationReport(
                report_id=report_id,
                experiment_id=str(primary.get("experiment_id") or requested_experiment or "*"),
                scope_key=scope_key,
                generated_utc=now,
                ready=bool(primary.get("ready")),
                status=str(primary.get("status")),
                released=bool(primary.get("released")),
                scope={
                    "namespace": namespace,
                    "experiment_id": requested_experiment,
                    "config_hash": config_hash_filter,
                    "control_variant_id": control_variant_id,
                    "treatment_variant_id": treatment_variant_id,
                    "since_utc": payload.get("since_utc"),
                    "until_utc": payload.get("until_utc"),
                    "as_of_utc": payload.get("as_of_utc"),
                    "experiment_count": len(experiment_reports),
                },
                policy=policy,
                readiness=primary.get("readiness") or _empty_readiness(policy, now),
                arms=list(primary.get("arms", [])),
                comparisons=list(primary.get("comparisons", [])),
                comparison=primary.get("comparison"),
                version_breakdown=list(primary.get("version_breakdown", [])),
                experiment_reports=experiment_reports if not requested_experiment else [],
                adopted_sample_ids=list(primary.get("adopted_sample_ids", [])),
            )
            self.store.save_gain_report(report.to_dict())
            self.evaluation_count += 1
            return report

    evaluate = evaluate_gain
    compute_uplift = evaluate_gain
    assess_gain = evaluate_gain

    def latest_report(self, experiment_id: str | None = None) -> dict[str, Any] | None:
        return self.store.query_latest_gain_report(experiment_id=experiment_id)


def _empty_readiness(policy: dict[str, Any], evaluated_utc: str) -> dict[str, Any]:
    from .readiness import evaluate_readiness

    return evaluate_readiness([], policy, as_of_utc=evaluated_utc)
