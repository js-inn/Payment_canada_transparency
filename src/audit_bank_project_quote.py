import hashlib
from pathlib import Path

from audit_hidden_layer import inspect_hidden_layer
from open_gov_audit_queries import audit_receipt_completeness, fmt_cad, query_itemized_receipts
from realtime_receipt_gate import (
    init_gate_schema,
    realtime_allocate_with_gate,
    realtime_disburse_with_receipt_check,
)
from treasury_audit_ledger import (
    cross_verify_tables_against_ledger,
    get_receiver_general_summary,
    init_db,
    record_tax_inflow,
    run_reconciliation_checks,
    verify_hash_chain,
)


def run_bank_project_audit() -> None:
    db_path = Path(__file__).resolve().parent / "bank_project_audit_2026_27.db"
    if db_path.exists():
        db_path.unlink()

    conn = init_db(db_path)
    init_gate_schema(conn)
    try:
        # Baseline inflow: $100,000,000.00 CAD (10,000,000,000 cents)
        record_tax_inflow(
            conn,
            inflow_id="INF-2026-27-PROC-BASE",
            fiscal_year="2026-2027",
            reporting_period="2026-2027-YTD",
            revenue_stream="federal_revenues",
            amount_cents=10_000_000_000,
            source_ref="receiver_general_baseline",
        )

        # Allocation #1: $15,000,000.00 CAD (1,500,000,000 cents)
        realtime_allocate_with_gate(
            conn,
            allocation_id="ALLOC-PSPC-2026-FINRAIL-01",
            fiscal_year="2026-2027",
            department_code="PSPC",
            program_code="PAYMENT_INTEGRATION_PILOT",
            authority_type="voted",
            allocated_cents=1_500_000_000,
            source_ref="example_project_quote_15m",
        )

        ev_hash_1 = hashlib.sha256(b"BNS-PROJ-QUOTE-15M-RECEIPT").hexdigest()
        res_1 = realtime_disburse_with_receipt_check(
            conn,
            disbursement_id="DISB-BNS-2026-001",
            allocation_id="ALLOC-PSPC-2026-FINRAIL-01",
            department_code="PSPC",
            minister_or_head_ref="MINISTER_PUBLIC_SERVICES",
            tx_date="2026-11-20",
            outflow_type="bank_project_settlement",
            recipient_ref="BANK_OF_NOVA_SCOTIA",
            amount_cents=1_500_000_000,
            clearing_ref="LYNX-20261120-BNS15M",
            itemized_lines=[
                {
                    "item_description": "Commercial clearing & settlement connectivity setup",
                    "quantity": 1.0,
                    "unit_price_cents": 900_000_000,
                    "line_total_cents": 900_000_000,
                    "vendor_tax_id_ref": "BNS-EXAMPLE-REF",
                },
                {
                    "item_description": "Compliance reporting & reconciliation wrapper",
                    "quantity": 1.0,
                    "unit_price_cents": 600_000_000,
                    "line_total_cents": 600_000_000,
                    "vendor_tax_id_ref": "BNS-EXAMPLE-REF",
                },
            ],
            evidence_locator="https://open.canada.ca/en/proactive-disclosure",
            artifact_sha256=ev_hash_1,
        )
        print("=== CASE 1: $15,000,000.00 CAD ITEMIZED DISBURSEMENT ===")
        print(res_1)

        # Allocation #2: $5,000,000.00 CAD (500,000,000 cents) with $4,000,000.00 CAD in itemized lines ($1M gap)
        realtime_allocate_with_gate(
            conn,
            allocation_id="ALLOC-PSPC-2026-FINRAIL-02",
            fiscal_year="2026-2027",
            department_code="PSPC",
            program_code="PAYMENT_ADVISORY_WRAPPER",
            authority_type="voted",
            allocated_cents=500_000_000,
            source_ref="example_project_quote_5m_gap",
        )

        ev_hash_2 = hashlib.sha256(b"BNS-PROJ-QUOTE-5M-MISMATCH").hexdigest()
        res_2 = realtime_disburse_with_receipt_check(
            conn,
            disbursement_id="DISB-BNS-2026-002",
            allocation_id="ALLOC-PSPC-2026-FINRAIL-02",
            department_code="PSPC",
            minister_or_head_ref="MINISTER_PUBLIC_SERVICES",
            tx_date="2026-11-25",
            outflow_type="bank_project_settlement",
            recipient_ref="BANK_OF_NOVA_SCOTIA",
            amount_cents=500_000_000,
            clearing_ref="LYNX-20261125-BNS05M",
            itemized_lines=[
                {
                    "item_description": "Executive advisory & governance review",
                    "quantity": 1.0,
                    "unit_price_cents": 300_000_000,
                    "line_total_cents": 300_000_000,
                    "vendor_tax_id_ref": "BNS-EXAMPLE-REF",
                },
                {
                    "item_description": "Integration documentation bundle",
                    "quantity": 1.0,
                    "unit_price_cents": 100_000_000,
                    "line_total_cents": 100_000_000,
                    "vendor_tax_id_ref": "BNS-EXAMPLE-REF",
                },
            ],
            evidence_locator="https://open.canada.ca/en/proactive-disclosure",
            artifact_sha256=ev_hash_2,
        )
        print("\n=== CASE 2: $5,000,000.00 CAD DISBURSEMENT WITH $1,000,000.00 CAD LINE-SUM GAP ===")
        print(res_2, "\n")

        print("=== ITEMIZED RECEIPT LINES ===")
        for line in query_itemized_receipts(conn, department_code="PSPC"):
            print(
                f"  {line['disbursement_id']} #{line['line_number']}: "
                f"{line['item_description']} -> {fmt_cad(line['line_total_cents'])}"
            )

        chain_ok, chain_errs = verify_hash_chain(conn)
        tables_ok, table_errs = cross_verify_tables_against_ledger(conn)
        rg = get_receiver_general_summary(conn)
        recon = run_reconciliation_checks(conn)
        completeness = audit_receipt_completeness(conn)

        print("\n=== AUDIT SUMMARY ===")
        print(f"Hash chain valid       : {chain_ok} ({len(chain_errs)} errors)")
        print(f"Tables match ledger    : {tables_ok} ({len(table_errs)} mismatches)")
        print(f"RG net position        : {fmt_cad(rg['total_net_rg_position_cents'])}")
        print(f"Reconciliation passed  : {recon['passed']}")
        print(f"Unitemized items       : {len(completeness['unitemized_disbursements'])}")
        print(f"Line-sum mismatches    : {len(completeness['line_sum_mismatches'])}")
    finally:
        conn.close()

    print()
    inspect_hidden_layer(db_path)


if __name__ == "__main__":
    run_bank_project_audit()
