"""Optimistic-locked experiment revision validation, window overlap audit, and canonical hashing."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from recycled_resin_ab.core import ValidationError, canonical_config_hash

from .contracts import VersionWindowOverlap


def parse_effective_iso(raw_ts: str) -> datetime:
    """Parse effective window timestamp with explicit offset and convert to UTC."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValidationError("INVALID_EFFECTIVE_TIME", "Effective timestamp must be non-empty.")
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError("INVALID_EFFECTIVE_TIME", f"Malformed ISO timestamp: {raw_ts}") from exc
    if dt.tzinfo is None:
        raise ValidationError("NAIVE_EFFECTIVE_TIME", f"Timestamp '{raw_ts}' requires UTC offset.")
    return dt.astimezone(timezone.utc)


def compute_namespace_hash(
    namespace: str,
    experiments: list[dict[str, Any]],
    policy_config: dict[str, Any] | None = None,
    guard_config: dict[str, Any] | None = None,
) -> str:
    """Compute canonical SHA-256 config_hash over namespace experiments and active guard policies."""
    canonical_payload = {
        "namespace": namespace,
        "experiments": sorted(experiments, key=lambda item: str(item.get("experiment_id", ""))),
        "policy_config": policy_config or {},
        "guard_config": guard_config or {},
    }
    return canonical_config_hash(canonical_payload)


def find_revision_overlaps(
    namespace: str,
    prior_revisions: list[dict[str, Any]],
    new_version: int,
    new_start: datetime,
    new_end: datetime,
) -> list[VersionWindowOverlap]:
    """Detect half-open [effective_start, effective_end) overlaps against prior active revisions."""
    if new_start >= new_end:
        raise ValidationError(
            "INVALID_EFFECTIVE_WINDOW",
            f"Effective start {new_start.isoformat()} must precede end {new_end.isoformat()}.",
        )
    overlaps: list[VersionWindowOverlap] = []
    for rev in prior_revisions:
        if int(rev["version"]) == new_version:
            continue
        if rev.get("action") == "ROLLBACK":
            continue
        prior_start = parse_effective_iso(str(rev["effective_start_utc"]))
        prior_end = parse_effective_iso(str(rev["effective_end_utc"]))
        ov_start = max(prior_start, new_start)
        ov_end = min(prior_end, new_end)
        if ov_start < ov_end:
            overlaps.append(
                VersionWindowOverlap(
                    namespace=namespace,
                    prior_version=int(rev["version"]),
                    new_version=new_version,
                    overlap_start_utc=ov_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    overlap_end_utc=ov_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                )
            )
    return overlaps


def validate_experiment_specs(experiments: list[dict[str, Any]]) -> None:
    """Validate structural integrity of experiment definitions prior to WAL publish."""
    if not experiments:
        raise ValidationError("EMPTY_EXPERIMENT_LIST", "Namespace publish requires at least one experiment.")
    seen_ids: set[str] = set()
    for exp in experiments:
        exp_id = str(exp.get("experiment_id", "")).strip()
        if not exp_id:
            raise ValidationError("MISSING_EXPERIMENT_ID", "Every experiment must specify experiment_id.")
        if exp_id in seen_ids:
            raise ValidationError("DUPLICATE_EXPERIMENT_ID", f"Duplicate experiment_id '{exp_id}'.")
        seen_ids.add(exp_id)
        if not exp.get("variants"):
            raise ValidationError("MISSING_VARIANTS", f"Experiment '{exp_id}' must declare variants.")
        start_dt = parse_effective_iso(str(exp.get("start_utc", "")))
        end_dt = parse_effective_iso(str(exp.get("end_utc", "")))
        if start_dt >= end_dt:
            raise ValidationError("INVALID_FLIGHT_WINDOW", f"Experiment '{exp_id}' has start >= end.")
