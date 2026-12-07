"""Public service facade for SQLite WAL optimistic experiment publishing and rollbacks."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from recycled_resin_ab.core import (
    ConfigHashRegistry,
    ResinWalStore,
    ValidationError,
    utc_now_iso,
)
from recycled_resin_ab.reject_breaker.contracts import RollbackVoucher

from .contracts import ExperimentPublishResult, ExperimentRollbackResult
from .vault_manager import (
    compute_namespace_hash,
    find_revision_overlaps,
    parse_effective_iso,
    validate_experiment_specs,
)


class ResinExpVaultService:
    """Manages versioned experiment namespaces, optimistic locking, and config_hash broadcast."""

    def __init__(
        self,
        store: ResinWalStore,
        registry: ConfigHashRegistry,
        policy_config: dict[str, Any] | None = None,
        guard_config: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.policy_config = dict(policy_config or {})
        self.guard_config = dict(guard_config or {})

    def get_active_snapshot(self, namespace: str) -> dict[str, Any] | None:
        return self.store.get_namespace(namespace)

    def publish(
        self,
        namespace: str,
        experiments: list[dict[str, Any]],
        expected_version: int,
        effective_start_utc: str = "2026-11-01T00:00:00Z",
        effective_end_utc: str = "2026-12-31T00:00:00Z",
        reject_on_overlap: bool = False,
    ) -> ExperimentPublishResult:
        """Atomically publish experiment definitions using BEGIN IMMEDIATE optimistic lock."""
        validate_experiment_specs(experiments)
        start_dt = parse_effective_iso(effective_start_utc)
        end_dt = parse_effective_iso(effective_end_utc)
        if start_dt >= end_dt:
            raise ValidationError("INVALID_EFFECTIVE_WINDOW", "effective_start_utc must precede effective_end_utc.")

        start_norm = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_norm = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        prior_revisions = self.store.list_revisions(namespace)
        overlaps = find_revision_overlaps(
            namespace=namespace,
            prior_revisions=prior_revisions,
            new_version=expected_version + 1,
            new_start=start_dt,
            new_end=end_dt,
        )
        if reject_on_overlap and overlaps:
            raise ValidationError(
                "EFFECTIVE_WINDOW_OVERLAP",
                f"Namespace '{namespace}' new revision overlaps {len(overlaps)} prior active windows.",
                {"overlaps": [o.to_dict() for o in overlaps]},
            )

        new_hash = compute_namespace_hash(
            namespace=namespace,
            experiments=experiments,
            policy_config=self.policy_config,
            guard_config=self.guard_config,
        )
        payload = {
            "namespace": namespace,
            "experiments": experiments,
            "effective_start_utc": start_norm,
            "effective_end_utc": end_norm,
        }
        receipt = self.store.publish_namespace_optimistic(
            namespace=namespace,
            expected_version=expected_version,
            state="ACTIVE",
            payload=payload,
            config_hash=new_hash,
            action="PUBLISH",
            effective_start_utc=start_norm,
            effective_end_utc=end_norm,
        )
        event = self.registry.propagate(new_hash=new_hash, version=receipt["version"], trigger="publish")
        return ExperimentPublishResult(
            namespace=namespace,
            previous_version=receipt["previous_version"],
            version=receipt["version"],
            config_hash=new_hash,
            state=receipt["state"],
            effective_start_utc=start_norm,
            effective_end_utc=end_norm,
            has_window_overlap=bool(overlaps),
            overlapping_versions=overlaps,
            invalidated_modules=event.invalidated_modules,
            updated_utc=receipt["updated_utc"],
        )

    def rollback_experiment(
        self,
        namespace: str,
        experiment_id: str,
        trigger_reason: str,
        expected_version: int | None = None,
        fallback_arm: str = "control",
        metrics: dict[str, Any] | None = None,
    ) -> ExperimentRollbackResult:
        """Pause/roll back target experiment inside WAL optimistic lock and broadcast new config_hash."""
        current = self.store.get_namespace(namespace)
        if current is None:
            raise ValidationError("NAMESPACE_NOT_FOUND", f"Namespace '{namespace}' does not exist.")
        exp_ver = int(current["version"]) if expected_version is None else int(expected_version)

        experiments = list(current["payload"].get("experiments", []))
        found = False
        updated_experiments: list[dict[str, Any]] = []
        for exp in experiments:
            item = dict(exp)
            if str(item.get("experiment_id")) == experiment_id:
                found = True
                item["status"] = "ROLLED_BACK"
                item["fallback_arm"] = fallback_arm
            updated_experiments.append(item)
        if not found:
            raise ValidationError(
                "EXPERIMENT_NOT_FOUND",
                f"Experiment '{experiment_id}' not found in namespace '{namespace}'.",
            )

        new_hash = compute_namespace_hash(
            namespace=namespace,
            experiments=updated_experiments,
            policy_config=self.policy_config,
            guard_config=self.guard_config,
        )
        start_norm = str(current["payload"].get("effective_start_utc", "2026-11-01T00:00:00Z"))
        end_norm = str(current["payload"].get("effective_end_utc", "2026-12-31T00:00:00Z"))
        new_payload = {
            "namespace": namespace,
            "experiments": updated_experiments,
            "effective_start_utc": start_norm,
            "effective_end_utc": end_norm,
        }
        receipt = self.store.publish_namespace_optimistic(
            namespace=namespace,
            expected_version=exp_ver,
            state="ROLLED_BACK_PARTIAL",
            payload=new_payload,
            config_hash=new_hash,
            action="ROLLBACK",
            effective_start_utc=start_norm,
            effective_end_utc=end_norm,
        )
        event = self.registry.propagate(new_hash=new_hash, version=receipt["version"], trigger="rollback")

        digest_seed = json.dumps(
            {
                "experiment_id": experiment_id,
                "namespace": namespace,
                "previous_version": receipt["previous_version"],
                "new_version": receipt["version"],
                "config_hash": new_hash,
                "trigger_reason": trigger_reason,
                "metrics": metrics or {},
            },
            sort_keys=True,
        )
        voucher = RollbackVoucher(
            voucher_id="VCH-" + hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:16].upper(),
            experiment_id=experiment_id,
            namespace=namespace,
            previous_version=receipt["previous_version"],
            new_version=receipt["version"],
            config_hash=new_hash,
            trigger_reason=trigger_reason,
            fallback_arm=fallback_arm,
            metrics=dict(metrics or {}),
            issued_utc=utc_now_iso(),
        )
        self.store.save_rollback_voucher(voucher.to_dict())
        return ExperimentRollbackResult(
            namespace=namespace,
            experiment_id=experiment_id,
            previous_version=receipt["previous_version"],
            version=receipt["version"],
            config_hash=new_hash,
            voucher=voucher,
            invalidated_modules=event.invalidated_modules,
        )
