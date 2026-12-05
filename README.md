# Payment Canada Transparency

A zero-dependency Python 3 and SQLite civic auditing prototype for tracing federal revenue inflows, Receiver General (`RG-CANADA-CRF`) consolidation flows, program allocations, disbursements, and itemized taxpayer receipts with SHA-256 hash-chaining.

## Key Capabilities

- **Tamper-Evident Ledger (`src/treasury_audit_ledger.py`)**: Appends every inflow, allocation, disbursement, Receiver General flow, and evidence record into a SHA-256 chained `ledger_events` table, with `verify_hash_chain()` and `cross_verify_tables_against_ledger()`.
- **Citizen "In & Out" View (`src/public_records_runner.py`)**: Combines federal revenue inflows (such as Department of Finance *Fiscal Monitor* figures) and Open Government proactive disclosure outflows into a readable statement with Receiver General net balances.
- **Allocation & Itemized Receipt Tracker (`src/allocation_receipt_tracker.py`)**: Follows each program allocation into individual disbursements, attached `audit_evidence` SHA-256 digests, remaining/overage amounts, and itemized line items.
- **Real-Time Receipt Gate & Compliance Holds (`src/realtime_receipt_gate.py`)**: Flags agencies and places active compliance holds (`HOLD_ACTIVE`) when disbursements lack complete itemized receipts and evidence, blocking further allocations until receipts are submitted and verified.
- **Open Government CSV & Auditor Queries (`src/open_gov_audit_queries.py`)**: Ingests Open Government proactive disclosure CSV files (contracts and grants/contributions), hashes files and rows, queries itemized receipt lines, and flags unitemized payouts or line-sum mismatches.

## Repository Structure

```text
payment-canada-transparency/
├── .github/
│   └── workflows/
│       └── verify.yml                  # GitHub Actions CI running unittest on main
├── src/
│   ├── treasury_audit_ledger.py        # SQLite schema, SHA-256 chain, RG flows & checks
│   ├── public_records_runner.py        # Citizen "In & Out" statement & CSV loader
│   ├── allocation_receipt_tracker.py   # Allocation-to-receipt trace & itemized report
│   ├── realtime_receipt_gate.py        # Real-time receipt gate & agency hold logic
│   └── open_gov_audit_queries.py       # Open Gov CSV ingestion & receipt audit queries
├── tests/
│   └── test_ledger_integrity.py        # Automated unittest suite (chain, RG, gate, CSV)
├── LICENSE                             # Proprietary license (All Rights Reserved)
└── README.md                           # Project overview, structure & usage guide

## License

Proprietary License — Copyright (c) 2026 Jujita Stairs / JS innovation8390-1 inc. All rights reserved.

See [`LICENSE`](LICENSE) for full terms. No copying, modification, distribution, or commercial use is permitted without prior written permission.
