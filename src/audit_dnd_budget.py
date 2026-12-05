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


def run_dnd_budget_audit() -> None:
    db_path = Path(__file__).resolve().parent / "dnd_audit_2026_27.db"
    if db_path.exists():
        db_path.unlink()

    conn = init_db(db_path)
    init_gate_schema(conn)
    try:
        # Baseline federal inflow recorded in ledger for RG consolidation check
        record_tax_inflow(
            conn,
            inflow_id="INF-2026-27-DND-BASE",
            fiscal_year="2026-2027",
            reporting_period="2026-2027-YTD",
            revenue_stream="federal_revenues",
            amount_cents=60_000_000_000_00,
            source_ref="finance_fiscal_monitor_2026_27",
        )

        # DND 2026-27 Main/Departmental baseline + key Supp B lines (in cents)
        allocations = [
            (
                "ALLOC-DND-2026-MAIN",
                "DND",
                "MAIN_ESTIMATES_BUDGETARY",
                "voted",
                48_400_000_000_00,
                "main_estimates_2026_27_dnd",
            ),
            (
                "ALLOC-DND-2026-ICEBREAKER",
                "DND",
                "PROGRAM_ICEBREAKER",
                "supplementary_b",
                1_900_000_000_00,
                "supp_estimates_b_2026_27_pbo",
            ),
            (
                "ALLOC-DND-2026-POLAR-SAT",
                "DND",
                "ENHANCED_SATCOM_POLAR",
                "supplementary_b",
                1_600_000_000_00,
                "supp_estimates_b_2026_27_pbo",
            ),
            (
                "ALLOC-DND-2026-UKRAINE",
                "DND",
                "UKRAINE_SUPPORT",
                "supplementary_b",
                676_000_000_00,
                "supp_estimates_b_2026_27_pbo",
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

        # Sample verified disbursement with itemized receipt lines matching total
        ev_hash = hashlib.sha256(b"DND-DISB-POLAR-001-ITEMIZED-RECEIPT").hexdigest()
        res = realtime_disburse_with_receipt_check(
            conn,
            disbursement_id="DISB-DND-2026-001",
            allocation_id="ALLOC-DND-2026-POLAR-SAT",
            department_code="DND",
            minister_or_head_ref="MINISTER_OF_NATIONAL_DEFENCE",
            tx_date="2026-11-24",
            outflow_type="capital_contract",
            recipient_ref="SATCOM_SYSTEMS_CANADA",
            amount_cents=125_000_000_00,
            clearing_ref="LYNX-20261124-DND01",
            itemized_lines=[
                {
                    "item_description": "Polar satellite payload integration milestone",
                    "quantity": 1.0,
                    "unit_price_cents": 85_000_000_00,
                    "line_total_cents": 85_000_000_00,
                    "vendor_tax_id_ref": "BN-774120998RT0001",
                },
                {
                    "item_description": "Ground telemetry calibration & test suite",
                    "quantity": 1.0,
                    "unit_price_cents": 40_000_000_00,
                    "line_total_cents": 40_000_000_00,
                    "vendor_tax_id_ref": "BN-774120998RT0001",
                },
            ],
            evidence_locator="https://open.canada.ca/proactive-disclosure/dnd/DISB-DND-2026-001",
            artifact_sha256=ev_hash,
        )
        print("=== DND DISBURSEMENT & GATE STATUS ===")
        print(res, "\n")

        print("=== DND ITEMIZED RECEIPT LINES ===")
        for line in query_itemized_receipts(conn, department_code="DND"):
            print(
                f"  {line['disbursement_id']} #{line['line_number']}: "
                f"{line['item_description']} -> {fmt_cad(line['line_total_cents'])}"
            )

        chain_ok, chain_errs = verify_hash_chain(conn)
        tables_ok, table_errs = cross_verify_tables_against_ledger(conn)
        rg = get_receiver_general_summary(conn)
        recon = run_reconciliation_checks(conn)
        completeness = audit_receipt_completeness(conn)

        print("\n=== DND AUDIT SUMMARY ===")
        print(f"Hash chain valid       : {chain_ok} ({len(chain_errs)} errors)")
        print(f"Tables match ledger    : {tables_ok} ({len(table_errs)} mismatches)")
        print(f"RG net position        : {fmt_cad(rg['total_net_rg_position_cents'])}")
        print(f"Reconciliation passed  : {recon['passed']}")
        print(f"Unitemized items       : {len(completeness['unitemized_disbursements'])}")
        print(f"Line-sum mismatches    : {len(completeness['line_sum_mismatches'])}")
    finally:
        conn.close()


if __name__ == "__main__":
    run_dnd_budget_audit()
