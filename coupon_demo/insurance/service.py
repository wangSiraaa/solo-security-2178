"""Underwriting claim office service.

The office is deliberately separate from :class:`CouponService`: it owns its
coverage scope, eligible payees, guarantee deposits and money ledger. It reads
the coupon service only for public custody/provenance facts (receipts,
handoffs, corrections, public ticket status) and never accepts, stores or
returns a coupon scratch code or its HMAC fingerprint.

Two settlement services are offered; an office selects exactly one and every
disbursement voucher records the selected code plus the evidence that drove
the decision, so the choice is auditable from the payment record:

* ``common_guarantee_first``: while the two parties cannot be distinguished,
  an urgent counter claim with formal loss proof is paid out of the joint
  guarantee, a subrogation receivable is kept, and the responsible party's
  own deposit replenishes the joint guarantee once attribution is proven.
* ``responsible_deposit_first``: a claim is only paid once a responsible
  party can be proven, directly from that party's own deposit; unattributed
  applications are retained as open to-dos. Obligations whose contract only
  permits the joint guarantee (e.g. the emergency repair) still settle from
  it and may be recorded as owed when it is exhausted.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

from ..service import CouponError, new_id, now_iso
from .store import INSURANCE_SCHEMA, INSURANCE_TABLES

COMMON_GUARANTEE_FIRST = "common_guarantee_first"
RESPONSIBLE_DEPOSIT_FIRST = "responsible_deposit_first"
SETTLEMENT_SERVICES = {
    COMMON_GUARANTEE_FIRST: "共同担保先行，定责后向责任方追偿补足",
    RESPONSIBLE_DEPOSIT_FIRST: "责任方保证金先行，未归责申请留办",
}


class ClaimOfficeError(CouponError):
    code = "claim_office_error"


class OfficeValidationError(ClaimOfficeError):
    code = "office_validation_error"


class OfficeNotFoundError(ClaimOfficeError):
    code = "office_not_found"
    http_status = 404


class OfficeConflictError(ClaimOfficeError):
    code = "office_conflict"
    http_status = 409


class OfficeEligibilityError(ClaimOfficeError):
    code = "office_eligibility_blocked"
    http_status = 409


def _loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


class ClaimOffice:
    def __init__(self, conn: sqlite3.Connection, coupon_service: Any | None = None) -> None:
        self.conn = conn
        self.coupon = coupon_service
        self.lock = threading.RLock()
        self.conn.executescript(INSURANCE_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        # The connection is owned by the shared Store; the office only closes
        # it when nothing else wraps it. Callers using CouponService keep
        # ownership on the service and call its close().
        pass

    def reset_office(self) -> None:
        with self.lock:
            with self.conn:
                for table in INSURANCE_TABLES:
                    self.conn.execute(f"DELETE FROM {table}")
                self.conn.execute(
                    "DELETE FROM sqlite_sequence WHERE name='ins_audit_events'"
                )

    # ---------- audit / helpers ----------

    def _audit(
        self,
        event_type: str,
        aggregate_type: str = "",
        aggregate_id: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO ins_audit_events
               (event_type, aggregate_type, aggregate_id, detail_json, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                event_type,
                aggregate_type,
                aggregate_id,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
                now_iso(),
            ),
        )

    def _get_row(self, table: str, key_column: str, key: str) -> sqlite3.Row:
        row = self.conn.execute(
            f"SELECT * FROM {table} WHERE {key_column} = ?", (key,)
        ).fetchone()
        if row is None:
            raise OfficeNotFoundError(f"{table} not found: {key}")
        return row

    def _config_row(self) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM ins_office_config ORDER BY rowid LIMIT 1"
        ).fetchone()
        if row is None:
            raise OfficeValidationError(
                "office has not selected a settlement service yet",
                details={"choose_from": sorted(SETTLEMENT_SERVICES)},
            )
        return row

    def get_settlement_service(self) -> dict[str, Any]:
        row = self._config_row()
        return {
            "settlement_service_code": row["settlement_service_code"],
            "settlement_service_name": row["settlement_service_name"],
            "selection_reason": row["selection_reason"],
            "selected_at": row["selected_at"],
        }

    def select_settlement_service(
        self, code: str, *, reason: str = "", office_id: str = "OFFICE-MAIN"
    ) -> dict[str, Any]:
        if code not in SETTLEMENT_SERVICES:
            raise OfficeValidationError(
                f"unknown settlement service: {code}",
                details={"choose_from": sorted(SETTLEMENT_SERVICES)},
            )
        with self.lock, self.conn:
            existing = self.conn.execute(
                "SELECT * FROM ins_office_config ORDER BY rowid LIMIT 1"
            ).fetchone()
            if existing is not None:
                raise OfficeConflictError(
                    "settlement service already selected; an office delivers exactly one",
                    details={
                        "selected": existing["settlement_service_code"],
                        "requested": code,
                    },
                )
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_office_config
                   (office_id, settlement_service_code, settlement_service_name,
                    selection_reason, selected_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (office_id, code, SETTLEMENT_SERVICES[code], reason, ts),
            )
            self._audit(
                "settlement_service_selected",
                "office",
                office_id,
                {"settlement_service_code": code, "reason": reason},
            )
        return self.get_settlement_service()

    def _post_ledger(
        self,
        account_id: str,
        direction: str,
        amount: int,
        reason: str,
        ref_type: str,
        ref_id: str,
        slot_no: int | None,
    ) -> str:
        entry_id = new_id("LED")
        self.conn.execute(
            """INSERT INTO ins_ledger_entries
               (entry_id, account_id, direction, amount, reason, ref_type,
                ref_id, slot_no, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entry_id,
                account_id,
                direction,
                amount,
                reason,
                ref_type,
                ref_id,
                slot_no,
                now_iso(),
            ),
        )
        return entry_id

    def account_balance(self, account_id: str) -> int:
        row = self.conn.execute(
            """SELECT COALESCE(SUM(
                 CASE direction WHEN 'credit' THEN amount ELSE -amount END
               ), 0) AS balance
               FROM ins_ledger_entries WHERE account_id=?""",
            (account_id,),
        ).fetchone()
        return int(row["balance"])

    def get_account(self, account_id: str) -> dict[str, Any]:
        row = self._get_row("ins_accounts", "account_id", account_id)
        out = dict(row)
        out["balance"] = self.account_balance(account_id)
        return out

    def list_accounts(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT account_id FROM ins_accounts ORDER BY account_kind, account_id"
        ).fetchall()
        return [self.get_account(r["account_id"]) for r in rows]

    # ---------- office setup: contract, parties, coverage, payees, fund ----------

    def register_joint_contract(
        self,
        *,
        contract_id: str,
        common_guarantee_account_id: str,
        common_guarantee_balance: int,
        party_ids: list[str],
        note: str = "同一份连带保管约定：分不清最终责任前可先从共同担保金赔付",
    ) -> dict[str, Any]:
        if not party_ids:
            raise OfficeValidationError("joint contract needs at least one party")
        if common_guarantee_balance < 0:
            raise OfficeValidationError("opening balance cannot be negative")
        with self.lock, self.conn:
            if self.conn.execute(
                "SELECT 1 FROM ins_custody_contracts WHERE contract_id=?",
                (contract_id,),
            ).fetchone():
                raise OfficeConflictError(f"contract already exists: {contract_id}")
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_accounts
                   (account_id, account_kind, owner_party_id, currency, created_at)
                   VALUES (?, 'common_guarantee', NULL, 'CNY', ?)""",
                (common_guarantee_account_id, ts),
            )
            self._post_ledger(
                common_guarantee_account_id,
                "credit",
                common_guarantee_balance,
                "共同担保金开户存入",
                "contract",
                contract_id,
                None,
            )
            self.conn.execute(
                """INSERT INTO ins_custody_contracts
                   (contract_id, kind, party_ids_json, common_guarantee_account_id,
                    allows_payment_before_attribution, note, created_at)
                   VALUES (?, 'joint_and_several_custody', ?, ?, 1, ?, ?)""",
                (
                    contract_id,
                    json.dumps(party_ids, ensure_ascii=False),
                    common_guarantee_account_id,
                    note,
                    ts,
                ),
            )
            self._audit(
                "joint_contract_registered",
                "contract",
                contract_id,
                {
                    "party_ids": party_ids,
                    "common_guarantee_account_id": common_guarantee_account_id,
                    "opening_balance": common_guarantee_balance,
                },
            )
        return dict(self._get_row("ins_custody_contracts", "contract_id", contract_id))

    def register_party(
        self,
        party_id: str,
        *,
        name: str,
        machine_id: str,
        deposit_account_id: str,
        deposit_balance: int,
        contract_id: str,
    ) -> dict[str, Any]:
        if deposit_balance < 0:
            raise OfficeValidationError("opening deposit cannot be negative")
        with self.lock, self.conn:
            self._get_row("ins_custody_contracts", "contract_id", contract_id)
            if self.conn.execute(
                "SELECT 1 FROM ins_parties WHERE party_id=?", (party_id,)
            ).fetchone():
                raise OfficeConflictError(f"party already exists: {party_id}")
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_accounts
                   (account_id, account_kind, owner_party_id, currency, created_at)
                   VALUES (?, 'party_deposit', ?, 'CNY', ?)""",
                (deposit_account_id, party_id, ts),
            )
            self._post_ledger(
                deposit_account_id,
                "credit",
                deposit_balance,
                f"{name} 单独保证金开户存入",
                "party",
                party_id,
                None,
            )
            self.conn.execute(
                """INSERT INTO ins_parties
                   (party_id, name, machine_id, deposit_account_id, contract_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (party_id, name, machine_id, deposit_account_id, contract_id, ts),
            )
            self._audit(
                "party_registered",
                "party",
                party_id,
                {"machine_id": machine_id, "deposit_balance": deposit_balance},
            )
        return dict(self._get_row("ins_parties", "party_id", party_id))

    def register_simulated_fund(
        self, account_id: str = "ACCT-SIM-FUND"
    ) -> dict[str, Any]:
        """The umbrella simulated money account: total outstanding guarantees.

        Every opening guarantee deposit is mirrored here, and every actual
        disbursement debits it, so its balance always equals the sum of the
        still-available common + party guarantee balances.
        """
        with self.lock, self.conn:
            if self.conn.execute(
                "SELECT 1 FROM ins_accounts WHERE account_id=?", (account_id,)
            ).fetchone():
                raise OfficeConflictError(f"fund account already exists: {account_id}")
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_accounts
                   (account_id, account_kind, owner_party_id, currency, created_at)
                   VALUES (?, 'simulated_fund', NULL, 'CNY', ?)""",
                (account_id, ts),
            )
            total = 0
            for acct in self.conn.execute(
                "SELECT account_id FROM ins_accounts WHERE account_kind IN ('common_guarantee','party_deposit')"
            ).fetchall():
                total += self.account_balance(acct["account_id"])
            if total:
                self._post_ledger(
                    account_id,
                    "credit",
                    total,
                    "模拟资金账：映射已存入共同/单独担保金总额",
                    "fund",
                    account_id,
                    None,
                )
            self._audit("simulated_fund_registered", "account", account_id, {"total": total})
        return self.get_account(account_id)

    def add_coverage(
        self,
        coverage_id: str,
        *,
        scope_name: str,
        public_refs: list[str],
    ) -> dict[str, Any]:
        with self.lock, self.conn:
            if self.conn.execute(
                "SELECT 1 FROM ins_coverage WHERE coverage_id=?", (coverage_id,)
            ).fetchone():
                raise OfficeConflictError(f"coverage already exists: {coverage_id}")
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_coverage
                   (coverage_id, scope_name, public_refs_json, active, created_at)
                   VALUES (?, ?, ?, 1, ?)""",
                (coverage_id, scope_name, json.dumps(public_refs, ensure_ascii=False), ts),
            )
            self._audit(
                "coverage_added",
                "coverage",
                coverage_id,
                {"scope_name": scope_name, "public_refs": public_refs},
            )
        return dict(self._get_row("ins_coverage", "coverage_id", coverage_id))

    def add_payee(
        self,
        payee_id: str,
        *,
        name: str,
        eligible: bool = True,
        note: str = "",
    ) -> dict[str, Any]:
        with self.lock, self.conn:
            if self.conn.execute(
                "SELECT 1 FROM ins_payees WHERE payee_id=?", (payee_id,)
            ).fetchone():
                raise OfficeConflictError(f"payee already exists: {payee_id}")
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_payees
                   (payee_id, name, eligible, eligibility_note, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (payee_id, name, 1 if eligible else 0, note, ts),
            )
            self._audit("payee_added", "payee", payee_id, {"eligible": bool(eligible)})
        return dict(self._get_row("ins_payees", "payee_id", payee_id))

    def set_payee_eligibility(self, payee_id: str, eligible: bool, *, note: str = "") -> dict[str, Any]:
        with self.lock, self.conn:
            self._get_row("ins_payees", "payee_id", payee_id)
            self.conn.execute(
                "UPDATE ins_payees SET eligible=?, eligibility_note=? WHERE payee_id=?",
                (1 if eligible else 0, note, payee_id),
            )
            self._audit(
                "payee_eligibility_changed",
                "payee",
                payee_id,
                {"eligible": eligible, "note": note},
            )
        return dict(self._get_row("ins_payees", "payee_id", payee_id))

    # ---------- public custody facts (no secrets) ----------

    def receipt_custody_view(self, receipt_id: str | None) -> dict[str, Any]:
        """Where a receipt points now, what it proved before correction, and
        the handoff/correction chain. Public identifiers only."""
        if self.coupon is None or not receipt_id:
            return {"receipt_id": receipt_id, "available": False}
        row = self.coupon.conn.execute(
            "SELECT * FROM counter_receipts WHERE receipt_id=?",
            (receipt_id,),
        ).fetchone()
        if row is None:
            return {"receipt_id": receipt_id, "available": False}
        current = dict(row)
        stack_id = row["stack_id"]
        stack = self.coupon.conn.execute(
            "SELECT stack_id, machine_id, custody_status, provenance_status, segment_id FROM stacks WHERE stack_id=?",
            (stack_id,),
        ).fetchone()
        handoffs = [
            dict(r)
            for r in self.coupon.conn.execute(
                "SELECT handoff_id, from_party, to_party, complete, created_at, completed_at FROM handoffs WHERE stack_id=? ORDER BY rowid",
                (stack_id,),
            ).fetchall()
        ]
        corrections = [
            {
                "correction_id": r["correction_id"],
                "kind": r["kind"],
                "summary": r["summary"],
                "before": _loads(r["before_json"], {}),
                "after": _loads(r["after_json"], {}),
                "created_at": r["created_at"],
            }
            for r in self.coupon.conn.execute(
                "SELECT * FROM corrections WHERE aggregate_type='receipt' AND aggregate_id=? ORDER BY rowid",
                (receipt_id,),
            ).fetchall()
        ]
        return {
            "receipt_id": receipt_id,
            "available": True,
            "current_pointer": {
                "stack_id": current["stack_id"],
                "counter_id": current["counter_id"],
                "status": current["status"],
                "received_at": current["received_at"],
            },
            "historical_pointer": {
                "original_stack_id": current["original_stack_id"] or current["stack_id"],
                "retarget_reason": current["retarget_reason"],
                "correction_id": current["correction_id"],
            },
            "current_stack": dict(stack) if stack else None,
            "handoffs": handoffs,
            "receipt_corrections": corrections,
        }

    def _loss_is_before_delivery(
        self, receipt_id: str | None, loss_occurred_at: str | None
    ) -> bool:
        if not loss_occurred_at or not receipt_id or self.coupon is None:
            return False
        receipt = self.coupon.conn.execute(
            "SELECT received_at FROM counter_receipts WHERE receipt_id=?",
            (receipt_id,),
        ).fetchone()
        if receipt is None or not receipt["received_at"]:
            return False
        # Both are ISO-8601 UTC strings; lexicographic order is chronological.
        return loss_occurred_at < receipt["received_at"]

    # ---------- claim intake ----------

    def submit_claim(
        self,
        *,
        claim_ref: str,
        claim_kind: str,
        payee_id: str,
        coverage_id: str,
        amount: int,
        slot_no: int,
        ticket_no: str | None = None,
        material_lot_id: str | None = None,
        stack_id: str | None = None,
        receipt_id: str | None = None,
        loss_evidence_confirmed: bool = False,
        loss_occurred_at: str | None = None,
        counter_due_at: str | None = None,
        urgent: bool = False,
        allowed_funding: str = "any",
    ) -> dict[str, Any]:
        if amount <= 0:
            raise OfficeValidationError("claim amount must be positive")
        if claim_kind not in ("counter_loss", "emergency_repair"):
            raise OfficeValidationError("claim_kind must be counter_loss or emergency_repair")
        if allowed_funding not in ("any", "common_guarantee_only"):
            raise OfficeValidationError("allowed_funding must be any or common_guarantee_only")
        with self.lock, self.conn:
            duplicate = self.conn.execute(
                "SELECT * FROM ins_claims WHERE claim_ref=?", (claim_ref,)
            ).fetchone()
            if duplicate is not None:
                # Idempotent intake: re-submission returns the existing claim
                # and never creates a second payable.
                existing = self.get_claim(duplicate["claim_id"])
                existing["resubmitted"] = True
                return existing
            coverage = self._get_row("ins_coverage", "coverage_id", coverage_id)
            if not coverage["active"]:
                raise OfficeEligibilityError("coverage scope is not active")
            payee = self._get_row("ins_payees", "payee_id", payee_id)
            if not payee["eligible"]:
                raise OfficeEligibilityError(
                    "payee is not eligible under this office",
                    details={"payee_id": payee_id, "note": payee["eligibility_note"]},
                )

            # A benefit the counter already honored stays in the original
            # ledger; the same loss cannot be claimed through the office.
            if ticket_no and self.coupon is not None:
                coupon_row = self.coupon.conn.execute(
                    "SELECT ticket_no, status, redemption_id FROM coupons WHERE ticket_no=?",
                    (ticket_no,),
                ).fetchone()
                if coupon_row is not None and coupon_row["status"] == "redeemed":
                    raise OfficeConflictError(
                        "该券福利先前已在柜台正常兑付，留在原账，不能借事故重领",
                        details={
                            "ticket_no": ticket_no,
                            "redemption_id": coupon_row["redemption_id"],
                        },
                    )

            claim_id = new_id("CLM")
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_claims
                   (claim_id, claim_ref, claim_kind, payee_id, coverage_id, amount,
                    ticket_no, material_lot_id, stack_id, receipt_id,
                    loss_evidence_confirmed, loss_occurred_at, counter_due_at,
                    urgent, allowed_funding, status, responsible_party_id,
                    current_investigation_id, denial_reason, created_slot,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           'received', '', NULL, '', ?, ?, ?)""",
                (
                    claim_id,
                    claim_ref,
                    claim_kind,
                    payee_id,
                    coverage_id,
                    amount,
                    ticket_no,
                    material_lot_id,
                    stack_id,
                    receipt_id,
                    1 if loss_evidence_confirmed else 0,
                    loss_occurred_at,
                    counter_due_at,
                    1 if urgent else 0,
                    allowed_funding,
                    slot_no,
                    ts,
                    ts,
                ),
            )
            self._audit(
                "claim_submitted",
                "claim",
                claim_id,
                {
                    "claim_ref": claim_ref,
                    "claim_kind": claim_kind,
                    "amount": amount,
                    "loss_evidence_confirmed": bool(loss_evidence_confirmed),
                    "ticket_no": ticket_no,
                    "receipt_id": receipt_id,
                },
            )
        return self.get_claim(claim_id)

    def get_claim(self, claim_id: str) -> dict[str, Any]:
        row = self._get_row("ins_claims", "claim_id", claim_id)
        out = dict(row)
        out["loss_evidence_confirmed"] = bool(row["loss_evidence_confirmed"])
        out["urgent"] = bool(row["urgent"])
        out["investigations"] = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM ins_investigations WHERE claim_id=? ORDER BY rowid",
                (claim_id,),
            ).fetchall()
        ]
        for item in out["investigations"]:
            item["loss_before_delivery"] = bool(item["loss_before_delivery"])
            item["evidence_refs"] = _loads(item["evidence_refs_json"], [])
            item["custody_view"] = _loads(item["custody_view_json"], {})
            del item["evidence_refs_json"]
            del item["custody_view_json"]
        out["disbursements"] = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM ins_disbursements WHERE claim_id=? ORDER BY rowid",
                (claim_id,),
            ).fetchall()
        ]
        for d in out["disbursements"]:
            d["decision_evidence"] = _loads(d.pop("decision_evidence_json"), {})
        out["obligations"] = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM ins_obligations WHERE claim_id=? ORDER BY rowid",
                (claim_id,),
            ).fetchall()
        ]
        return out

    def _find_party_for_machine(self, machine_id: str | None) -> str:
        if not machine_id:
            return ""
        row = self.conn.execute(
            "SELECT party_id FROM ins_parties WHERE machine_id=?",
            (machine_id,),
        ).fetchone()
        return row["party_id"] if row else ""

    # ---------- investigation / attribution ----------

    def record_investigation(
        self,
        claim_id: str,
        *,
        slot_no: int,
        finding: str,
        evidence_refs: list[str],
        note: str = "",
        responsible_party_id: str | None = None,
        loss_before_delivery: bool = False,
    ) -> dict[str, Any]:
        if finding not in ("unattributed", "attributed", "claimant_ineligible"):
            raise OfficeValidationError(
                "finding must be unattributed, attributed or claimant_ineligible"
            )
        with self.lock, self.conn:
            claim = self._get_row("ins_claims", "claim_id", claim_id)
            receipt_view = self.receipt_custody_view(claim["receipt_id"])
            before_delivery = bool(
                loss_before_delivery
                or self._loss_is_before_delivery(
                    claim["receipt_id"], claim["loss_occurred_at"]
                )
            )
            party_id = responsible_party_id or ""
            if finding == "attributed" and not party_id:
                # Derive custody from the public stack/machine facts the
                # historical delivery materials now establish.
                stack = receipt_view.get("current_stack")
                party_id = self._find_party_for_machine(
                    stack.get("machine_id") if stack else None
                )
                if not party_id:
                    raise OfficeValidationError(
                        "cannot attribute: no party maps to the stack's machine",
                        details={"receipt_view": receipt_view},
                    )
                self._get_row("ins_parties", "party_id", party_id)
            if finding == "claimant_ineligible":
                party_id = ""

            investigation_id = new_id("INV")
            ts = now_iso()
            self.conn.execute(
                """INSERT INTO ins_investigations
                   (investigation_id, claim_id, slot_no, receipt_id, finding,
                    responsible_party_id, loss_before_delivery, evidence_refs_json,
                    custody_view_json, note, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    investigation_id,
                    claim_id,
                    slot_no,
                    claim["receipt_id"],
                    finding,
                    party_id,
                    1 if before_delivery else 0,
                    json.dumps(evidence_refs, ensure_ascii=False),
                    json.dumps(receipt_view, ensure_ascii=False, sort_keys=True),
                    note,
                    ts,
                ),
            )

            new_status = claim["status"]
            denial_reason = claim["denial_reason"]
            if finding == "claimant_ineligible" or (
                before_delivery and finding == "attributed"
            ):
                # Re-adjudication with the loss time placed before delivery:
                # only this applicant's qualification is canceled; no money
                # moves even if accounts still hold balances.
                new_status = "denied"
                denial_reason = (
                    "还原证据后认定损失发生在交割/柜台签收之前，"
                    "取消该申请人的受偿资格；账有余额也不得划款"
                )
            elif finding == "attributed":
                # A claim already advanced by the joint guarantee keeps its
                # paid-pending-attribution state; the investigation only now
                # records which party must replenish the guarantee. A fresh,
                # not-yet-paid claim becomes attributed and awaits payment.
                if claim["status"] != "paid_by_common_pending_attribution":
                    new_status = "attributed"
            else:
                if claim["status"] not in ("paid", "paid_by_common_pending_attribution"):
                    new_status = "under_investigation"
            self.conn.execute(
                """UPDATE ins_claims
                   SET status=?, responsible_party_id=?, current_investigation_id=?,
                       denial_reason=?, updated_at=?
                   WHERE claim_id=?""",
                (new_status, party_id, investigation_id, denial_reason, ts, claim_id),
            )
            self._audit(
                "investigation_recorded",
                "claim",
                claim_id,
                {
                    "investigation_id": investigation_id,
                    "slot_no": slot_no,
                    "finding": finding,
                    "responsible_party_id": party_id,
                    "loss_before_delivery": before_delivery,
                    "evidence_refs": evidence_refs,
                },
            )
        return self.get_claim(claim_id)

    # ---------- money movement ----------

    def _disburse(
        self,
        *,
        claim: sqlite3.Row,
        slot_no: int,
        funding_account_id: str,
        funding_kind: str,
        service_code: str,
        decision_evidence: dict[str, Any],
        fund_account_id: str,
        reason: str,
    ) -> str:
        amount = claim["amount"]
        if self.account_balance(funding_account_id) < amount:
            raise OfficeConflictError(
                "guarantee account has insufficient balance",
                details={"account_id": funding_account_id, "amount": amount},
            )
        disbursement_id = new_id("DSB")
        payment_ref = f"PAY-{claim['claim_ref']}-S{slot_no}"
        ts = now_iso()
        self.conn.execute(
            """INSERT INTO ins_disbursements
               (disbursement_id, claim_id, slot_no, payee_id, amount,
                funding_account_id, funding_kind, payment_ref,
                settlement_service_code, decision_evidence_json, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'posted', ?)""",
            (
                disbursement_id,
                claim["claim_id"],
                slot_no,
                claim["payee_id"],
                amount,
                funding_account_id,
                funding_kind,
                payment_ref,
                service_code,
                json.dumps(decision_evidence, ensure_ascii=False, sort_keys=True),
                ts,
            ),
        )
        self._post_ledger(
            funding_account_id,
            "debit",
            amount,
            reason,
            "disbursement",
            disbursement_id,
            slot_no,
        )
        self._post_ledger(
            fund_account_id,
            "debit",
            amount,
            f"模拟资金账实际出账：{payment_ref}",
            "disbursement",
            disbursement_id,
            slot_no,
        )
        self._audit(
            "disbursement_posted",
            "disbursement",
            disbursement_id,
            {
                "claim_id": claim["claim_id"],
                "payment_ref": payment_ref,
                "amount": amount,
                "funding_account_id": funding_account_id,
                "funding_kind": funding_kind,
            },
        )
        return disbursement_id

    def _fund_account_id(self) -> str:
        row = self.conn.execute(
            "SELECT account_id FROM ins_accounts WHERE account_kind='simulated_fund' LIMIT 1"
        ).fetchone()
        if row is None:
            raise OfficeValidationError("simulated fund account is not registered")
        return row["account_id"]

    def _common_account(self, contract_id: str | None = None) -> tuple[str, str]:
        if contract_id:
            contract = self._get_row("ins_custody_contracts", "contract_id", contract_id)
            return contract["common_guarantee_account_id"], contract["contract_id"]
        contract = self.conn.execute(
            "SELECT * FROM ins_custody_contracts ORDER BY rowid LIMIT 1"
        ).fetchone()
        if contract is None:
            raise OfficeValidationError("no joint custody contract registered")
        return contract["common_guarantee_account_id"], contract["contract_id"]

    def _add_obligation(
        self,
        *,
        claim_id: str,
        amount: int,
        kind: str,
        slot_no: int,
        allowed_funding: str,
        responsible_party_id: str = "",
        note: str = "",
    ) -> str:
        obligation_id = new_id("OBL")
        self.conn.execute(
            """INSERT INTO ins_obligations
               (obligation_id, claim_id, amount, kind, status, allowed_funding,
                responsible_party_id, created_slot, settled_at, note, created_at)
               VALUES (?, ?, ?, ?, 'owed', ?, ?, ?, NULL, ?, ?)""",
            (
                obligation_id,
                claim_id,
                amount,
                kind,
                allowed_funding,
                responsible_party_id,
                slot_no,
                note,
                now_iso(),
            ),
        )
        self._audit(
            "obligation_recorded",
            "obligation",
            obligation_id,
            {"claim_id": claim_id, "kind": kind, "amount": amount, "slot_no": slot_no},
        )
        return obligation_id

    def _settle_obligation(
        self, obligation: sqlite3.Row, slot_no: int, service_code: str
    ) -> None:
        amount = obligation["amount"]
        if obligation["kind"] == "subrogation_receivable":
            # A subrogation receivable can only land on a party after the
            # investigation attributes the loss; before then it stays owed.
            if not obligation["responsible_party_id"]:
                return
            # Responsible party's own deposit replenishes the joint guarantee.
            party = self._get_row("ins_parties", "party_id", obligation["responsible_party_id"])
            deposit_account = party["deposit_account_id"]
            common_account, _ = self._common_account()
            if self.account_balance(deposit_account) < amount:
                return  # leave owed; party deposit insufficient
            self._post_ledger(
                deposit_account,
                "debit",
                amount,
                "定责后由责任方单独保证金补足共同担保",
                "obligation",
                obligation["obligation_id"],
                slot_no,
            )
            self._post_ledger(
                common_account,
                "credit",
                amount,
                "共同担保收到责任方追偿款",
                "obligation",
                obligation["obligation_id"],
                slot_no,
            )
        else:  # common_guarantee_debt
            common_account, _ = self._common_account()
            if self.account_balance(common_account) < amount:
                return  # still cannot be paid; keep owed
            claim = self._get_row("ins_claims", "claim_id", obligation["claim_id"])
            # Settling an owed debt is an actual payment to the payee: post a
            # proper disbursement voucher (the UNIQUE(claim, slot) guard means
            # the same claim cannot be paid twice in this slot).
            already = self.conn.execute(
                "SELECT 1 FROM ins_disbursements WHERE claim_id=? AND slot_no=?",
                (claim["claim_id"], slot_no),
            ).fetchone()
            if already:
                return
            evidence = {
                "settlement_service_code": service_code,
                "claim_ref": claim["claim_ref"],
                "claim_kind": claim["claim_kind"],
                "amount": amount,
                "slot_no": slot_no,
                "rule": "common_guarantee_debt_settled_after_replenishment",
                "allowed_funding": "common_guarantee_only",
                "obligation_id": obligation["obligation_id"],
                "receipt_id": claim["receipt_id"],
                "material_lot_id": claim["material_lot_id"],
                "coverage_id": claim["coverage_id"],
            }
            self._disburse(
                claim=claim,
                slot_no=slot_no,
                funding_account_id=common_account,
                funding_kind="common_guarantee",
                service_code=service_code,
                decision_evidence=evidence,
                fund_account_id=self._fund_account_id(),
                reason="共同担保补足后清偿先前依法记欠的债务",
            )
            self.conn.execute(
                "UPDATE ins_claims SET status='paid', updated_at=? WHERE claim_id=?",
                (now_iso(), claim["claim_id"]),
            )
        self.conn.execute(
            "UPDATE ins_obligations SET status='settled', settled_at=? WHERE obligation_id=?",
            (now_iso(), obligation["obligation_id"]),
        )
        self._audit(
            "obligation_settled",
            "obligation",
            obligation["obligation_id"],
            {"kind": obligation["kind"], "amount": amount, "slot_no": slot_no},
        )

    def _settle_owed_obligations(self, slot_no: int, service_code: str) -> list[str]:
        settled: list[str] = []
        # Receivables first so the joint guarantee is replenished before the
        # common-only debts are paid.
        rows = self.conn.execute(
            """SELECT * FROM ins_obligations WHERE status='owed'
               ORDER BY CASE kind WHEN 'subrogation_receivable' THEN 0 ELSE 1 END, rowid"""
        ).fetchall()
        for row in rows:
            before = row["status"]
            self._settle_obligation(row, slot_no, service_code)
            after = self.conn.execute(
                "SELECT status FROM ins_obligations WHERE obligation_id=?",
                (row["obligation_id"],),
            ).fetchone()["status"]
            if before != after:
                settled.append(row["obligation_id"])
        return settled

    def _sync_procurement_voucher(
        self, claim: sqlite3.Row, slot_no: int, funded: bool
    ) -> None:
        row = self.conn.execute(
            "SELECT * FROM ins_procurement_vouchers WHERE claim_id=? AND slot_no=?",
            (claim["claim_id"], slot_no),
        ).fetchone()
        if row is None:
            return
        state = "funded" if funded else row["state"]
        self.conn.execute(
            "UPDATE ins_procurement_vouchers SET funded_before_deadline=?, state=? WHERE voucher_id=?",
            (1 if funded else 0, state, row["voucher_id"]),
        )

    def _ensure_procurement_voucher(self, claim: sqlite3.Row, slot_no: int) -> None:
        if claim["claim_kind"] != "counter_loss" or not claim["counter_due_at"]:
            return
        exists = self.conn.execute(
            "SELECT 1 FROM ins_procurement_vouchers WHERE claim_id=? AND slot_no=?",
            (claim["claim_id"], slot_no),
        ).fetchone()
        if exists:
            return
        self.conn.execute(
            """INSERT INTO ins_procurement_vouchers
               (voucher_id, claim_id, slot_no, morning_deadline,
                funded_before_deadline, state, note, created_at)
               VALUES (?, ?, ?, ?, 0, 'pending',
                       '当日上午补发采购凭证：到柜急单转款晚于该时点即错过', ?)""",
            (
                new_id("VCH"),
                claim["claim_id"],
                slot_no,
                claim["counter_due_at"],
                now_iso(),
            ),
        )

    def _mark_procurement_missed(self, claim: sqlite3.Row, slot_no: int) -> None:
        self.conn.execute(
            """UPDATE ins_procurement_vouchers
               SET state='missed', funded_before_deadline=0
               WHERE claim_id=? AND slot_no=? AND state='pending'""",
            (claim["claim_id"], slot_no),
        )

    def process_slot(self, slot_no: int) -> dict[str, Any]:
        """Settle every currently actionable claim for one time slot.

        Idempotent: running the slot again (or restarting the process and
        re-running it) posts no duplicate disbursement because each
        (claim, slot) pair can only have one disbursement.
        """
        config = self._config_row()
        service_code = config["settlement_service_code"]
        with self.lock, self.conn:
            already = self.conn.execute(
                "SELECT 1 FROM ins_slot_runs WHERE slot_no=?", (slot_no,)
            ).fetchone()
            fund_account = self._fund_account_id()
            common_account, contract_id = self._common_account()

            disbursed: list[str] = []
            obligations_added: list[str] = []
            vouchers_missed: list[str] = []

            # Once an investigation attributes a loss, point any receivable
            # created by an earlier joint-guarantee advance at the liable party.
            self.conn.execute(
                """UPDATE ins_obligations
                   SET responsible_party_id=(
                     SELECT c.responsible_party_id FROM ins_claims c
                     WHERE c.claim_id=ins_obligations.claim_id
                   )
                   WHERE kind='subrogation_receivable'
                     AND status='owed'
                     AND responsible_party_id=''
                     AND EXISTS (
                       SELECT 1 FROM ins_claims c
                       WHERE c.claim_id=ins_obligations.claim_id
                         AND c.responsible_party_id <> ''
                     )"""
            )

            claims = self.conn.execute(
                "SELECT rowid AS rid, * FROM ins_claims ORDER BY rowid"
            ).fetchall()
            # Proven counter claims at the counter outrank the repair payable.
            ordered = sorted(
                claims,
                key=lambda c: (
                    0 if c["claim_kind"] == "counter_loss" else 1,
                    c["rid"],
                ),
            )

            for claim in ordered:
                if claim["status"] == "denied":
                    # Even with money on hand, a disqualified applicant is
                    # never paid.
                    continue
                paid_in_slot = self.conn.execute(
                    "SELECT 1 FROM ins_disbursements WHERE claim_id=? AND slot_no=?",
                    (claim["claim_id"], slot_no),
                ).fetchone()
                if paid_in_slot:
                    continue
                # Every claim is indemnified at most once, across all slots
                # and process restarts. If it already has any disbursement,
                # only its receivables/owed debts are reconciled by the
                # obligation sweep below; no second payment is posted.
                ever_paid = self.conn.execute(
                    "SELECT 1 FROM ins_disbursements WHERE claim_id=?",
                    (claim["claim_id"],),
                ).fetchone()
                if ever_paid:
                    continue
                self._ensure_procurement_voucher(claim, slot_no)
                amount = claim["amount"]
                evidence_base = {
                    "settlement_service_code": service_code,
                    "claim_ref": claim["claim_ref"],
                    "claim_kind": claim["claim_kind"],
                    "amount": amount,
                    "slot_no": slot_no,
                    "loss_evidence_confirmed": bool(claim["loss_evidence_confirmed"]),
                    "allowed_funding": claim["allowed_funding"],
                    "receipt_id": claim["receipt_id"],
                    "material_lot_id": claim["material_lot_id"],
                    "coverage_id": claim["coverage_id"],
                    "selection_reason": config["selection_reason"],
                }

                if claim["claim_kind"] == "counter_loss":
                    # Re-adjudication with the corrected receipt chain may
                    # place the loss before delivery/counter receipt. Such a
                    # loss is outside the joint custody coverage window: no
                    # advance is made, and the later investigation denies it.
                    pre_delivery = bool(
                        self.conn.execute(
                            """SELECT 1 FROM ins_investigations
                               WHERE claim_id=? AND loss_before_delivery=1""",
                            (claim["claim_id"],),
                        ).fetchone()
                    )
                    attributed_party = claim["responsible_party_id"]
                    if attributed_party:
                        if pre_delivery:
                            # Responsibility may be recorded for the file, but
                            # this applicant has no coverage; no money moves.
                            self._mark_procurement_missed(claim, slot_no)
                            vouchers_missed.append(claim["claim_id"])
                            continue
                        party = self._get_row("ins_parties", "party_id", attributed_party)
                        evidence = {
                            **evidence_base,
                            "rule": "attributed_responsible_party_deposit",
                            "responsible_party_id": attributed_party,
                            "investigation_id": claim["current_investigation_id"],
                        }
                        if self.account_balance(party["deposit_account_id"]) >= amount:
                            self._disburse(
                                claim=claim,
                                slot_no=slot_no,
                                funding_account_id=party["deposit_account_id"],
                                funding_kind="party_deposit",
                                service_code=service_code,
                                decision_evidence=evidence,
                                fund_account_id=fund_account,
                                reason=f"定责后由责任方 {attributed_party} 保证金赔付",
                            )
                            self.conn.execute(
                                "UPDATE ins_claims SET status='paid', updated_at=? WHERE claim_id=?",
                                (now_iso(), claim["claim_id"]),
                            )
                            disbursed.append(claim["claim_id"])
                            self._sync_procurement_voucher(claim, slot_no, True)
                            continue
                        # Insufficient party deposit: retain as to-do.
                        self._mark_procurement_missed(claim, slot_no)
                        vouchers_missed.append(claim["claim_id"])
                        continue

                    # Unattributed counter loss.
                    if pre_delivery:
                        # Outside custody coverage; hold the application for
                        # the re-adjudication rather than advancing funds.
                        self.conn.execute(
                            "UPDATE ins_claims SET status='under_investigation', updated_at=? WHERE claim_id=?",
                            (now_iso(), claim["claim_id"]),
                        )
                        self._mark_procurement_missed(claim, slot_no)
                        vouchers_missed.append(claim["claim_id"])
                        continue
                    if service_code == COMMON_GUARANTEE_FIRST:
                        if not claim["loss_evidence_confirmed"]:
                            # Contract allows leaving a to-do when proof is missing.
                            continue
                        evidence = {
                            **evidence_base,
                            "rule": "urgent_proven_claim_paid_from_common_guarantee_before_attribution",
                        }
                        if self.account_balance(common_account) >= amount:
                            self._disburse(
                                claim=claim,
                                slot_no=slot_no,
                                funding_account_id=common_account,
                                funding_kind="common_guarantee",
                                service_code=service_code,
                                decision_evidence=evidence,
                                fund_account_id=fund_account,
                                reason="责任分清前依连带约定用共同担保金先行赔付急单",
                            )
                            self.conn.execute(
                                "UPDATE ins_claims SET status='paid_by_common_pending_attribution', updated_at=? WHERE claim_id=?",
                                (now_iso(), claim["claim_id"]),
                            )
                            # Keep the receivable so the loss lands on the
                            # responsible party once attribution is proven.
                            obligations_added.append(
                                self._add_obligation(
                                    claim_id=claim["claim_id"],
                                    amount=amount,
                                    kind="subrogation_receivable",
                                    slot_no=slot_no,
                                    allowed_funding="party_deposit",
                                    note="共同担保先行赔付后保留的追偿债权，定责后落到责任方",
                                )
                            )
                            disbursed.append(claim["claim_id"])
                            self._sync_procurement_voucher(claim, slot_no, True)
                        else:
                            # Common guarantee exhausted: lawfully record the
                            # debt rather than overdraw.
                            obligations_added.append(
                                self._add_obligation(
                                    claim_id=claim["claim_id"],
                                    amount=amount,
                                    kind="common_guarantee_debt",
                                    slot_no=slot_no,
                                    allowed_funding="common_guarantee_only",
                                    note="共同担保余额不足，依法记欠",
                                )
                            )
                            self._mark_procurement_missed(claim, slot_no)
                            vouchers_missed.append(claim["claim_id"])
                        continue

                    # responsible_deposit_first: retain unattributed application.
                    self.conn.execute(
                        "UPDATE ins_claims SET status='pending_attribution', updated_at=? WHERE claim_id=?",
                        (now_iso(), claim["claim_id"]),
                    )
                    self._mark_procurement_missed(claim, slot_no)
                    vouchers_missed.append(claim["claim_id"])
                    continue

                # emergency_repair: contract permits common guarantee only.
                if claim["allowed_funding"] != "common_guarantee_only":
                    continue
                evidence = {
                    **evidence_base,
                    "rule": "approved_common_guarantee_only_payable_after_counter_claims",
                }
                if self.account_balance(common_account) >= amount:
                    self._disburse(
                        claim=claim,
                        slot_no=slot_no,
                        funding_account_id=common_account,
                        funding_kind="common_guarantee",
                        service_code=service_code,
                        decision_evidence=evidence,
                        fund_account_id=fund_account,
                        reason="已核准且只许共同担保支付的应急维修",
                    )
                    self.conn.execute(
                        "UPDATE ins_claims SET status='paid', updated_at=? WHERE claim_id=?",
                        (now_iso(), claim["claim_id"]),
                    )
                    disbursed.append(claim["claim_id"])
                else:
                    # Lawfully record the debt once; a later slot that still
                    # cannot pay it must not stack a duplicate obligation.
                    existing_debt = self.conn.execute(
                        """SELECT 1 FROM ins_obligations
                           WHERE claim_id=? AND kind='common_guarantee_debt' AND status='owed'""",
                        (claim["claim_id"],),
                    ).fetchone()
                    if not existing_debt:
                        obligations_added.append(
                            self._add_obligation(
                                claim_id=claim["claim_id"],
                                amount=amount,
                                kind="common_guarantee_debt",
                                slot_no=slot_no,
                                allowed_funding="common_guarantee_only",
                                note="应急维修：共同担保不足，依法记欠",
                            )
                        )

            settled_obligations = self._settle_owed_obligations(slot_no, service_code)

            if not already:
                self.conn.execute(
                    "INSERT INTO ins_slot_runs (slot_no, settlement_service_code, processed_at) VALUES (?, ?, ?)",
                    (slot_no, service_code, now_iso()),
                )
            self._audit(
                "slot_processed",
                "slot",
                str(slot_no),
                {
                    "disbursed_claims": disbursed,
                    "obligations_added": obligations_added,
                    "obligations_settled": settled_obligations,
                    "vouchers_missed": vouchers_missed,
                    "idempotent_rerun": bool(already),
                },
            )
        return self.slot_report(slot_no)

    # ---------- reads ----------

    def slot_report(self, slot_no: int) -> dict[str, Any]:
        accounts = self.list_accounts()
        vouchers = [
            {
                **dict(r),
                "funded_before_deadline": bool(r["funded_before_deadline"]),
            }
            for r in self.conn.execute(
                "SELECT * FROM ins_procurement_vouchers WHERE slot_no=? ORDER BY rowid",
                (slot_no,),
            ).fetchall()
        ]
        unpaid = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM ins_obligations WHERE status='owed' ORDER BY rowid"
            ).fetchall()
        ]
        disbursements = [
            {
                **dict(r),
                "decision_evidence": _loads(r["decision_evidence_json"], {}),
            }
            for r in self.conn.execute(
                "SELECT * FROM ins_disbursements WHERE slot_no=? ORDER BY rowid",
                (slot_no,),
            ).fetchall()
        ]
        for d in disbursements:
            del d["decision_evidence_json"]
        claims = [
            self.get_claim(r["claim_id"])
            for r in self.conn.execute(
                "SELECT claim_id FROM ins_claims WHERE created_slot<=? ORDER BY rowid",
                (slot_no,),
            ).fetchall()
        ]
        # Point-in-time status snapshot: which claims had already been paid by
        # the end of this slot, so a later slot's state changes do not rewrite
        # history when reading an earlier report.
        paid_by_slot = {
            r["claim_id"]
            for r in self.conn.execute(
                "SELECT DISTINCT claim_id FROM ins_disbursements WHERE slot_no<=?",
                (slot_no,),
            ).fetchall()
        }
        statuses_at_slot: dict[str, str] = {}
        for claim in claims:
            if claim["claim_id"] in paid_by_slot:
                statuses_at_slot[claim["claim_id"]] = (
                    "paid_by_common_pending_attribution"
                    if claim["status"] == "paid_by_common_pending_attribution"
                    else "paid"
                )
            else:
                # The status held at this slot before any later attribution.
                latest = self.conn.execute(
                    """SELECT finding FROM ins_investigations
                       WHERE claim_id=? AND slot_no<=? ORDER BY rowid DESC LIMIT 1""",
                    (claim["claim_id"], slot_no),
                ).fetchone()
                if latest is None:
                    statuses_at_slot[claim["claim_id"]] = "received"
                elif latest["finding"] == "unattributed":
                    # Unattributed counter losses are retained as open to-dos;
                    # the exact label follows the selected service.
                    statuses_at_slot[claim["claim_id"]] = (
                        "pending_attribution"
                        if self._config_row()["settlement_service_code"]
                        == RESPONSIBLE_DEPOSIT_FIRST
                        else "under_investigation"
                    )
                else:
                    statuses_at_slot[claim["claim_id"]] = claim["status"]
        return {
            "slot_no": slot_no,
            "settlement_service": self.get_settlement_service(),
            "accounts": accounts,
            "procurement_vouchers": vouchers,
            "unpaid_obligations": unpaid,
            "disbursements": disbursements,
            "claims": claims,
            "claim_statuses_at_slot": statuses_at_slot,
        }

    def get_office_state(self) -> dict[str, Any]:
        def all_rows(sql: str) -> list[dict[str, Any]]:
            return [dict(r) for r in self.conn.execute(sql).fetchall()]

        return {
            "settlement_service": (
                self.get_settlement_service()
                if self.conn.execute(
                    "SELECT 1 FROM ins_office_config"
                ).fetchone()
                else None
            ),
            "contracts": all_rows("SELECT * FROM ins_custody_contracts ORDER BY rowid"),
            "parties": all_rows("SELECT * FROM ins_parties ORDER BY rowid"),
            "coverage": all_rows("SELECT * FROM ins_coverage ORDER BY rowid"),
            "payees": all_rows("SELECT * FROM ins_payees ORDER BY rowid"),
            "accounts": self.list_accounts(),
            "claims": [
                self.get_claim(r["claim_id"])
                for r in self.conn.execute(
                    "SELECT claim_id FROM ins_claims ORDER BY rowid"
                ).fetchall()
            ],
            "obligations": all_rows("SELECT * FROM ins_obligations ORDER BY rowid"),
            "disbursements": [
                {
                    **dict(r),
                    "decision_evidence": _loads(r["decision_evidence_json"], {}),
                }
                for r in self.conn.execute(
                    "SELECT * FROM ins_disbursements ORDER BY rowid"
                ).fetchall()
            ],
            "procurement_vouchers": all_rows(
                "SELECT * FROM ins_procurement_vouchers ORDER BY rowid"
            ),
            "slot_runs": all_rows("SELECT * FROM ins_slot_runs ORDER BY slot_no"),
            "audit_events": all_rows(
                "SELECT * FROM ins_audit_events ORDER BY event_id DESC LIMIT 100"
            ),
        }
