"""Public service facade for buyer pellet request validation, UTC window checks, and bucketing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from recycled_resin_ab.core import ValidationError

from .contracts import (
    BuyerPelletRequest,
    ExperimentFlightWindow,
    PolymerEnvelope,
    RouteEligibilityReport,
)
from .salt_bucketer import (
    compute_salted_bucket,
    detect_flight_window_overlaps,
    is_within_half_open_window,
    normalize_buyer_request,
    parse_utc_timestamp,
    screen_polymer_ood,
)


class PelletRequestRouteService:
    """Validates modified-plastic buyer requests and computes deterministic layer buckets."""

    def __init__(self, policy_config: dict[str, Any]) -> None:
        self.total_buckets = int(policy_config.get("total_buckets", 1000))
        raw_polymers = policy_config.get("supported_polymers", {})
        self.envelopes: dict[str, PolymerEnvelope] = {
            name: PolymerEnvelope.from_dict(name, spec)
            for name, spec in raw_polymers.items()
        }

    @classmethod
    def from_policy_file(cls, policy_path: str | Path) -> "PelletRequestRouteService":
        with Path(policy_path).open("r", encoding="utf-8") as handle:
            return cls(json.load(handle))

    def build_flight_windows(self, raw_experiments: list[dict[str, Any]]) -> list[ExperimentFlightWindow]:
        """Parse and validate flight schedule windows from experiment definitions."""
        windows: list[ExperimentFlightWindow] = []
        for exp in raw_experiments:
            start_utc = parse_utc_timestamp(str(exp["start_utc"]))
            end_utc = parse_utc_timestamp(str(exp["end_utc"]))
            if start_utc >= end_utc:
                raise ValidationError(
                    "INVALID_FLIGHT_WINDOW",
                    f"Experiment '{exp.get('experiment_id')}' has start >= end.",
                )
            slot_start = int(exp.get("slot_start", 0))
            slot_end = int(exp.get("slot_end", self.total_buckets))
            if not (0 <= slot_start < slot_end <= self.total_buckets):
                raise ValidationError(
                    "INVALID_SLOT_RANGE",
                    f"Experiment '{exp.get('experiment_id')}' slot [{slot_start}, {slot_end}) out of [0, {self.total_buckets}).",
                )
            windows.append(
                ExperimentFlightWindow(
                    experiment_id=str(exp["experiment_id"]),
                    layer_id=str(exp["layer_id"]),
                    layer_salt=str(exp["layer_salt"]),
                    start_utc=start_utc,
                    end_utc=end_utc,
                    slot_start=slot_start,
                    slot_end=slot_end,
                )
            )
        return windows

    def evaluate_request(
        self,
        raw_request: dict[str, Any],
        raw_experiments: list[dict[str, Any]],
    ) -> tuple[BuyerPelletRequest, RouteEligibilityReport]:
        """Normalize buyer request, reject OOD polymers, check UTC windows, and compute buckets."""
        req = normalize_buyer_request(raw_request)
        windows = self.build_flight_windows(raw_experiments)
        overlaps = detect_flight_window_overlaps(windows)

        eligible, reason_code = screen_polymer_ood(req, self.envelopes)
        bucket_by_layer: dict[str, int] = {}
        active_experiments: list[str] = []

        for win in windows:
            if win.layer_id not in bucket_by_layer:
                bucket_by_layer[win.layer_id] = compute_salted_bucket(
                    win.layer_salt,
                    req.buyer_id,
                    self.total_buckets,
                )
            bucket = bucket_by_layer[win.layer_id]
            if eligible and is_within_half_open_window(req.request_ts_utc, win.start_utc, win.end_utc):
                if win.slot_start <= bucket < win.slot_end:
                    active_experiments.append(win.experiment_id)

        if eligible and not active_experiments:
            reason_code = "NO_ACTIVE_FLIGHT_IN_WINDOW"

        report = RouteEligibilityReport(
            request_id=req.request_id,
            buyer_id=req.buyer_id,
            eligible=eligible,
            reason_code=reason_code,
            polymer_family=req.polymer_family,
            request_ts_utc=req.request_ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            bucket_by_layer=bucket_by_layer,
            active_experiments=active_experiments,
            window_overlaps=overlaps,
        )
        return req, report
