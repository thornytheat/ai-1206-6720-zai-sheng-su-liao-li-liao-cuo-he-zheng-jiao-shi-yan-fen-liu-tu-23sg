"""Public data contracts for archived orthogonal routing verdicts and ledger exports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class OrthogonalRoutingVerdict:
    """Config-hash-bound routing verdict combining eligibility, arbitration, and calibration."""

    verdict_id: str
    request_id: str
    buyer_id: str
    polymer_family: str
    bucket_id: int
    winning_experiment_id: str | None
    winning_variant_id: str | None
    winning_layer_type: str | None
    winning_is_control: bool | None = None
    config_hash: str = ""
    decision_status: str = ""
    ood_rejected: bool = False
    helmholtz_energy: float = 0.0
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    window_overlaps: list[dict[str, Any]] = field(default_factory=list)
    orthogonal_assignments: list[dict[str, Any]] = field(default_factory=list)
    decimal_probabilities: list[str] = field(default_factory=list)
    created_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict_id": self.verdict_id,
            "request_id": self.request_id,
            "buyer_id": self.buyer_id,
            "polymer_family": self.polymer_family,
            "bucket_id": self.bucket_id,
            "winning_experiment_id": self.winning_experiment_id,
            "winning_variant_id": self.winning_variant_id,
            "winning_layer_type": self.winning_layer_type,
            "winning_is_control": self.winning_is_control,
            "config_hash": self.config_hash,
            "decision_status": self.decision_status,
            "ood_rejected": self.ood_rejected,
            "helmholtz_energy": self.helmholtz_energy,
            "conflicts": list(self.conflicts),
            "window_overlaps": list(self.window_overlaps),
            "orthogonal_assignments": list(self.orthogonal_assignments),
            "decimal_probabilities": list(self.decimal_probabilities),
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class LedgerQuerySnapshot:
    """Summary and detailed ledger items bound to current config_hash."""

    config_hash: str
    verdict_count: int
    voucher_count: int
    summary_from_cache: bool
    verdicts: list[dict[str, Any]] = field(default_factory=list)
    vouchers: list[dict[str, Any]] = field(default_factory=list)
    decision_breakdown: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "verdict_count": self.verdict_count,
            "voucher_count": self.voucher_count,
            "summary_from_cache": self.summary_from_cache,
            "decision_breakdown": dict(self.decision_breakdown),
            "verdicts": list(self.verdicts),
            "vouchers": list(self.vouchers),
        }


@dataclass(frozen=True)
class LedgerExportReceipt:
    """Result of atomic JSON export including fallback status when destination is unwritable."""

    written: bool
    fallback_used: bool
    path: str
    bytes_written: int
    config_hash: str
    verdict_count: int
    voucher_count: int
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "written": self.written,
            "fallback_used": self.fallback_used,
            "path": self.path,
            "bytes_written": self.bytes_written,
            "config_hash": self.config_hash,
            "verdict_count": self.verdict_count,
            "voucher_count": self.voucher_count,
            "error": self.error,
        }
