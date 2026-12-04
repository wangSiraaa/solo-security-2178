"""Simulated underwriting claim office: separate persistence from the coupon
provenance store, sharing only the SQLite connection.

The office keeps its own ``ins_*`` tables so its scope (coverage, payees,
deposit balances, claims and disbursements) stays independent of the coupon
ledger. Nothing in this schema ever stores a coupon scratch code or its
HMAC fingerprint: claim files reference public ticket numbers, public
material lots, receipt ids and settlement references only.
"""
from __future__ import annotations

INSURANCE_SCHEMA = """
PRAGMA foreign_keys = ON;

-- One office configuration row selects exactly one settlement service.
CREATE TABLE IF NOT EXISTS ins_office_config (
  office_id TEXT PRIMARY KEY,
  settlement_service_code TEXT NOT NULL,
  settlement_service_name TEXT NOT NULL,
  selection_reason TEXT NOT NULL,
  selected_at TEXT NOT NULL
);

-- Custody agreement (the two parties signed one joint custody contract).
CREATE TABLE IF NOT EXISTS ins_custody_contracts (
  contract_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'joint_and_several_custody',
  party_ids_json TEXT NOT NULL,
  common_guarantee_account_id TEXT NOT NULL,
  allows_payment_before_attribution INTEGER NOT NULL DEFAULT 1,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ins_parties (
  party_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  deposit_account_id TEXT NOT NULL,
  contract_id TEXT NOT NULL REFERENCES ins_custody_contracts(contract_id),
  created_at TEXT NOT NULL
);

-- Independent coverage scope of the office.
CREATE TABLE IF NOT EXISTS ins_coverage (
  coverage_id TEXT PRIMARY KEY,
  scope_name TEXT NOT NULL,
  -- Public references only: material lot / stack / segment ids. Never secrets.
  public_refs_json TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ins_payees (
  payee_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  eligible INTEGER NOT NULL DEFAULT 1,
  eligibility_note TEXT NOT NULL DEFAULT '',
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS ins_accounts (
  account_id TEXT PRIMARY KEY,
  account_kind TEXT NOT NULL, -- common_guarantee | party_deposit | simulated_fund
  owner_party_id TEXT,
  currency TEXT NOT NULL DEFAULT 'CNY',
  created_at TEXT NOT NULL
);

-- Append-only double-entry style money ledger.
CREATE TABLE IF NOT EXISTS ins_ledger_entries (
  entry_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL REFERENCES ins_accounts(account_id),
  direction TEXT NOT NULL CHECK(direction IN ('debit','credit')),
  amount INTEGER NOT NULL CHECK(amount > 0),
  reason TEXT NOT NULL,
  ref_type TEXT NOT NULL,
  ref_id TEXT NOT NULL,
  slot_no INTEGER,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ins_ledger_account ON ins_ledger_entries(account_id);

CREATE TABLE IF NOT EXISTS ins_claims (
  claim_id TEXT PRIMARY KEY,
  claim_ref TEXT NOT NULL UNIQUE,
  claim_kind TEXT NOT NULL, -- counter_loss | emergency_repair
  payee_id TEXT NOT NULL REFERENCES ins_payees(payee_id),
  coverage_id TEXT NOT NULL REFERENCES ins_coverage(coverage_id),
  amount INTEGER NOT NULL CHECK(amount > 0),
  ticket_no TEXT,
  material_lot_id TEXT,
  stack_id TEXT,
  receipt_id TEXT,
  loss_evidence_confirmed INTEGER NOT NULL DEFAULT 0,
  loss_occurred_at TEXT,
  counter_due_at TEXT,
  urgent INTEGER NOT NULL DEFAULT 0,
  allowed_funding TEXT NOT NULL DEFAULT 'any', -- any | common_guarantee_only
  status TEXT NOT NULL,
  -- investigation attribution: '' unknown, otherwise party_id
  responsible_party_id TEXT NOT NULL DEFAULT '',
  current_investigation_id TEXT,
  denial_reason TEXT NOT NULL DEFAULT '',
  created_slot INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ins_claims_status ON ins_claims(status);

-- Additive investigation history. The same receipt id can be investigated
-- more than once as new historical delivery material arrives.
CREATE TABLE IF NOT EXISTS ins_investigations (
  investigation_id TEXT PRIMARY KEY,
  claim_id TEXT NOT NULL REFERENCES ins_claims(claim_id),
  slot_no INTEGER NOT NULL,
  receipt_id TEXT,
  finding TEXT NOT NULL, -- unattributed | attributed | claimant_ineligible
  responsible_party_id TEXT NOT NULL DEFAULT '',
  loss_before_delivery INTEGER NOT NULL DEFAULT 0,
  -- Public evidence references (receipt/handoff/correction/lot/settlement ids).
  evidence_refs_json TEXT NOT NULL DEFAULT '[]',
  custody_view_json TEXT NOT NULL DEFAULT '{}',
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ins_investigations_claim ON ins_investigations(claim_id);

CREATE TABLE IF NOT EXISTS ins_obligations (
  obligation_id TEXT PRIMARY KEY,
  claim_id TEXT NOT NULL REFERENCES ins_claims(claim_id),
  amount INTEGER NOT NULL CHECK(amount > 0),
  kind TEXT NOT NULL, -- common_guarantee_debt | subrogation_receivable
  status TEXT NOT NULL, -- owed | settled | canceled
  allowed_funding TEXT NOT NULL DEFAULT 'any',
  responsible_party_id TEXT NOT NULL DEFAULT '',
  created_slot INTEGER NOT NULL,
  settled_at TEXT,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ins_obligations_status ON ins_obligations(status);

-- One disbursement per (claim, slot). The UNIQUE constraint plus the
-- idempotent slot processing make duplicate submission / restart unable to
-- pay a claim twice.
CREATE TABLE IF NOT EXISTS ins_disbursements (
  disbursement_id TEXT PRIMARY KEY,
  claim_id TEXT NOT NULL REFERENCES ins_claims(claim_id),
  slot_no INTEGER NOT NULL,
  payee_id TEXT NOT NULL,
  amount INTEGER NOT NULL CHECK(amount > 0),
  funding_account_id TEXT NOT NULL,
  funding_kind TEXT NOT NULL,
  payment_ref TEXT NOT NULL,
  settlement_service_code TEXT NOT NULL,
  decision_evidence_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'posted',
  created_at TEXT NOT NULL,
  UNIQUE(claim_id, slot_no)
);

CREATE TABLE IF NOT EXISTS ins_procurement_vouchers (
  voucher_id TEXT PRIMARY KEY,
  claim_id TEXT NOT NULL REFERENCES ins_claims(claim_id),
  slot_no INTEGER NOT NULL,
  morning_deadline TEXT NOT NULL,
  funded_before_deadline INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL, -- pending | funded | missed
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(claim_id, slot_no)
);

CREATE TABLE IF NOT EXISTS ins_slot_runs (
  slot_no INTEGER PRIMARY KEY,
  settlement_service_code TEXT NOT NULL,
  processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ins_audit_events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_type TEXT NOT NULL,
  aggregate_type TEXT NOT NULL DEFAULT '',
  aggregate_id TEXT NOT NULL DEFAULT '',
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
"""

INSURANCE_TABLES = [
    "ins_audit_events",
    "ins_slot_runs",
    "ins_procurement_vouchers",
    "ins_disbursements",
    "ins_obligations",
    "ins_investigations",
    "ins_claims",
    "ins_ledger_entries",
    "ins_accounts",
    "ins_payees",
    "ins_coverage",
    "ins_parties",
    "ins_custody_contracts",
    "ins_office_config",
]
