"""Deterministic SHA-256 salted bucketing, strict UTC half-open flight windows, and OOD polymer checks."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from typing import Any

from recycled_resin_ab.core import ValidationError

from .contracts import (
    BuyerPelletRequest,
    ExperimentFlightWindow,
    PolymerEnvelope,
    WindowOverlapFlag,
)


def parse_utc_timestamp(raw_ts: str) -> datetime:
    """Parse ISO-8601 timestamp with explicit offset (Z or ±HH:MM) and normalize to UTC."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValidationError("INVALID_TIMESTAMP", "Request timestamp must be a non-empty ISO-8601 string.")
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError("INVALID_TIMESTAMP", f"Malformed ISO-8601 timestamp: {raw_ts}") from exc
    if parsed.tzinfo is None:
        raise ValidationError(
            "NAIVE_TIMESTAMP_FORBIDDEN",
            f"Timestamp '{raw_ts}' lacks timezone offset; UTC Z or ±HH:MM is required.",
        )
    return parsed.astimezone(timezone.utc)


def compute_salted_bucket(layer_salt: str, buyer_id: str, total_buckets: int = 1000) -> int:
    """Compute deterministic SHA-256 salted bucket index in [0, total_buckets)."""
    if not layer_salt or not buyer_id:
        raise ValidationError("INVALID_BUCKET_KEY", "Both layer_salt and buyer_id must be non-empty.")
    if total_buckets <= 0:
        raise ValidationError("INVALID_BUCKET_SPACE", "total_buckets must be positive.")
    salted_key = f"{layer_salt}:{buyer_id}".encode("utf-8")
    digest = hashlib.sha256(salted_key).digest()
    numeric_hash = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return numeric_hash % total_buckets


def is_within_half_open_window(ts_utc: datetime, start_utc: datetime, end_utc: datetime) -> bool:
    """Check strict half-open interval membership: start_utc <= ts_utc < end_utc."""
    if start_utc >= end_utc:
        raise ValidationError(
            "INVALID_FLIGHT_WINDOW",
            f"Experiment window start {start_utc.isoformat()} must precede end {end_utc.isoformat()}.",
        )
    return start_utc <= ts_utc < end_utc


def detect_flight_window_overlaps(flights: list[ExperimentFlightWindow]) -> list[WindowOverlapFlag]:
    """Identify overlapping half-open time windows and slot ranges within the same layer."""
    flags: list[WindowOverlapFlag] = []
    ordered = sorted(flights, key=lambda item: (item.layer_id, item.start_utc, item.experiment_id))
    for i in range(len(ordered)):
        left = ordered[i]
        for j in range(i + 1, len(ordered)):
            right = ordered[j]
            if right.layer_id != left.layer_id:
                break
            overlap_start = max(left.start_utc, right.start_utc)
            overlap_end = min(left.end_utc, right.end_utc)
            slot_start = max(left.slot_start, right.slot_start)
            slot_end = min(left.slot_end, right.slot_end)
            if overlap_start < overlap_end and slot_start < slot_end:
                flags.append(
                    WindowOverlapFlag(
                        layer_id=left.layer_id,
                        experiment_a=left.experiment_id,
                        experiment_b=right.experiment_id,
                        overlap_start_utc=overlap_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        overlap_end_utc=overlap_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        slot_overlap_start=slot_start,
                        slot_overlap_end=slot_end,
                    )
                )
    return flags


def normalize_buyer_request(raw: dict[str, Any]) -> BuyerPelletRequest:
    """Validate required fields and coerce a buyer pellet matching payload."""
    if not isinstance(raw, dict):
        raise ValidationError("MALFORMED_PAYLOAD", "Buyer request payload must be a JSON object.")
    request_id = str(raw.get("request_id", "")).strip()
    buyer_id = str(raw.get("buyer_id", "")).strip()
    polymer_family = str(raw.get("polymer_family", "")).strip()
    polymer_grade = str(raw.get("polymer_grade", "")).strip()
    if not request_id or not buyer_id or not polymer_family:
        raise ValidationError(
            "MISSING_BUYER_FIELDS",
            "request_id, buyer_id, and polymer_family are required non-empty strings.",
        )
    try:
        target_mfi = float(raw["target_mfi"])
        mfi_tolerance = float(raw.get("mfi_tolerance", 2.0))
        max_ash_pct = float(raw.get("max_ash_pct", 10.0))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError("INVALID_RESIN_SPECS", f"Numeric resin specification missing or invalid: {exc}") from exc

    if any(not math.isfinite(val) for val in (target_mfi, mfi_tolerance, max_ash_pct)):
        raise ValidationError("NON_FINITE_RESIN_SPEC", "Resin MFI and ash specs must be finite numbers.")
    if mfi_tolerance <= 0.0 or max_ash_pct < 0.0:
        raise ValidationError("INVALID_SPEC_BOUNDS", "mfi_tolerance must be > 0 and max_ash_pct >= 0.")

    raw_ts = raw.get("request_ts") or raw.get("request_ts_utc")
    ts_utc = parse_utc_timestamp(str(raw_ts or ""))

    logits_raw = raw.get("raw_logits", [])
    if not isinstance(logits_raw, list):
        raise ValidationError("INVALID_LOGITS_FORMAT", "raw_logits must be a list of numbers.")
    logits: list[float] = []
    for item in logits_raw:
        val = float(item)
        if not math.isfinite(val):
            raise ValidationError("NON_FINITE_LOGIT", "raw_logits must contain only finite floats.")
        logits.append(val)

    return BuyerPelletRequest(
        request_id=request_id,
        buyer_id=buyer_id,
        polymer_family=polymer_family,
        polymer_grade=polymer_grade or f"{polymer_family}-STD",
        target_mfi=target_mfi,
        mfi_tolerance=mfi_tolerance,
        max_ash_pct=max_ash_pct,
        request_ts_raw=str(raw_ts),
        request_ts_utc=ts_utc,
        raw_logits=tuple(logits),
    )


def screen_polymer_ood(
    request: BuyerPelletRequest,
    envelopes: dict[str, PolymerEnvelope],
) -> tuple[bool, str]:
    """Screen buyer request for unsupported non-resin polymers or out-of-envelope MFI/ash specs."""
    env = envelopes.get(request.polymer_family)
    if env is None:
        return False, "OOD_POLYMER_UNSUPPORTED"
    if not (env.mfi_min <= request.target_mfi <= env.mfi_max):
        return False, "OOD_MFI_RANGE_EXCEEDED"
    if request.max_ash_pct > env.ash_max_pct * 2.0:
        return False, "OOD_ASH_LIMIT_ANOMALY"
    return True, "ELIGIBLE"
