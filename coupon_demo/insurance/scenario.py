"""Three-slot underwriting claim office drill built on the coupon demo.

The same physical stack appears in two handoff ledgers (the two-machine
shared-backup incident). Two custodians signed one joint custody contract.
This module only feeds the office *public* references (material lot,
settlement/claim refs, receipt id, public ticket number) and never a coupon
scratch code or its fingerprint.

Timeline slots:

* slot 2: the 1000 CNY counter-loss claim has formal loss proof but the two
  parties cannot yet be distinguished; an approved 500 CNY emergency repair
  may only be paid from the joint guarantee. The counter claim is due before
  a same-morning replacement purchase.
* slot 3: both parties produce genuine historical delivery material; one
  party is proven responsible and its own deposit is sufficient.
"""
from __future__ import annotations

from typing import Any

from .service import (
    COMMON_GUARANTEE_FIRST,
    RESPONSIBLE_DEPOSIT_FIRST,
    ClaimOffice,
)

# Fixed public identifiers used throughout the drill.
CONTRACT_ID = "CONTRACT-JOINT-01"
COMMON_ACCOUNT = "ACCT-COMMON-GUARANTEE"
PARTY_A = "PARTY-A"
PARTY_B = "PARTY-B"
ACCOUNT_A = "ACCT-DEPOSIT-A"
ACCOUNT_B = "ACCT-DEPOSIT-B"
FUND_ACCOUNT = "ACCT-SIM-FUND"
COVERAGE_ID = "COV-INCIDENT-STACK"
PAYEE_COUNTER = "PAYEE-COUNTER"
PAYEE_REPAIR = "PAYEE-REPAIR"
CLAIM_LOSS = "CLM-LOSS-1000"
CLAIM_REPAIR = "CLM-REPAIR-500"
LOSS_AMOUNT = 1000
REPAIR_AMOUNT = 500
COMMON_OPENING = 1000
DEPOSIT_A_OPENING = 2000
DEPOSIT_B_OPENING = 2000


def build_office(
    office: ClaimOffice,
    *,
    settlement_service: str,
    selection_reason: str,
) -> dict[str, Any]:
    """Configure the office, the joint contract and independent money facts."""
    selected = office.select_settlement_service(
        settlement_service, reason=selection_reason
    )
    office.register_joint_contract(
        contract_id=CONTRACT_ID,
        common_guarantee_account_id=COMMON_ACCOUNT,
        common_guarantee_balance=COMMON_OPENING,
        party_ids=[PARTY_A, PARTY_B],
    )
    office.register_party(
        PARTY_A,
        name="甲机/夜班保管方",
        machine_id="printer-a",
        deposit_account_id=ACCOUNT_A,
        deposit_balance=DEPOSIT_A_OPENING,
        contract_id=CONTRACT_ID,
    )
    office.register_party(
        PARTY_B,
        name="乙机/活动保管方",
        machine_id="printer-b",
        deposit_account_id=ACCOUNT_B,
        deposit_balance=DEPOSIT_B_OPENING,
        contract_id=CONTRACT_ID,
    )
    office.register_simulated_fund(FUND_ACCOUNT)
    office.add_coverage(
        COVERAGE_ID,
        scope_name="同一叠券在两本交接账出现的连带保管事故承保范围",
        public_refs=["LOT-INCIDENT", "STACK-A-RESERVED", "STACK-B-OLD-REPRINT", "SEG-OLD-SHARED"],
    )
    office.add_payee(PAYEE_COUNTER, name="柜台合格受偿人（补发采购）")
    office.add_payee(PAYEE_REPAIR, name="应急维修供应商")
    return {
        "settlement_service": selected,
        "contract_id": CONTRACT_ID,
        "fund_account": FUND_ACCOUNT,
        "common_account": COMMON_ACCOUNT,
        "party_accounts": {PARTY_A: ACCOUNT_A, PARTY_B: ACCOUNT_B},
    }


def open_slot2_claims(
    office: ClaimOffice,
    *,
    receipt_id: str,
    loss_occurred_at: str,
    morning_deadline: str,
    ticket_no: str = "A-RES-003",
) -> dict[str, Any]:
    """Intake the proven 1000 loss and the approved 500 repair in slot 2."""
    loss_claim = office.submit_claim(
        claim_ref=CLAIM_LOSS,
        claim_kind="counter_loss",
        payee_id=PAYEE_COUNTER,
        coverage_id=COVERAGE_ID,
        amount=LOSS_AMOUNT,
        slot_no=2,
        ticket_no=ticket_no,
        material_lot_id="LOT-INCIDENT",
        stack_id="STACK-A-RESERVED",
        receipt_id=receipt_id,
        loss_evidence_confirmed=True,
        loss_occurred_at=loss_occurred_at,
        counter_due_at=morning_deadline,
        urgent=True,
        allowed_funding="any",
    )
    repair_claim = office.submit_claim(
        claim_ref=CLAIM_REPAIR,
        claim_kind="emergency_repair",
        payee_id=PAYEE_REPAIR,
        coverage_id=COVERAGE_ID,
        amount=REPAIR_AMOUNT,
        slot_no=2,
        material_lot_id="LOT-INCIDENT",
        loss_evidence_confirmed=True,
        urgent=False,
        allowed_funding="common_guarantee_only",
    )
    # Slot 2 investigation: both ledgers show the stack, historical delivery
    # material is not yet available, so custody cannot be distinguished.
    investigation = office.record_investigation(
        loss_claim["claim_id"],
        slot_no=2,
        finding="unattributed",
        evidence_refs=[
            f"receipt:{receipt_id}",
            "handoff:HANDOFF-A-OLD",
            "settlement:LOT-INCIDENT",
        ],
        note="两本交接账都出现同一叠；历史收货材料未到，责任分不清",
    )
    return {
        "loss_claim": loss_claim,
        "repair_claim": repair_claim,
        "slot2_investigation": investigation,
    }


def attribute_in_slot3(
    office: ClaimOffice,
    *,
    receipt_id: str,
    responsible_party: str = PARTY_A,
) -> dict[str, Any]:
    """Both parties file genuine historical delivery material; one is liable."""
    loss_claim = office.conn.execute(
        "SELECT claim_id FROM ins_claims WHERE claim_ref=?", (CLAIM_LOSS,)
    ).fetchone()
    return office.record_investigation(
        loss_claim["claim_id"],
        slot_no=3,
        finding="attributed",
        responsible_party_id=responsible_party,
        evidence_refs=[
            f"receipt:{receipt_id}",
            "correction:counter_receipt_retargeted",
            "handoff:historical-delivery-ledger-a",
            "handoff:historical-delivery-ledger-b",
            "settlement:LOT-INCIDENT",
        ],
        note="两家补齐真实历史收货材料；按更正后收货链与损失时点，甲为保管责任方",
    )


def run_three_slot_drill(
    office: ClaimOffice,
    *,
    settlement_service: str,
    receipt_id: str,
    loss_occurred_at: str,
    morning_deadline: str,
    ticket_no: str = "A-RES-003",
    selection_reason: str = "",
) -> dict[str, Any]:
    """Full drill returning every slot's balances, vouchers and debts."""
    setup = build_office(
        office,
        settlement_service=settlement_service,
        selection_reason=selection_reason
        or "事故核查选定该结算服务；每张划款凭据都保留选择它的证据",
    )
    intake = open_slot2_claims(
        office,
        receipt_id=receipt_id,
        loss_occurred_at=loss_occurred_at,
        morning_deadline=morning_deadline,
        ticket_no=ticket_no,
    )
    slot2 = office.process_slot(2)
    attribution = attribute_in_slot3(office, receipt_id=receipt_id)
    slot3 = office.process_slot(3)
    return {
        "setup": setup,
        "intake": intake,
        "slot2": slot2,
        "slot3_attribution": attribution,
        "slot3": slot3,
    }
