from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from coupon_demo.insurance import (
    COMMON_GUARANTEE_FIRST,
    RESPONSIBLE_DEPOSIT_FIRST,
    ClaimOffice,
    ClaimOfficeError,
)
from coupon_demo.insurance.scenario import (
    ACCOUNT_A,
    ACCOUNT_B,
    CLAIM_LOSS,
    CLAIM_REPAIR,
    COMMON_ACCOUNT,
    COMMON_OPENING,
    DEPOSIT_A_OPENING,
    FUND_ACCOUNT,
    LOSS_AMOUNT,
    PARTY_A,
    REPAIR_AMOUNT,
    attribute_in_slot3,
    build_office,
    open_slot2_claims,
    run_three_slot_drill,
)
from coupon_demo.scenario import build_full_correction_demo
from coupon_demo.service import CouponService


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class InsuranceDrillBase(unittest.TestCase):
    # Subclasses override with the settlement service under test.
    SERVICE = COMMON_GUARANTEE_FIRST

    def setUp(self) -> None:
        self.service = CouponService(":memory:")
        build_full_correction_demo(self.service)
        self.office = ClaimOffice(self.service.conn, coupon_service=self.service)
        # A fresh in-memory connection per test still carries the ins_* schema;
        # clear any rows so office files never leak between test cases.
        self.office.reset_office()
        receipt_row = self.service.conn.execute(
            "SELECT receipt_id, received_at FROM counter_receipts "
            "WHERE original_stack_id='STACK-A-RESERVED' ORDER BY rowid LIMIT 1"
        ).fetchone()
        self.receipt_id = receipt_row["receipt_id"]
        received_at = datetime.fromisoformat(receipt_row["received_at"])
        # The loss happens after the counter receipt but before slot 2 intake.
        self.loss_occurred_at = _iso(received_at + timedelta(hours=6))
        self.morning_deadline = _iso(received_at + timedelta(days=1, hours=2))

    def tearDown(self) -> None:
        self.service.close()

    def _claim(self, ref: str) -> dict:
        row = self.office.conn.execute(
            "SELECT claim_id FROM ins_claims WHERE claim_ref=?", (ref,)
        ).fetchone()
        return self.office.get_claim(row["claim_id"])


class CommonGuaranteeFirstTests(InsuranceDrillBase):
    SERVICE = COMMON_GUARANTEE_FIRST

    def _run(self) -> dict:
        return run_three_slot_drill(
            self.office,
            settlement_service=self.SERVICE,
            receipt_id=self.receipt_id,
            loss_occurred_at=self.loss_occurred_at,
            morning_deadline=self.morning_deadline,
        )

    def test_slot2_pays_urgent_claim_from_common_and_records_repair_debt(self) -> None:
        result = self._run()
        slot2 = result["slot2"]

        # The proven 1000 counter claim is paid before the repair and drains
        # the 1000 joint guarantee.
        loss = self._claim(CLAIM_LOSS)
        self.assertEqual(
            slot2["claim_statuses_at_slot"][loss["claim_id"]],
            "paid_by_common_pending_attribution",
        )
        loss_pay = next(d for d in slot2["disbursements"] if d["claim_id"] == loss["claim_id"])
        self.assertEqual(loss_pay["amount"], LOSS_AMOUNT)
        self.assertEqual(loss_pay["funding_account_id"], COMMON_ACCOUNT)
        self.assertEqual(loss_pay["funding_kind"], "common_guarantee")
        # The voucher traces why this settlement service was selected.
        self.assertEqual(
            loss_pay["decision_evidence"]["settlement_service_code"], self.SERVICE
        )
        self.assertIn("rule", loss_pay["decision_evidence"])

        # The morning replacement purchase is still funded on time.
        voucher = next(
            v for v in slot2["procurement_vouchers"] if v["claim_id"] == loss["claim_id"]
        )
        self.assertEqual(voucher["state"], "funded")
        self.assertTrue(voucher["funded_before_deadline"])

        # Common guarantee is now 0; the 500 repair is lawfully owed, not paid.
        common = next(a for a in slot2["accounts"] if a["account_id"] == COMMON_ACCOUNT)
        self.assertEqual(common["balance"], 0)
        repair = self._claim(CLAIM_REPAIR)
        self.assertEqual(slot2["claim_statuses_at_slot"][repair["claim_id"]], "received")
        owed = slot2["unpaid_obligations"]
        repair_debts = [o for o in owed if o["kind"] == "common_guarantee_debt"]
        self.assertEqual(len(repair_debts), 1)
        self.assertEqual(repair_debts[0]["amount"], REPAIR_AMOUNT)
        self.assertEqual(repair_debts[0]["allowed_funding"], "common_guarantee_only")

        # A subrogation receivable keeps the 1000 pending attribution at the
        # end of slot 2 (it is only settled once slot 3 proves responsibility).
        receivable_at_slot2 = next(
            o for o in owed if o["kind"] == "subrogation_receivable"
        )
        self.assertEqual(receivable_at_slot2["amount"], LOSS_AMOUNT)
        self.assertEqual(receivable_at_slot2["status"], "owed")
        # Its full lifecycle is asserted in the slot-3 test below.

    def test_slot3_responsibility_lands_on_party_and_replenishes_guarantee(self) -> None:
        result = self._run()
        slot3 = result["slot3"]

        loss = self._claim(CLAIM_LOSS)
        # The advance itself is preserved; the slot-3 investigation now names
        # the party whose deposit must replenish the joint guarantee.
        self.assertEqual(loss["responsible_party_id"], PARTY_A)
        self.assertIn(
            slot3["claim_statuses_at_slot"][loss["claim_id"]],
            ("paid", "paid_by_common_pending_attribution"),
        )

        # Party A's deposit replenished the joint guarantee (1000), which then
        # settles the 500 repair debt.
        account_a = next(a for a in slot3["accounts"] if a["account_id"] == ACCOUNT_A)
        account_b = next(a for a in slot3["accounts"] if a["account_id"] == ACCOUNT_B)
        common = next(a for a in slot3["accounts"] if a["account_id"] == COMMON_ACCOUNT)
        self.assertEqual(account_a["balance"], DEPOSIT_A_OPENING - LOSS_AMOUNT)
        self.assertEqual(account_b["balance"], DEPOSIT_A_OPENING)
        self.assertEqual(common["balance"], LOSS_AMOUNT - REPAIR_AMOUNT)
        self.assertEqual(slot3["unpaid_obligations"], [])

        # Both obligations were settled and every payment is auditable.
        statuses = {
            r["status"]
            for r in self.office.conn.execute(
                "SELECT DISTINCT status FROM ins_obligations"
            ).fetchall()
        }
        self.assertEqual(statuses, {"settled"})
        repair_pay = next(
            d for d in slot3["disbursements"]
            if d["claim_id"] == self._claim(CLAIM_REPAIR)["claim_id"]
        )
        self.assertEqual(repair_pay["funding_account_id"], COMMON_ACCOUNT)


class ResponsibleDepositFirstTests(InsuranceDrillBase):
    SERVICE = RESPONSIBLE_DEPOSIT_FIRST

    def _run(self) -> dict:
        return run_three_slot_drill(
            self.office,
            settlement_service=self.SERVICE,
            receipt_id=self.receipt_id,
            loss_occurred_at=self.loss_occurred_at,
            morning_deadline=self.morning_deadline,
        )

    def test_slot2_retains_unattributed_claim_and_pays_repair_from_common(self) -> None:
        result = self._run()
        slot2 = result["slot2"]

        # Read the claim state as it was at the end of slot 2 (before the
        # slot 3 attribution), from the slot-2 snapshot.
        loss_snapshot = next(
            c for c in slot2["claims"] if c["claim_ref"] == CLAIM_LOSS
        )
        self.assertEqual(loss_snapshot["status"], "pending_attribution")
        loss = self._claim(CLAIM_LOSS)
        self.assertEqual(
            [d for d in slot2["disbursements"] if d["claim_id"] == loss["claim_id"]],
            [],
        )
        # The applicant misses the morning replacement purchase.
        voucher = next(
            v for v in slot2["procurement_vouchers"] if v["claim_id"] == loss["claim_id"]
        )
        self.assertEqual(voucher["state"], "missed")
        self.assertFalse(voucher["funded_before_deadline"])

        # The approved common-only repair still pays from the joint guarantee.
        repair = self._claim(CLAIM_REPAIR)
        self.assertEqual(repair["status"], "paid")
        repair_pay = next(
            d for d in slot2["disbursements"] if d["claim_id"] == repair["claim_id"]
        )
        self.assertEqual(repair_pay["amount"], REPAIR_AMOUNT)
        self.assertEqual(repair_pay["funding_account_id"], COMMON_ACCOUNT)
        common = next(a for a in slot2["accounts"] if a["account_id"] == COMMON_ACCOUNT)
        self.assertEqual(common["balance"], COMMON_OPENING - REPAIR_AMOUNT)
        self.assertEqual(slot2["unpaid_obligations"], [])

    def test_slot3_pays_attributed_claim_directly_from_party_deposit(self) -> None:
        result = self._run()
        slot3 = result["slot3"]

        loss = self._claim(CLAIM_LOSS)
        self.assertEqual(loss["responsible_party_id"], PARTY_A)
        self.assertEqual(loss["status"], "paid")
        loss_pay = next(d for d in slot3["disbursements"] if d["claim_id"] == loss["claim_id"])
        self.assertEqual(loss_pay["amount"], LOSS_AMOUNT)
        self.assertEqual(loss_pay["funding_account_id"], ACCOUNT_A)
        self.assertEqual(loss_pay["funding_kind"], "party_deposit")
        self.assertEqual(
            loss_pay["decision_evidence"]["rule"],
            "attributed_responsible_party_deposit",
        )

        account_a = next(a for a in slot3["accounts"] if a["account_id"] == ACCOUNT_A)
        account_b = next(a for a in slot3["accounts"] if a["account_id"] == ACCOUNT_B)
        common = next(a for a in slot3["accounts"] if a["account_id"] == COMMON_ACCOUNT)
        self.assertEqual(account_a["balance"], DEPOSIT_A_OPENING - LOSS_AMOUNT)
        self.assertEqual(account_b["balance"], DEPOSIT_A_OPENING)
        self.assertEqual(common["balance"], COMMON_OPENING - REPAIR_AMOUNT)
        self.assertEqual(slot3["unpaid_obligations"], [])


class OfficeInvariantAndControlTests(InsuranceDrillBase):
    def test_only_one_settlement_service_can_be_selected(self) -> None:
        build_office(
            self.office,
            settlement_service=COMMON_GUARANTEE_FIRST,
            selection_reason="test",
        )
        with self.assertRaises(ClaimOfficeError):
            self.office.select_settlement_service(RESPONSIBLE_DEPOSIT_FIRST)

    def test_duplicate_submission_and_rerun_never_pay_twice(self) -> None:
        build_office(
            self.office,
            settlement_service=COMMON_GUARANTEE_FIRST,
            selection_reason="test",
        )
        intake = open_slot2_claims(
            self.office,
            receipt_id=self.receipt_id,
            loss_occurred_at=self.loss_occurred_at,
            morning_deadline=self.morning_deadline,
        )
        first_id = intake["loss_claim"]["claim_id"]
        again = self.office.submit_claim(
            claim_ref=CLAIM_LOSS,
            claim_kind="counter_loss",
            payee_id="PAYEE-COUNTER",
            coverage_id="COV-INCIDENT-STACK",
            amount=LOSS_AMOUNT,
            slot_no=2,
            loss_evidence_confirmed=True,
        )
        self.assertTrue(again.get("resubmitted"))
        self.assertEqual(again["claim_id"], first_id)

        self.office.process_slot(2)
        self.office.process_slot(2)  # rerun must be idempotent
        attribute_in_slot3(self.office, receipt_id=self.receipt_id)
        self.office.process_slot(3)
        self.office.process_slot(3)

        count = self.office.conn.execute(
            "SELECT COUNT(*) AS n FROM ins_disbursements"
        ).fetchone()["n"]
        # Exactly one loss payment + one repair payment.
        self.assertEqual(count, 2)
        total = self.office.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS t FROM ins_disbursements"
        ).fetchone()["t"]
        self.assertEqual(total, LOSS_AMOUNT + REPAIR_AMOUNT)

    def test_state_persists_across_restart_and_cannot_repay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "office.db")
            service = CouponService(db)
            build_full_correction_demo(service)
            receipt_id = service.conn.execute(
                "SELECT receipt_id FROM counter_receipts "
                "WHERE original_stack_id='STACK-A-RESERVED' ORDER BY rowid LIMIT 1"
            ).fetchone()["receipt_id"]
            office = ClaimOffice(service.conn, coupon_service=service)
            run_three_slot_drill(
                office,
                settlement_service=COMMON_GUARANTEE_FIRST,
                receipt_id=receipt_id,
                loss_occurred_at=self.loss_occurred_at,
                morning_deadline=self.morning_deadline,
            )
            before = office.conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(amount),0) AS t FROM ins_disbursements"
            ).fetchone()
            service.close()

            reopened_service = CouponService(db)
            reopened_office = ClaimOffice(
                reopened_service.conn, coupon_service=reopened_service
            )
            try:
                reopened_office.process_slot(2)
                reopened_office.process_slot(3)
                after = reopened_office.conn.execute(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(amount),0) AS t FROM ins_disbursements"
                ).fetchone()
                self.assertEqual(tuple(before), tuple(after))
                self.assertEqual(after["n"], 2)
            finally:
                reopened_service.close()

    def test_simulated_fund_always_equals_available_guarantees(self) -> None:
        result = run_three_slot_drill(
            self.office,
            settlement_service=RESPONSIBLE_DEPOSIT_FIRST,
            receipt_id=self.receipt_id,
            loss_occurred_at=self.loss_occurred_at,
            morning_deadline=self.morning_deadline,
        )
        for slot in (result["slot2"], result["slot3"]):
            fund = next(a for a in slot["accounts"] if a["account_id"] == FUND_ACCOUNT)
            guarantees = sum(
                a["balance"]
                for a in slot["accounts"]
                if a["account_kind"] in ("common_guarantee", "party_deposit")
            )
            self.assertEqual(fund["balance"], guarantees)

    def test_responsible_deposit_first_retains_claim_when_proof_missing(self) -> None:
        build_office(
            self.office,
            settlement_service=RESPONSIBLE_DEPOSIT_FIRST,
            selection_reason="test",
        )
        # A loss claim without formal loss proof, while parties are still
        # indistinguishable: the contract permits leaving it as a to-do.
        claim = self.office.submit_claim(
            claim_ref="CLM-NO-PROOF",
            claim_kind="counter_loss",
            payee_id="PAYEE-COUNTER",
            coverage_id="COV-INCIDENT-STACK",
            amount=300,
            slot_no=2,
            receipt_id=self.receipt_id,
            loss_evidence_confirmed=False,
            urgent=True,
        )
        self.office.record_investigation(
            claim["claim_id"],
            slot_no=2,
            finding="unattributed",
            evidence_refs=[f"receipt:{self.receipt_id}"],
            note="证据不足且责任分不清",
        )
        report = self.office.process_slot(2)
        self.assertEqual(
            report["claim_statuses_at_slot"][claim["claim_id"]],
            "pending_attribution",
        )
        self.assertEqual(report["disbursements"], [])

    def test_attributed_claim_with_insufficient_party_deposit_is_retained(self) -> None:
        build_office(
            self.office,
            settlement_service=RESPONSIBLE_DEPOSIT_FIRST,
            selection_reason="test",
        )
        # Drain party A's deposit below the claim amount.
        self.office.conn.execute(
            "INSERT INTO ins_ledger_entries "
            "(entry_id, account_id, direction, amount, reason, ref_type, ref_id, slot_no, created_at) "
            "VALUES ('LED-DRAIN', ?, 'debit', 1500, '测试：冻结部分保证金', 'test', 'LED-DRAIN', NULL, ?)",
            (ACCOUNT_A, self.loss_occurred_at),
        )
        claim = self.office.submit_claim(
            claim_ref="CLM-BROKE-PARTY",
            claim_kind="counter_loss",
            payee_id="PAYEE-COUNTER",
            coverage_id="COV-INCIDENT-STACK",
            amount=LOSS_AMOUNT,
            slot_no=3,
            receipt_id=self.receipt_id,
            loss_evidence_confirmed=True,
            loss_occurred_at=self.loss_occurred_at,
        )
        self.office.record_investigation(
            claim["claim_id"],
            slot_no=3,
            finding="attributed",
            responsible_party_id=PARTY_A,
            evidence_refs=[f"receipt:{self.receipt_id}"],
        )
        report = self.office.process_slot(3)
        # Party A only has 500 free deposit; the 1000 claim cannot be paid and
        # must remain an open to-do rather than overdraw or touch party B.
        self.assertEqual(
            report["claim_statuses_at_slot"][claim["claim_id"]], "attributed"
        )
        self.assertEqual(
            [d for d in report["disbursements"] if d["claim_id"] == claim["claim_id"]],
            [],
        )
        account_a = self.office.get_account(ACCOUNT_A)
        self.assertEqual(account_a["balance"], DEPOSIT_A_OPENING - 1500)
        # The unaffected party B deposit is untouched.
        self.assertEqual(self.office.get_account(ACCOUNT_B)["balance"], DEPOSIT_A_OPENING)


    def test_no_coupon_secret_or_fingerprint_reaches_office(self) -> None:
        run_three_slot_drill(
            self.office,
            settlement_service=COMMON_GUARANTEE_FIRST,
            receipt_id=self.receipt_id,
            loss_occurred_at=self.loss_occurred_at,
            morning_deadline=self.morning_deadline,
        )
        state = self.office.get_office_state()
        serialized = json.dumps(state, ensure_ascii=False)
        self.assertNotIn("secret_hash", serialized)
        self.assertNotIn("SCR-", serialized)
        # The office references public ticket/lot/receipt ids only.
        self.assertIn("LOT-INCIDENT", serialized)
        self.assertIn(self.receipt_id, serialized)

    def test_already_honored_coupon_benefit_cannot_be_reclaimed(self) -> None:
        build_office(
            self.office,
            settlement_service=COMMON_GUARANTEE_FIRST,
            selection_reason="test",
        )
        # A-RES-001 was honored at the counter in the base demo.
        with self.assertRaises(ClaimOfficeError):
            self.office.submit_claim(
                claim_ref="CLM-DOUBLE-DIP",
                claim_kind="counter_loss",
                payee_id="PAYEE-COUNTER",
                coverage_id="COV-INCIDENT-STACK",
                amount=100,
                slot_no=2,
                ticket_no="A-RES-001",
                loss_evidence_confirmed=True,
            )

    def test_pre_delivery_loss_cancels_only_applicant_qualification(self) -> None:
        build_office(
            self.office,
            settlement_service=COMMON_GUARANTEE_FIRST,
            selection_reason="test",
        )
        receipt = self.service.conn.execute(
            "SELECT received_at FROM counter_receipts WHERE receipt_id=?",
            (self.receipt_id,),
        ).fetchone()
        received_at = datetime.fromisoformat(receipt["received_at"])
        # Place the loss strictly before the delivery/counter receipt.
        before_delivery = _iso(received_at - timedelta(hours=3))
        intake = open_slot2_claims(
            self.office,
            receipt_id=self.receipt_id,
            loss_occurred_at=before_delivery,
            morning_deadline=self.morning_deadline,
        )
        # Slot 2 still cannot distinguish the parties; run it, then the slot 3
        # historical materials re-adjudicate with the corrected receipt chain.
        self.office.process_slot(2)
        claim_id = intake["loss_claim"]["claim_id"]
        self.office.record_investigation(
            claim_id,
            slot_no=3,
            finding="attributed",
            responsible_party_id=PARTY_A,
            evidence_refs=[
                f"receipt:{self.receipt_id}",
                "correction:counter_receipt_retargeted",
                "handoff:historical-delivery-ledger-a",
            ],
            note="用新的已更正收货链重判：损失时点在交割前",
        )
        self.office.process_slot(3)

        claim = self.office.get_claim(claim_id)
        self.assertEqual(claim["status"], "denied")
        self.assertIn("交割", claim["denial_reason"])
        # No disbursement to this applicant even though accounts hold funds.
        paid_to_loss = self.office.conn.execute(
            "SELECT COUNT(*) AS n FROM ins_disbursements WHERE claim_id=?",
            (claim_id,),
        ).fetchone()["n"]
        self.assertEqual(paid_to_loss, 0)
        # Only the loss applicant is disqualified; the separate repair
        # payable and the party deposits are unaffected.
        self.assertEqual(self.office.get_account(ACCOUNT_A)["balance"], DEPOSIT_A_OPENING)
        self.assertEqual(self.office.get_account(ACCOUNT_B)["balance"], DEPOSIT_A_OPENING)
        repair = self._claim(CLAIM_REPAIR)
        self.assertEqual(repair["status"], "paid")
        self.assertEqual(
            self.office.get_account(COMMON_ACCOUNT)["balance"],
            COMMON_OPENING - REPAIR_AMOUNT,
        )


if __name__ == "__main__":
    unittest.main()
