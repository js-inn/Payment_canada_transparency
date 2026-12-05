import hashlib
from pathlib import Path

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


def run_finance_budget_audit() -> None:
    db_path = Path(__file__).resolve().parent / "finance_audit_2026_27.db"
    if db_path.exists():
        db_path.unlink()

    conn = init_db(db_path)
    init_gate_schema(conn)
    try:
        # Baseline federal revenue inflow recorded for RG consolidation check
        record_tax_inflow(
            conn,
            inflow_id="INF-2026-27-FIN-BASE",
            fiscal_year="2026-2027",
            reporting_period="2026-2027-YTD",
            revenue_stream="federal_revenues",
            amount_cents=200_000_000_000_00,
            source_ref="finance_fiscal_monitor_2026_27",
        )

        # Department of Finance 2026-27 statutory & budgetary allocations (in cents)
        allocations = [
            (
                "ALLOC-FIN-2026-DP-TOTAL",
                "FIN",
                "DEPARTMENTAL_PLAN_PLANNED_SPENDING",
                "statutory",
                158_271_364_374_00,
                "finance_dp_2026_27",
            ),
            (
                "ALLOC-FIN-2026-DEBT-SVC",
                "FIN",
                "PUBLIC_DEBT_CHARGES_PROJ",
                "statutory",
                60_200_000_000_00,
                "budget_2026_annex2_debt_mgmt",
            ),
            (
                "ALLOC-FIN-2026-CHT",
                "FIN",
                "CANADA_HEALTH_TRANSFER",
                "statutory",
                57_400_000_000_00,
                "main_estimates_2026_27",
            ),
        ]

        for alloc_id, dept, prog, auth, cents, src in allocations:
            realtime_allocate_with_gate(
                conn,
                allocation_id=alloc_id,
                fiscal_year="2026-2027",
                department_code=dept,
                program_code=prog,
                authority_type=auth,
                allocated_cents=cents,
                source_ref=src,
            )

        # Sample itemized disbursement against public debt administration / servicing
        ev_hash = hashlib.sha256(b"FIN-DISB-2026-001-ITEMIZED-RECEIPT").hexdigest()
        res = realtime_disburse_with_receipt_check(
            conn,
            disbursement_id="DISB-FIN-2026-001",
            allocation_id="ALLOC-FIN-2026-DEBT-SVC",
            department_code="FIN",
            minister_or_head_ref="MINISTER_OF_FINANCE",
            tx_date="2026-11-05",
            outflow_type="debt_servicing_settlement",
            recipient_ref="RECEIVER_GENERAL_DEBT_ADMIN",
            amount_cents=250_000_000_00,
            clearing_ref="LYNX-20261105-FIN01",
            itemized_lines=[
                {
                    "item_description": "Treasury bill issuance & registry settlement fee",
                    "quantity": 1.0,
                    "unit_price_cents": 150_000_000_00,
                    "line_total_cents": 150_000_000_00,
                    "vendor_tax_id_ref": "RG-CANADA-CRF",
                },
                {
                    "item_description": "Marketable bond coupon servicing tranche",
                    "quantity": 1.0,
                    "unit_price_cents": 100_000_000_00,
                    "line_total_cents": 100_000_000_00,
                    "vendor_tax_id_ref": "RG-CANADA-CRF",
                },
            ],
            evidence_locator="https://budget.canada.ca/2026/report-rapport/anx2-en.html",
            artifact_sha256=ev_hash,
        )
        print("=== FINANCE DISBURSEMENT & GATE STATUS ===")
        print(res, "\n")

        print("=== FINANCE ITEMIZED RECEIPT LINES ===")
        for line in query_itemized_receipts(conn, department_code="FIN"):
            print(
                f"  {line['disbursement_id']} #{line['line_number']}: "
                f"{line['item_description']} -> {fmt_cad(line['line_total_cents'])}"
            )

        chain_ok, chain_errs = verify_hash_chain(conn)
        tables_ok, table_errs = cross_verify_tables_against_ledger(conn)
        rg = get_receiver_general_summary(conn)
        recon = run_reconciliation_checks(conn)
        completeness = audit_receipt_completeness(conn)

        print("\n=== FINANCE AUDIT SUMMARY ===")
        print(f"Hash chain valid       : {chain_ok} ({len(chain_errs)} errors)")
        print(f"Tables match ledger    : {tables_ok} ({len(table_errs)} mismatches)")
        print(f"RG net position        : {fmt_cad(rg['total_net_rg_position_cents'])}")
        print(f"Reconciliation passed  : {recon['passed']}")
        print(f"Unitemized items       : {len(completeness['unitemized_disbursements'])}")
        print(f"Line-sum mismatches    : {len(completeness['line_sum_mismatches'])}")
    finally:
        conn.close()


if __name__ == "__main__":
    run_finance_budget_audit()
