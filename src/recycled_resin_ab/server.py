"""Pure Python 3.11 ThreadingHTTPServer JSON API for recycled_resin_ab."""

from __future__ import annotations

import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from recycled_resin_ab.core import ResinDomainError, ValidationError

from .cli import DEFAULT_NAMESPACE, ResinPipelineRuntime

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness, WAL storage mode, and config_hash probe"},
    {"method": "GET", "path": "/routes", "summary": "Service route catalog"},
    {"method": "POST", "path": "/api/resin/route", "summary": "Deterministic orthogonal bucketing & OOD screening"},
    {"method": "POST", "path": "/api/resin/guard/evaluate", "summary": "SRM + Welford MFI return evaluation & breaker"},
    {"method": "POST", "path": "/api/resin/exp/publish", "summary": "WAL optimistic-locked experiment publish"},
    {"method": "POST", "path": "/api/resin/exp/rollback", "summary": "Experiment rollback & voucher issuance"},
    {"method": "GET", "path": "/api/resin/ledger", "summary": "Config-hash-bound verdict/voucher ledger & export"},
    {"method": "POST", "path": "/api/resin/order/callback", "summary": "Idempotent real-order callback pinned to the verdict's exposure version"},
    {"method": "POST", "path": "/api/resin/order/withdraw", "summary": "Withdraw a deal record; later gain evaluations exclude the sample"},
    {"method": "POST", "path": "/api/resin/order/evaluate", "summary": "System readiness gate + experiment/control gain (uplift) evaluation"},
    {"method": "GET", "path": "/api/resin/order/samples", "summary": "Query adopted callback samples by verdict_id or filters"},
    {"method": "GET", "path": "/api/resin/gain/report", "summary": "Fetch the latest persisted gain evaluation report"},
]

ORDER_CALLBACK_PATHS = {
    "/api/resin/order/callback",
    "/api/resin/order/callbacks",
    "/api/resin/order/feedback",
    "/api/resin/deal/callback",
    "/api/resin/deal/feedback",
    "/api/resin/callback",
}
ORDER_WITHDRAW_PATHS = {
    "/api/resin/order/withdraw",
    "/api/resin/order/withdrawal",
    "/api/resin/order/withdraw-record",
    "/api/resin/deal/withdraw",
    "/api/resin/deal/withdrawal",
}
ORDER_EVALUATE_PATHS = {
    "/api/resin/order/evaluate",
    "/api/resin/order/gain",
    "/api/resin/gain/evaluate",
    "/api/resin/gain/evaluation",
    "/api/resin/uplift/evaluate",
    "/api/resin/order/uplift",
}


class ResinHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a synchronized ResinPipelineRuntime instance."""

    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], runtime: ResinPipelineRuntime) -> None:
        self.runtime = runtime
        self.runtime_lock = threading.RLock()
        super().__init__(server_address, ResinRequestHandler)


class ResinRequestHandler(BaseHTTPRequestHandler):
    """JSON request handler mapping domain errors to structured HTTP 400 responses."""

    server: ResinHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValidationError("MISSING_CONTENT_LENGTH", "Content-Length header is required.")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValidationError("INVALID_CONTENT_LENGTH", "Content-Length must be an integer.") from exc
        if length <= 0 or length > 2 * 1024 * 1024:
            raise ValidationError("INVALID_PAYLOAD_SIZE", "Request body must be between 1 byte and 2 MiB.")
        raw_bytes = self.rfile.read(length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("MALFORMED_JSON", f"Invalid JSON request body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("MALFORMED_PAYLOAD", "JSON body must be an object.")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/healthz":
                with self.server.runtime_lock:
                    snap = self.server.runtime.ensure_default_flights(DEFAULT_NAMESPACE)
                    payload = {
                        "status": "ok",
                        "package": "recycled_resin_ab",
                        "namespace": snap["namespace"],
                        "version": snap["version"],
                        "config_hash": self.server.runtime.registry.current_hash,
                        "db_fallback_used": self.server.runtime.store.fallback_used,
                    }
                self._send_json(HTTPStatus.OK, payload)
                return

            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
                return

            if path == "/api/resin/ledger":
                qs = parse_qs(parsed.query)
                limit_raw = qs.get("limit", ["50"])[0]
                try:
                    limit = max(1, min(500, int(limit_raw)))
                except ValueError as exc:
                    raise ValidationError("INVALID_LIMIT", "limit query param must be an integer.") from exc
                config_hash = qs.get("config_hash", [None])[0]
                export_path = qs.get("export_path", [None])[0]
                with self.server.runtime_lock:
                    self.server.runtime.ensure_default_flights(DEFAULT_NAMESPACE)
                    data = self.server.runtime.ledger_service.query_ledger(
                        limit=limit,
                        config_hash=config_hash,
                    ).to_dict()
                    if export_path:
                        receipt = self.server.runtime.ledger_service.export_json(
                            target_path=export_path,
                            limit=limit,
                            config_hash=config_hash,
                        )
                        data["export_receipt"] = receipt.to_dict()
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/resin/order/samples":
                qs = parse_qs(parsed.query)
                verdict_id = qs.get("verdict_id", [None])[0]
                with self.server.runtime_lock:
                    self.server.runtime.ensure_default_flights(DEFAULT_NAMESPACE)
                    if verdict_id:
                        data = self.server.runtime.query_verdict_samples(verdict_id)
                    else:
                        limit_raw = qs.get("limit", ["200"])[0]
                        try:
                            limit = max(1, min(10000, int(limit_raw)))
                        except ValueError as exc:
                            raise ValidationError("INVALID_LIMIT", "limit query param must be an integer.") from exc
                        data = {
                            "samples": self.server.runtime.query_order_samples(
                                {
                                    "verdict_id": verdict_id,
                                    "order_id": qs.get("order_id", [None])[0],
                                    "experiment_id": qs.get("experiment_id", [None])[0],
                                    "status": qs.get("status", [None])[0],
                                    "config_hash": qs.get("config_hash", [None])[0],
                                    "limit": limit,
                                }
                            ),
                        }
                self._send_json(HTTPStatus.OK, data)
                return

            if path.startswith("/api/resin/order/verdicts/") and path.endswith("/samples"):
                verdict_id = path[len("/api/resin/order/verdicts/"):-len("/samples")].strip("/")
                if not verdict_id:
                    raise ValidationError("MISSING_VERDICT_ID", "verdict_id path segment is required.")
                with self.server.runtime_lock:
                    data = self.server.runtime.query_verdict_samples(verdict_id)
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/resin/gain/report":
                qs = parse_qs(parsed.query)
                experiment_id = qs.get("experiment_id", [None])[0]
                with self.server.runtime_lock:
                    report = self.server.runtime.order_feedback_service.latest_report(experiment_id)
                if report is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error_code": "GAIN_REPORT_NOT_FOUND", "message": "No gain evaluation has been computed yet."},
                    )
                    return
                self._send_json(HTTPStatus.OK, report)
                return

            if path in ORDER_EVALUATE_PATHS:
                qs = parse_qs(parsed.query)

                def qparam(name: str) -> str | None:
                    return qs.get(name, [None])[0]

                eval_payload: dict[str, Any] = {
                    "experiment_id": qparam("experiment_id"),
                    "namespace": qparam("namespace") or DEFAULT_NAMESPACE,
                    "config_hash": qparam("config_hash"),
                    "control_variant_id": qparam("control_variant_id"),
                    "treatment_variant_id": qparam("treatment_variant_id"),
                    "as_of_utc": qparam("as_of_utc"),
                    "since_utc": qparam("since_utc"),
                    "until_utc": qparam("until_utc"),
                }
                for int_key in (
                    "min_samples_per_arm",
                    "min_total_samples",
                    "min_exposures_per_arm",
                    "min_deals_per_arm",
                    "maturity_seconds",
                ):
                    raw_value = qparam(int_key)
                    if raw_value is not None:
                        try:
                            eval_payload[int_key] = int(raw_value)
                        except ValueError as exc:
                            raise ValidationError("INVALID_POLICY_PARAM", f"{int_key} must be an integer.") from exc
                with self.server.runtime_lock:
                    data = self.server.runtime.evaluate_order_gain(eval_payload)
                self._send_json(HTTPStatus.OK, data)
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error_code": "ROUTE_NOT_FOUND", "message": f"Unknown GET route: {path}"},
            )
        except ResinDomainError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, exc.to_dict())

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
            with self.server.runtime_lock:
                if path == "/api/resin/route":
                    namespace = str(body.get("namespace", DEFAULT_NAMESPACE))
                    res = self.server.runtime.route_buyer_request(body, namespace=namespace)
                elif path == "/api/resin/guard/evaluate":
                    res = self.server.runtime.evaluate_guard(body)
                elif path == "/api/resin/exp/publish":
                    res = self.server.runtime.publish_namespace(body)
                elif path == "/api/resin/exp/rollback":
                    res = self.server.runtime.rollback_namespace(body)
                elif path in ORDER_CALLBACK_PATHS:
                    res = self.server.runtime.ingest_order_callback(body)
                elif path in ORDER_WITHDRAW_PATHS:
                    res = self.server.runtime.withdraw_order_record(body)
                elif path in ORDER_EVALUATE_PATHS:
                    res = self.server.runtime.evaluate_order_gain(body)
                else:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error_code": "ROUTE_NOT_FOUND", "message": f"Unknown POST route: {path}"},
                    )
                    return
            self._send_json(HTTPStatus.OK, res)
        except ResinDomainError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, exc.to_dict())


def create_server(
    host: str | None = None,
    port: int | None = None,
    db_path: str | None = None,
) -> ResinHttpServer:
    bind_host = host or os.environ.get("RRA_HOST", "0.0.0.0")
    bind_port = int(port if port is not None else os.environ.get("RRA_PORT", "8000"))
    runtime = ResinPipelineRuntime(db_path=db_path)
    runtime.ensure_default_flights(DEFAULT_NAMESPACE)
    return ResinHttpServer((bind_host, bind_port), runtime)


def main() -> None:
    srv = create_server()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.runtime.close()
        srv.server_close()


if __name__ == "__main__":
    main()
