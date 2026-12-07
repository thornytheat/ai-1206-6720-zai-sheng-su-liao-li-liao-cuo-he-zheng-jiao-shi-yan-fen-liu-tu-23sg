"""Public service facade for orthogonal grid caching and priority arbitration."""

from __future__ import annotations

import threading
from typing import Any

from recycled_resin_ab.core import ConfigHashRegistry
from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest, RouteEligibilityReport

from .contracts import ArbitrationDecision, LayerAssignment, OrthoGridSnapshot, VariantAllocation
from .slot_arbitrator import (
    DEFAULT_PRIORITY_RANKS,
    allocate_variant_slots,
    arbitrate_candidates,
    resolve_variant_for_bucket,
)


class ResinOrthoGridService:
    """Maintains config-hash-bound slot grids and performs order-invariant arbitration."""

    def __init__(
        self,
        policy_config: dict[str, Any],
        registry: ConfigHashRegistry | None = None,
    ) -> None:
        self.total_buckets = int(policy_config.get("total_buckets", 1000))
        self.priority_ranks: dict[str, int] = {
            str(k): int(v)
            for k, v in policy_config.get("priority_ranks", DEFAULT_PRIORITY_RANKS).items()
        }
        self._lock = threading.RLock()
        self._grid_cache: dict[str, dict[str, list[VariantAllocation]]] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.invalidation_count = 0
        if registry is not None:
            registry.register_listener("resin_ortho_grid", self.on_config_invalidated)

    def on_config_invalidated(self, previous_hash: str, new_hash: str, version: int) -> None:
        """Clear stale slot allocations when config_hash advances."""
        with self._lock:
            self._grid_cache.pop(previous_hash, None)
            self._grid_cache.clear()
            self.invalidation_count += 1

    def compile_grid(
        self,
        config_hash: str,
        experiments: list[dict[str, Any]],
    ) -> OrthoGridSnapshot:
        """Compile or return cached variant slot allocations bound to config_hash."""
        with self._lock:
            if config_hash in self._grid_cache:
                self.cache_hits += 1
                return OrthoGridSnapshot(
                    config_hash=config_hash,
                    total_buckets=self.total_buckets,
                    experiment_allocations=dict(self._grid_cache[config_hash]),
                    from_cache=True,
                )
            self.cache_misses += 1
            compiled: dict[str, list[VariantAllocation]] = {}
            for exp in sorted(experiments, key=lambda item: str(item["experiment_id"])):
                exp_id = str(exp["experiment_id"])
                slot_start = int(exp.get("slot_start", 0))
                slot_end = int(exp.get("slot_end", self.total_buckets))
                compiled[exp_id] = allocate_variant_slots(
                    list(exp.get("variants", [])),
                    slot_start=slot_start,
                    slot_end=slot_end,
                )
            self._grid_cache[config_hash] = compiled
            return OrthoGridSnapshot(
                config_hash=config_hash,
                total_buckets=self.total_buckets,
                experiment_allocations=dict(compiled),
                from_cache=False,
            )

    def arbitrate(
        self,
        request: BuyerPelletRequest,
        eligibility: RouteEligibilityReport,
        experiments: list[dict[str, Any]],
        config_hash: str,
    ) -> ArbitrationDecision:
        """Assign buyer request across orthogonal/exclusive layers with deterministic arbitration."""
        if not eligibility.eligible:
            return ArbitrationDecision(
                request_id=request.request_id,
                buyer_id=request.buyer_id,
                config_hash=config_hash,
                decision_status=f"REJECTED_{eligibility.reason_code}",
                winning_assignment=None,
                orthogonal_assignments=[],
                conflicts=[],
            )

        snapshot = self.compile_grid(config_hash=config_hash, experiments=experiments)
        exp_by_id = {str(exp["experiment_id"]): exp for exp in experiments}
        candidates: list[LayerAssignment] = []

        for exp_id in eligibility.active_experiments:
            exp = exp_by_id.get(exp_id)
            if exp is None or str(exp.get("status", "ACTIVE")) != "ACTIVE":
                continue
            scope = exp.get("polymer_scope")
            if scope and request.polymer_family not in scope:
                continue
            layer_id = str(exp["layer_id"])
            layer_type = str(exp.get("layer_type", "orthogonal_layer"))
            bucket_id = eligibility.bucket_by_layer.get(layer_id, -1)
            allocs = snapshot.experiment_allocations.get(exp_id, [])
            variant = resolve_variant_for_bucket(allocs, bucket_id)
            if variant is None:
                continue
            candidates.append(
                LayerAssignment(
                    experiment_id=exp_id,
                    layer_id=layer_id,
                    layer_type=layer_type,
                    priority_rank=self.priority_ranks.get(layer_type, 100),
                    bucket_id=bucket_id,
                    variant_id=variant.variant_id,
                    is_control=variant.is_control,
                    status="CANDIDATE",
                )
            )

        return arbitrate_candidates(
            request_id=request.request_id,
            buyer_id=request.buyer_id,
            config_hash=config_hash,
            candidates=candidates,
            priority_ranks=self.priority_ranks,
        )
