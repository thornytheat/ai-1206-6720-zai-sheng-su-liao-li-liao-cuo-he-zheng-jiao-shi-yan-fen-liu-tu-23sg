"""Contracts and tolerant payload parsing for real-order callback gain evaluation.

The subsystem closes the loop between immutable routing verdicts (裁决单) and
real-order callbacks (实单回传). Every callback is pinned at ingestion time to
the verdict's exposure version (``config_hash`` / variant / control flag), so a
late callback after a config rollback is always attributed to the version that
actually exposed the buyer.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from recycled_resin_ab.core import ValidationError, utc_now_iso

DEFAULT_NAMESPACE = "recycled_resin_ab_q4"

_CALLBACK_ID_KEYS = (
    "callback_id",
    "idempotency_key",
    "event_id",
    "callback_no",
    "message_id",
    "dedup_key",
    "callback_key",
)
_VERDICT_ID_KEYS = ("verdict_id", "verdict_no", "ruling_id", "decision_id")
_ORDER_ID_KEYS = ("order_id", "order_no", "deal_id", "trade_id", "order_sn", "deal_no")
_CONVERTED_KEYS = ("converted", "is_deal", "is_converted", "deal", "success", "is_success", "won")
_AMOUNT_KEYS = ("deal_amount", "order_amount", "amount", "gmv", "deal_gmv", "pay_amount")
_EVENT_TS_KEYS = ("event_utc", "event_ts", "deal_utc", "deal_time", "order_utc", "order_ts", "occurred_utc", "trade_utc")
_CALLBACK_TS_KEYS = ("callback_utc", "callback_ts", "received_utc", "received_ts", "reported_utc", "notify_utc", "ts")
_WITHDRAWAL_ID_KEYS = ("withdrawal_id", "withdraw_id", "revoke_id", "recall_id", "withdraw_no")
_REASON_KEYS = ("reason", "withdraw_reason", "remark", "note")

_CONTROL_NAME_PATTERN = re.compile(r"(^|[_-])(control|ctrl|base|baseline|holdback|safe)([_-]|$)", re.IGNORECASE)
_TREATMENT_NAME_PATTERN = re.compile(r"(treatment|experiment|exp|test|variant|dense|strict|narrow|new|v2|v3)", re.IGNORECASE)


def normalize_iso_utc(raw: Any, field_name: str, *, allow_naive_as_utc: bool = True) -> str | None:
    """Normalize an ISO-8601 timestamp to ``YYYY-MM-DDTHH:MM:SSZ`` UTC.

    ``None``/empty input yields ``None``. Naive timestamps are treated as UTC by
    the callback ingress (upstream order systems occasionally omit offsets);
    malformed values raise ``INVALID_TIMESTAMP``.
    """
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValidationError("INVALID_TIMESTAMP", f"{field_name} must be an ISO-8601 string.")
    text = raw.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError("INVALID_TIMESTAMP", f"Malformed ISO timestamp for {field_name}: {raw!r}") from exc
    if dt.tzinfo is None:
        if not allow_naive_as_utc:
            raise ValidationError("NAIVE_TIMESTAMP_FORBIDDEN", f"{field_name} requires a UTC offset.")
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_to_dt(raw: str | None) -> datetime | None:
    """Parse a normalized/ISO timestamp into an aware UTC datetime for age math."""
    normalized = normalize_iso_utc(raw, "timestamp")
    if normalized is None:
        return None
    return datetime.strptime(normalized, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _first_key(payload: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y", "deal", "converted", "success", "succeeded", "won", "positive"}
    return bool(value)


def infer_control_by_variant_name(variant_id: str | None) -> bool | None:
    """Best-effort control classification when the pinned config is unavailable."""
    if not variant_id:
        return None
    text = str(variant_id)
    if _CONTROL_NAME_PATTERN.search(text):
        return True
    if _TREATMENT_NAME_PATTERN.search(text):
        return False
    return None


def content_callback_id(verdict_id: str, order_id: str, converted: bool, amount: float, event_utc: str | None) -> str:
    """Derive a stable idempotency key for a callback that omits an explicit id."""
    seed = json.dumps(
        {
            "verdict_id": verdict_id,
            "order_id": order_id,
            "converted": converted,
            "amount": round(float(amount or 0.0), 6),
            "event_utc": event_utc,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "CB-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16].upper()


def sample_id_for_callback(callback_id: str) -> str:
    return "SMP-" + hashlib.sha256(str(callback_id).encode("utf-8")).hexdigest()[:16].upper()


def parse_callback_payload(payload: dict[str, Any], *, default_now: str | None = None) -> dict[str, Any]:
    """Validate and normalize an order callback request into a storage-ready dict."""
    if not isinstance(payload, dict):
        raise ValidationError("MALFORMED_PAYLOAD", "Order callback payload must be a JSON object.")

    verdict_id = _first_key(payload, _VERDICT_ID_KEYS)
    order_id = _first_key(payload, _ORDER_ID_KEYS)
    if verdict_id is None or not str(verdict_id).strip():
        raise ValidationError("MISSING_VERDICT_ID", "callback requires verdict_id (裁决单标识).")
    if order_id is None or not str(order_id).strip():
        raise ValidationError("MISSING_ORDER_ID", "callback requires order_id (实单标识).")
    verdict_id = str(verdict_id).strip()
    order_id = str(order_id).strip()

    outcome_raw = payload.get("outcome")
    if outcome_raw is not None:
        outcome_text = str(outcome_raw).strip().lower()
        if outcome_text in {"deal", "converted", "success", "succeeded", "won", "positive", "1", "true"}:
            converted = True
        elif outcome_text in {"no_deal", "nodeal", "not_converted", "failed", "lost", "cancelled", "canceled", "0", "false"}:
            # A reported cancellation inside the callback stream is treated as a
            # non-conversion sample; dedicated withdrawal is the tombstone path.
            converted = False
        else:
            converted = _as_bool(outcome_raw)
    else:
        converted = _as_bool(_first_key(payload, _CONVERTED_KEYS)) if _first_key(payload, _CONVERTED_KEYS) is not None else True

    amount_raw = _first_key(payload, _AMOUNT_KEYS)
    try:
        amount = float(amount_raw) if amount_raw is not None else 0.0
    except (TypeError, ValueError) as exc:
        raise ValidationError("INVALID_DEAL_AMOUNT", "deal_amount must be a finite number.") from exc
    if not (amount == amount and amount != float("inf") and amount != float("-inf")) or amount < 0:
        raise ValidationError("INVALID_DEAL_AMOUNT", "deal_amount must be a non-negative finite number.")

    event_utc = normalize_iso_utc(_first_key(payload, _EVENT_TS_KEYS), "event_utc")
    callback_utc = normalize_iso_utc(_first_key(payload, _CALLBACK_TS_KEYS), "callback_utc") or default_now or utc_now_iso()

    explicit_id = _first_key(payload, _CALLBACK_ID_KEYS)
    callback_id = str(explicit_id).strip() if explicit_id is not None and str(explicit_id).strip() else (
        content_callback_id(verdict_id, order_id, converted, amount, event_utc)
    )

    return {
        "callback_id": callback_id,
        "idempotency_key": callback_id,
        "verdict_id": verdict_id,
        "order_id": order_id,
        "converted": converted,
        "deal_amount": amount,
        "event_utc": event_utc,
        "callback_utc": callback_utc,
        "source_payload": dict(payload),
    }


def parse_withdrawal_payload(payload: dict[str, Any], *, default_now: str | None = None) -> dict[str, Any]:
    """Validate and normalize a deal withdrawal/revocation request."""
    if not isinstance(payload, dict):
        raise ValidationError("MALFORMED_PAYLOAD", "Withdrawal payload must be a JSON object.")

    order_id = _first_key(payload, _ORDER_ID_KEYS)
    callback_id = _first_key(payload, _CALLBACK_ID_KEYS)
    verdict_id = _first_key(payload, _VERDICT_ID_KEYS)
    order_id = str(order_id).strip() if order_id is not None and str(order_id).strip() else None
    callback_id = str(callback_id).strip() if callback_id is not None and str(callback_id).strip() else None
    verdict_id = str(verdict_id).strip() if verdict_id is not None and str(verdict_id).strip() else None

    if not any((order_id, callback_id, verdict_id)):
        raise ValidationError(
            "MISSING_WITHDRAW_TARGET",
            "withdrawal requires at least one of order_id, callback_id or verdict_id.",
        )

    if order_id:
        target_type, target_key = "ORDER", order_id
    elif callback_id:
        target_type, target_key = "CALLBACK", callback_id
    else:
        target_type, target_key = "VERDICT", verdict_id  # type: ignore[assignment]

    explicit_wid = _first_key(payload, _WITHDRAWAL_ID_KEYS)
    if explicit_wid is not None and str(explicit_wid).strip():
        withdrawal_id = str(explicit_wid).strip()
    else:
        seed = json.dumps(
            {"target_type": target_type, "target_key": target_key},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        withdrawal_id = "WDR-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16].upper()

    return {
        "withdrawal_id": withdrawal_id,
        "target_type": target_type,
        "target_key": target_key,
        "order_id": order_id,
        "callback_id": callback_id,
        "verdict_id": verdict_id,
        "reason": str(_first_key(payload, _REASON_KEYS) or "ORDER_RECORD_WITHDRAWN"),
        "received_utc": normalize_iso_utc(_first_key(payload, ("withdrawn_utc", "withdraw_ts", "ts")), "withdrawn_utc")
        or default_now or utc_now_iso(),
        "source_payload": dict(payload),
    }


@dataclass(frozen=True)
class CallbackReceipt:
    """Result of an order callback ingestion, including idempotent retry handling."""

    accepted: bool
    applied: bool
    duplicate: bool
    callback_id: str
    sample_id: str
    verdict_id: str
    order_id: str
    status: str
    adopted: bool
    pinned_attribution: dict[str, Any]
    dedup_reason: str | None = None
    message: str = ""
    received_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "applied": self.applied,
            "duplicate": self.duplicate,
            "dedup_reason": self.dedup_reason,
            "callback_id": self.callback_id,
            "sample_id": self.sample_id,
            "verdict_id": self.verdict_id,
            "order_id": self.order_id,
            "status": self.status,
            "adopted": self.adopted,
            "pinned_attribution": dict(self.pinned_attribution),
            "message": self.message,
            "received_utc": self.received_utc,
        }


@dataclass(frozen=True)
class WithdrawalReceipt:
    """Result of a deal-record withdrawal, idempotent on withdrawal_id/target."""

    withdrawal_id: str
    duplicate: bool
    target_type: str
    target_key: str
    withdrawn_count: int
    callback_ids: list[str]
    status: str
    reason: str
    received_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.withdrawal_id,
            "duplicate": self.duplicate,
            "target_type": self.target_type,
            "target_key": self.target_key,
            "withdrawn_count": self.withdrawn_count,
            "callback_ids": list(self.callback_ids),
            "status": self.status,
            "reason": self.reason,
            "received_utc": self.received_utc,
        }


@dataclass(frozen=True)
class VerdictSampleBundle:
    """All callback samples adopted (or excluded) for one adjudication verdict."""

    verdict_id: str
    verdict_found: bool
    pinned_attribution: dict[str, Any]
    samples: list[dict[str, Any]] = field(default_factory=list)
    adopted_sample_count: int = 0
    withdrawn_sample_count: int = 0
    duplicate_retry_note: str = "Retried callbacks with the same callback_id are stored once and never double counted."

    def to_dict(self) -> dict[str, Any]:
        samples = list(self.samples)
        return {
            "verdict_id": self.verdict_id,
            "verdict_found": self.verdict_found,
            "pinned_attribution": dict(self.pinned_attribution),
            "samples": samples,
            "adopted_samples": [s for s in samples if s.get("adopted", s.get("status") == "ACTIVE")],
            "withdrawn_samples": [s for s in samples if s.get("status") == "WITHDRAWN"],
            "adopted_sample_count": self.adopted_sample_count,
            "withdrawn_sample_count": self.withdrawn_sample_count,
            "idempotency_note": self.duplicate_retry_note,
        }


@dataclass(frozen=True)
class GainEvaluationReport:
    """System-adjudicated gain evaluation with an explicit release/readiness decision."""

    report_id: str
    experiment_id: str
    scope_key: str
    generated_utc: str
    ready: bool
    status: str
    released: bool
    scope: dict[str, Any]
    policy: dict[str, Any]
    readiness: dict[str, Any]
    arms: list[dict[str, Any]] = field(default_factory=list)
    comparisons: list[dict[str, Any]] = field(default_factory=list)
    comparison: dict[str, Any] | None = None
    version_breakdown: list[dict[str, Any]] = field(default_factory=list)
    experiment_reports: list[dict[str, Any]] = field(default_factory=list)
    adopted_sample_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "experiment_id": self.experiment_id,
            "scope_key": self.scope_key,
            "generated_utc": self.generated_utc,
            "ready": self.ready,
            "evaluation_ready": self.ready,
            "can_evaluate": self.ready,
            "can_release": self.ready,
            "status": self.status,
            "gate_status": self.status,
            "released": self.released,
            "scope": dict(self.scope),
            "policy": dict(self.policy),
            "readiness": dict(self.readiness),
            "arms": list(self.arms),
            "comparisons": list(self.comparisons),
            "comparison": dict(self.comparison) if self.comparison is not None else None,
            "version_breakdown": list(self.version_breakdown),
            "experiment_reports": list(self.experiment_reports),
            "adopted_sample_ids": list(self.adopted_sample_ids),
        }
