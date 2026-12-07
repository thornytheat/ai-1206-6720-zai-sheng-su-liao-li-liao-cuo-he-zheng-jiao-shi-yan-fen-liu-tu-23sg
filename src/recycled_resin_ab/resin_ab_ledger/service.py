"""Public service facade for config-hash-bound verdict archive, caching, and atomic JSON export."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from recycled_resin_ab.core import ConfigHashRegistry, ResinWalStore, atomic_write_json, utc_now_iso
from recycled_resin_ab.pellet_req_route.contracts import BuyerPelletRequest, RouteEligibilityReport
from recycled_resin_ab.reject_breaker.contracts import RollbackVoucher
from recycled_resin_ab.resin_ortho_grid.contracts import ArbitrationDecision
from recycled_resin_ab.resin_uplift_cal.contracts import UpliftCalibrationResult

from .contracts import LedgerExportReceipt, LedgerQuerySnapshot, OrthogonalRoutingVerdict
from .voucher_archive import assemble_routing_verdict, summarize_decision_breakdown


class ResinAbLedgerService:
    """Archives orthogonal verdicts & rollback vouchers and invalidates digest cache on config_hash changes."""

    def __init__(
        self,
        store: ResinWalStore,
        registry: ConfigHashRegistry | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self._lock = threading.RLock()
        self._summary_cache: dict[str, dict[str, int]] = {}
        self.invalidation_count = 0
        self.cache_hits = 0
        self.cache_misses = 0
        if registry is not None:
            registry.register_listener("resin_ab_ledger", self.on_config_invalidated)

    def on_config_invalidated(self, previous_hash: str, new_hash: str, version: int) -> None:
        """Invalidate cached decision breakdown when experiment namespace config_hash changes."""
        with self._lock:
            self._summary_cache.pop(previous_hash, None)
            self._summary_cache.clear()
            self.invalidation_count += 1

    def record_verdict(
        self,
        request: BuyerPelletRequest,
        eligibility: RouteEligibilityReport,
        arbitration: ArbitrationDecision,
        calibration: UpliftCalibrationResult,
    ) -> OrthogonalRoutingVerdict:
        verdict = assemble_routing_verdict(
            request=request,
            eligibility=eligibility,
            arbitration=arbitration,
            calibration=calibration,
        )
        self.store.save_routing_verdict(verdict.to_dict())
        with self._lock:
            self._summary_cache.pop(verdict.config_hash, None)
        return verdict

    def record_voucher(self, voucher: RollbackVoucher) -> None:
        self.store.save_rollback_voucher(voucher.to_dict())
        with self._lock:
            self._summary_cache.clear()

    def query_ledger(
        self,
        limit: int = 50,
        config_hash: str | None = None,
    ) -> LedgerQuerySnapshot:
        active_hash = config_hash or (self.registry.current_hash if self.registry else "unbound")
        verdicts = self.store.query_verdicts(limit=limit, config_hash=config_hash)
        vouchers = self.store.query_vouchers(limit=limit)

        cache_key = f"{active_hash}:{limit}:{config_hash or '*'}"
        with self._lock:
            if cache_key in self._summary_cache:
                self.cache_hits += 1
                breakdown = dict(self._summary_cache[cache_key])
                from_cache = True
            else:
                self.cache_misses += 1
                breakdown = summarize_decision_breakdown(verdicts)
                self._summary_cache[cache_key] = dict(breakdown)
                from_cache = False

        return LedgerQuerySnapshot(
            config_hash=active_hash,
            verdict_count=len(verdicts),
            voucher_count=len(vouchers),
            summary_from_cache=from_cache,
            verdicts=verdicts,
            vouchers=vouchers,
            decision_breakdown=breakdown,
        )

    def export_json(
        self,
        target_path: str | Path,
        limit: int = 200,
        config_hash: str | None = None,
    ) -> LedgerExportReceipt:
        snapshot = self.query_ledger(limit=limit, config_hash=config_hash)
        payload = {
            "exported_utc": utc_now_iso(),
            "storage_fallback_used": self.store.fallback_used,
            "ledger": snapshot.to_dict(),
        }
        write_res = atomic_write_json(target_path, payload)
        return LedgerExportReceipt(
            written=bool(write_res["written"]),
            fallback_used=bool(write_res["fallback_used"]),
            path=str(write_res["path"]),
            bytes_written=int(write_res["bytes"]),
            config_hash=snapshot.config_hash,
            verdict_count=snapshot.verdict_count,
            voucher_count=snapshot.voucher_count,
            error=write_res.get("error"),
        )
