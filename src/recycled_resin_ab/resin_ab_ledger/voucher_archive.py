"""Verdict synthesis, config-hash binding, and breakdown aggregation helpers."""

from __future__ import annotations

import hashlib
from typing import Any

from recycled_resin_ab.core import utc_now_iso
from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest, RouteEligibilityReport
from recycled_resin_ab.resin_ortho_grid.contracts import ArbitrationDecision
from recycled_resin_ab.resin_uplift_cal.contracts import UpliftCalibrationResult

from .contracts import OrthogonalRoutingVerdict


def assemble_routing_verdict(
    request: BuyerPelletRequest,
    eligibility: RouteEligibilityReport,
    arbitration: ArbitrationDecision,
    calibration: UpliftCalibrationResult,
) -> OrthogonalRoutingVerdict:
    """Combine eligibility, priority arbitration, and uplift calibration into an immutable verdict."""
    winner = arbitration.winning_assignment
    if not eligibility.eligible:
        status = f"REJECTED_{eligibility.reason_code}"
    elif calibration.ood_rejected:
        status = f"REJECTED_{calibration.reason_code}"
    else:
        status = arbitration.decision_status

    primary_bucket = winner.bucket_id if winner else (
        next(iter(eligibility.bucket_by_layer.values()), -1)
    )
    seed = f"{request.request_id}:{request.buyer_id}:{arbitration.config_hash}:{status}"
    verdict_id = "VRD-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16].upper()

    return OrthogonalRoutingVerdict(
        verdict_id=verdict_id,
        request_id=request.request_id,
        buyer_id=request.buyer_id,
        polymer_family=request.polymer_family,
        bucket_id=primary_bucket,
        winning_experiment_id=None if calibration.ood_rejected else (winner.experiment_id if winner else None),
        winning_variant_id="control_ood_fallback" if calibration.ood_rejected else (winner.variant_id if winner else None),
        winning_layer_type=winner.layer_type if (winner and not calibration.ood_rejected) else None,
        winning_is_control=(winner.is_control if (winner and not calibration.ood_rejected) else None),
        config_hash=arbitration.config_hash,
        decision_status=status,
        ood_rejected=(not eligibility.eligible) or calibration.ood_rejected,
        helmholtz_energy=calibration.helmholtz_energy,
        conflicts=[c.to_dict() for c in arbitration.conflicts],
        window_overlaps=[w.to_dict() for w in eligibility.window_overlaps],
        orthogonal_assignments=[] if calibration.ood_rejected else [a.to_dict() for a in arbitration.orthogonal_assignments],
        decimal_probabilities=list(calibration.decimal_probabilities),
        created_utc=utc_now_iso(),
    )


def summarize_decision_breakdown(verdicts: list[dict[str, Any]]) -> dict[str, int]:
    """Count verdicts grouped by decision_status."""
    counts: dict[str, int] = {}
    for item in verdicts:
        status = str(item.get("decision_status", "UNKNOWN"))
        counts[status] = counts.get(status, 0) + 1
    return dict(sorted(counts.items()))
