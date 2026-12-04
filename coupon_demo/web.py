"""Dependency-free local web UI and JSON API."""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .scenario import build_full_correction_demo, incident_setup
from .insurance import ClaimOffice
from .service import CouponError, CouponService

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_server(service: CouponService, *, host: str, port: int) -> ThreadingHTTPServer:
    office = ClaimOffice(service.conn, coupon_service=service)

    class Handler(BaseHTTPRequestHandler):
        server_version = "CouponDemo/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep local terminal output concise; never log request bodies here.
            super().log_message("%s - %s", self.address_string(), fmt % args)

        def _send_json(self, value: Any, status: int = 200) -> None:
            body = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, filename: str, content_type: str) -> None:
            if filename not in {"index.html", "app.js", "styles.css"}:
                self.send_error(404)
                return
            path = STATIC_DIR / filename
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CouponError("request body must be valid JSON object") from exc
            if not isinstance(value, dict):
                raise CouponError("request body must be a JSON object")
            return value

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path == "/":
                    self._send_static("index.html", "text/html; charset=utf-8")
                elif path == "/app.js":
                    self._send_static("app.js", "text/javascript; charset=utf-8")
                elif path == "/styles.css":
                    self._send_static("styles.css", "text/css; charset=utf-8")
                elif path == "/api/state":
                    self._send_json({"ok": True, "state": service.get_state()})
                elif path == "/api/office/state":
                    self._send_json({"ok": True, "state": office.get_office_state()})
                elif m := re.fullmatch(r"/api/office/slots/([0-9]+)", path):
                    self._send_json(
                        {"ok": True, "report": office.slot_report(int(m.group(1)))}
                    )
                elif m := re.fullmatch(r"/api/office/receipts/([^/]+)/custody", path):
                    self._send_json(
                        {"ok": True, "custody": office.receipt_custody_view(m.group(1))}
                    )
                elif path == "/api/evaluate":
                    qs = parse_qs(parsed.query)
                    ticket = qs.get("ticket_no", [""])[0]
                    counter = qs.get("counter_id", [None])[0]
                    self._send_json(
                        {"ok": True, "evaluation": service.evaluate_coupon(ticket, counter)}
                    )
                elif m := re.fullmatch(r"/api/segments/([^/]+)/continuation", path):
                    qs = parse_qs(parsed.query)
                    machine_id = qs.get("machine_id", [""])[0]
                    self._send_json(
                        {"ok": True, "continuation": service.can_continue_segment(m.group(1), machine_id)}
                    )
                else:
                    self.send_error(404, "not found")
            except CouponError as exc:
                self._send_json(
                    {"ok": False, "error": exc.code, "message": exc.message, "details": exc.details},
                    exc.http_status,
                )
            except Exception as exc:  # local demo: surface failure in JSON
                self._send_json({"ok": False, "error": "internal", "message": str(exc)}, 500)

        def do_POST(self) -> None:  # noqa: N802,C901
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                result = self._route_post(path, body)
                self._send_json({"ok": True, "result": result})
            except CouponError as exc:
                self._send_json(
                    {"ok": False, "error": exc.code, "message": exc.message, "details": exc.details},
                    exc.http_status,
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": "internal", "message": str(exc)}, 500)

        def _route_post(self, path: str, body: dict[str, Any]) -> Any:  # noqa: C901
            s = service

            if path == "/api/demo/seed":
                if body.get("reset", True):
                    s.reset_data()
                return build_full_correction_demo(s)
            if path == "/api/demo/incident-setup":
                if body.get("reset", False):
                    s.reset_data()
                return incident_setup(s)

            if path == "/api/materials":
                return s.register_material(**_pick(body, ["lot_id", "kind", "quantity", "note"]))

            if path == "/api/backups":
                return s.create_shared_backup(**_pick(body, ["backup_id", "seed", "segment_id"]))
            if path == "/api/backups/restore":
                return s.restore_source_from_backup(
                    body["backup_id"], body["machine_id"],
                    **_pick(body, ["source_id", "start_seq"]),
                )

            if path == "/api/sources/independent":
                return s.install_independent_source(
                    body["machine_id"], **_pick(body, ["source_id", "seed", "freeze_old_state"])
                )
            if path == "/api/station/new-seed":
                return s.visit_new_seed_station(
                    body.get("machine_id", "printer-b"), seed=body.get("seed")
                )
            if path == "/api/station/old-cabinet":
                return s.visit_old_cabinet(
                    body["stack_id"],
                    **_pick(body, ["inspector", "seal_intact", "witness_id", "note"]),
                )
            if m := re.fullmatch(r"/api/sources/([^/]+)/reseed", path):
                return s.reseed_source(m.group(1), body.get("new_seed"))

            if path == "/api/packets/print":
                options = _pick(body, [
                    "source_id", "material_lot_id", "count", "ticket_prefix",
                    "ticket_nos", "title", "purpose", "planned_count",
                    "holder_names", "real_name", "seal_id", "note",
                ])
                return s.print_packet(body.get("stack_id"), **options)

            if path == "/api/handoffs":
                return s.create_handoff(body["stack_id"], **_pick(body, [
                    "handoff_id", "from_party", "to_party", "complete",
                    "documents", "missing", "signed_by", "note",
                ]))
            if m := re.fullmatch(r"/api/handoffs/([^/]+)/complete", path):
                return s.complete_handoff(m.group(1), **_pick(body, [
                    "documents", "signed_by", "counter_id", "create_counter_receipt",
                ]))

            if path == "/api/deliver":
                return s.deliver_to_counter(body["stack_id"], **_pick(body, [
                    "counter_id", "signed_by", "receipt_id", "documents",
                ]))
            if m := re.fullmatch(r"/api/receipts/([^/]+)/retarget", path):
                return s.retarget_counter_receipt(
                    m.group(1), body["new_stack_id"], **_pick(body, ["reason", "signed_by"])
                )

            if m := re.fullmatch(r"/api/coupons/([^/]+)/claim", path):
                return s.claim_coupon(m.group(1), **_pick(body, [
                    "holder_name", "id_reference", "counter_id",
                ]))
            if m := re.fullmatch(r"/api/coupons/([^/]+)/legacy-claim", path):
                return s.record_legacy_claim(m.group(1), **_pick(body, [
                    "holder_name", "id_reference", "note",
                ]))
            if path == "/api/redeem":
                return s.redeem_coupon(
                    body["ticket_no"], body["secret"], **_pick(body, ["counter_id", "benefit"])
                )

            if m := re.fullmatch(r"/api/segments/([^/]+)/witness", path):
                return s.update_segment_witness(m.group(1), **_pick(body, [
                    "witness_scope", "reprint_confirmed", "machine_ids",
                    "note", "confirmation_ref",
                ]))
            if m := re.fullmatch(r"/api/segments/([^/]+)/confirm-reprint", path):
                return s.confirm_reprint_from_witnesses(m.group(1))
            if m := re.fullmatch(r"/api/replacements/([^/]+)/complete", path):
                return s.complete_replacement_order(
                    m.group(1), body["new_stack_id"], body["new_ticket_no"]
                )

            # ---- underwriting claim office ----
            if path == "/api/office/reset":
                office.reset_office()
                return {"reset": True}
            if path == "/api/office/settlement-service":
                return office.select_settlement_service(
                    body["settlement_service_code"],
                    reason=body.get("reason", ""),
                    office_id=body.get("office_id", "OFFICE-MAIN"),
                )
            if path == "/api/office/contract":
                return office.register_joint_contract(**_pick(body, [
                    "contract_id", "common_guarantee_account_id",
                    "common_guarantee_balance", "party_ids", "note",
                ]))
            if path == "/api/office/parties":
                return office.register_party(
                    body["party_id"],
                    name=body["name"],
                    machine_id=body["machine_id"],
                    deposit_account_id=body["deposit_account_id"],
                    deposit_balance=body["deposit_balance"],
                    contract_id=body["contract_id"],
                )
            if path == "/api/office/fund":
                return office.register_simulated_fund(body.get("account_id", "ACCT-SIM-FUND"))
            if path == "/api/office/coverage":
                return office.add_coverage(
                    body["coverage_id"],
                    scope_name=body["scope_name"],
                    public_refs=body.get("public_refs", []),
                )
            if path == "/api/office/payees":
                return office.add_payee(
                    body["payee_id"],
                    name=body["name"],
                    eligible=body.get("eligible", True),
                    note=body.get("note", ""),
                )
            if m := re.fullmatch(r"/api/office/payees/([^/]+)/eligibility", path):
                return office.set_payee_eligibility(
                    m.group(1), bool(body["eligible"]), note=body.get("note", "")
                )
            if path == "/api/office/claims":
                return office.submit_claim(**_pick(body, [
                    "claim_ref", "claim_kind", "payee_id", "coverage_id", "amount",
                    "slot_no", "ticket_no", "material_lot_id", "stack_id", "receipt_id",
                    "loss_evidence_confirmed", "loss_occurred_at", "counter_due_at",
                    "urgent", "allowed_funding",
                ]))
            if m := re.fullmatch(r"/api/office/claims/([^/]+)/investigation", path):
                return office.record_investigation(
                    m.group(1), **_pick(body, [
                        "slot_no", "finding", "evidence_refs", "note",
                        "responsible_party_id", "loss_before_delivery",
                    ])
                )
            if m := re.fullmatch(r"/api/office/slots/([0-9]+)/process", path):
                return office.process_slot(int(m.group(1)))
            if path == "/api/office/demo/seed":
                return _seed_office_drill(office, service, body)

            raise CouponError(f"unknown API route: {path}")

    return ThreadingHTTPServer((host, port), Handler)


def _pick(body: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    return {k: body[k] for k in keys if k in body}


def _seed_office_drill(
    office: ClaimOffice, service: CouponService, body: dict[str, Any]
) -> dict[str, Any]:
    """Build the three-slot claim-office drill on top of the coupon incident.

    Public references only; no coupon secret or fingerprint is passed in.
    """
    from datetime import datetime, timedelta

    from .insurance.scenario import run_three_slot_drill
    from .insurance.service import COMMON_GUARANTEE_FIRST, SETTLEMENT_SERVICES

    if body.get("reset", True):
        office.reset_office()
    settlement = body.get("settlement_service_code", COMMON_GUARANTEE_FIRST)
    if settlement not in SETTLEMENT_SERVICES:
        raise CouponError(
            f"unknown settlement service: {settlement}",
        )
    receipt = service.conn.execute(
        "SELECT receipt_id, received_at FROM counter_receipts "
        "WHERE original_stack_id='STACK-A-RESERVED' ORDER BY rowid LIMIT 1"
    ).fetchone()
    if receipt is None:
        raise CouponError("seed the coupon demo incident first: /api/demo/seed")
    received_at = datetime.fromisoformat(receipt["received_at"])
    if body.get("pre_delivery_loss"):
        # Acceptance variant: the loss precedes delivery/counter receipt.
        default_loss = (received_at - timedelta(hours=3)).isoformat(timespec="seconds")
    else:
        default_loss = (received_at + timedelta(hours=6)).isoformat(timespec="seconds")
    loss_occurred_at = body.get("loss_occurred_at", default_loss)
    morning_deadline = body.get(
        "morning_deadline",
        (received_at + timedelta(days=1, hours=2)).isoformat(timespec="seconds"),
    )
    ticket_no = body.get("ticket_no", "A-RES-003")
    return run_three_slot_drill(
        office,
        settlement_service=settlement,
        receipt_id=receipt["receipt_id"],
        loss_occurred_at=loss_occurred_at,
        morning_deadline=morning_deadline,
        ticket_no=ticket_no,
        selection_reason=body.get(
            "selection_reason", "网页演练选定该结算服务；划款凭据保留选择证据"
        ),
    )
