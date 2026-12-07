"""Public data contracts for modified-plastic buyer requests and UTC flight windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class PolymerEnvelope:
    """Physical specification bounds for a supported recycled polymer family."""

    polymer_family: str
    mfi_min: float
    mfi_max: float
    ash_max_pct: float

    @classmethod
    def from_dict(cls, polymer_family: str, raw: dict[str, Any]) -> "PolymerEnvelope":
        return cls(
            polymer_family=polymer_family,
            mfi_min=float(raw["mfi_min"]),
            mfi_max=float(raw["mfi_max"]),
            ash_max_pct=float(raw["ash_max_pct"]),
        )


@dataclass(frozen=True)
class BuyerPelletRequest:
    """Normalized buyer pellet matching request."""

    request_id: str
    buyer_id: str
    polymer_family: str
    polymer_grade: str
    target_mfi: float
    mfi_tolerance: float
    max_ash_pct: float
    request_ts_raw: str
    request_ts_utc: datetime
    raw_logits: tuple[float, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "buyer_id": self.buyer_id,
            "polymer_family": self.polymer_family,
            "polymer_grade": self.polymer_grade,
            "target_mfi": self.target_mfi,
            "mfi_tolerance": self.mfi_tolerance,
            "max_ash_pct": self.max_ash_pct,
            "request_ts_raw": self.request_ts_raw,
            "request_ts_utc": self.request_ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "raw_logits": list(self.raw_logits),
        }


@dataclass(frozen=True)
class ExperimentFlightWindow:
    """Half-open UTC [start_utc, end_utc) schedule for an experiment flight."""

    experiment_id: str
    layer_id: str
    layer_salt: str
    start_utc: datetime
    end_utc: datetime
    slot_start: int
    slot_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "layer_id": self.layer_id,
            "layer_salt": self.layer_salt,
            "start_utc": self.start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": self.end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "slot_start": self.slot_start,
            "slot_end": self.slot_end,
        }


@dataclass(frozen=True)
class WindowOverlapFlag:
    """Marks overlapping half-open schedules within the same layer and slot span."""

    layer_id: str
    experiment_a: str
    experiment_b: str
    overlap_start_utc: str
    overlap_end_utc: str
    slot_overlap_start: int
    slot_overlap_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_a": self.experiment_a,
            "experiment_b": self.experiment_b,
            "overlap_start_utc": self.overlap_start_utc,
            "overlap_end_utc": self.overlap_end_utc,
            "slot_overlap_start": self.slot_overlap_start,
            "slot_overlap_end": self.slot_overlap_end,
        }


@dataclass(frozen=True)
class RouteEligibilityReport:
    """Result of buyer request normalization, OOD polymer screening, and bucket calculation."""

    request_id: str
    buyer_id: str
    eligible: bool
    reason_code: str
    polymer_family: str
    request_ts_utc: str
    bucket_by_layer: dict[str, int] = field(default_factory=dict)
    active_experiments: list[str] = field(default_factory=list)
    window_overlaps: list[WindowOverlapFlag] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "buyer_id": self.buyer_id,
            "eligible": self.eligible,
            "reason_code": self.reason_code,
            "polymer_family": self.polymer_family,
            "request_ts_utc": self.request_ts_utc,
            "bucket_by_layer": dict(self.bucket_by_layer),
            "active_experiments": list(self.active_experiments),
            "window_overlaps": [flag.to_dict() for flag in self.window_overlaps],
        }
