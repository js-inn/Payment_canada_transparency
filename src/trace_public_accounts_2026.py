from pathlib import Path

from open_gov_audit_queries import fmt_cad
from treasury_audit_ledger import (
    cross_verify_tables_against_ledger,
    get_receiver_general_summary,
    init_db,
    record_disbursement,
    record_program_allocation,
    record_tax_inflow,
    run_reconciliation_checks,
    verify_hash_chain,
)


def run_trace() -> None:
    db_path = Path(__file__).resolve().parent / "public_accounts_2026.db"
    if db_path.exists():
        db_path.unlink()

    conn = init_db(db_path)
    try:
        # Public Accounts 2026 revenue streams (in cents): total $526.4B
        revenues = [
            ("REV-2026-PIT", "personal_income_tax", 247_700_000_000_00),
            ("REV-2026-CIT", "corporate_income_tax", 104_200_000_000_00),
            ("REV-2026-OTHER-REV", "other_revenues", 52_300_000_000_00),
            ("REV-2026-GST", "gst_revenue", 51_800_000_000_00),
            ("REV-2026-EI", "ei_premiums", 32_500_000_000_00),
            ("REV-2026-OTHER-TAX", "other_taxes_and_duties", 23_300_000_000_00),
            ("REV-2026-NRIT", "non_resident_income_tax", 14_500_000_000_00),
        ]
        for inf_id, stream, cents in revenues:
            record_tax_inflow(
                conn,
                inflow_id=inf_id,
                fiscal_year="2025-2026",
                reporting_period="2025-2026-ANNUAL",
                revenue_stream=stream,
                amount_cents=cents,
                source_ref="public_accounts_2026_vol1",
            )

        # Public Accounts 2026 expense buckets (in cents): total $565.7B
        expenses = [
            ("ALLOC-2026-PERSONS", "GOV_WIDE", "MAJOR_TRANSFERS_TO_PERSONS", "statutory", 141_700_000_000_00),
            ("ALLOC-2026-OPERATING", "GOV_WIDE", "OTHER_OPERATING_EXPENSES", "voted_and_stat", 131_000_000_000_00),
            ("ALLOC-2026-PROVINCES", "FIN", "MAJOR_TRANSFERS_TO_GOVTS", "statutory", 110_800_000_000_00),
            ("ALLOC-2026-OTHER-XFER", "GOV_WIDE", "OTHER_TRANSFER_PAYMENTS", "voted_and_stat", 110_700_000_000_00),
            ("ALLOC-2026-DEBT-INT", "FIN", "PUBLIC_DEBT_CHARGES", "statutory", 53_500_000_000_00),
            ("ALLOC-2026-ACTUARIAL", "GOV_WIDE", "NET_ACTUARIAL_LOSSES", "statutory", 13_600_000_000_00),
        ]
        for idx, (alloc_id, dept, prog, auth, cents) in enumerate(expenses, start=1):
            record_program_allocation(
                conn,
                allocation_id=alloc_id,
                fiscal_year="2025-2026",
                department_code=dept,
                program_code=prog,
                authority_type=auth,
                allocated_cents=cents,
                source_ref="public_accounts_2026_vol1",
            )
            record_disbursement(
                conn,
                disbursement_id=f"DISB-PA26-{idx:02d}",
                allocation_id=alloc_id,
                tx_date="2026-03-31",
                outflow_type="public_accounts_expense",
                recipient_ref=prog,
                amount_cents=cents,
                clearing_ref=f"PA2026-{idx:02d}",
                status="SETTLED",
            )

        rg = get_receiver_general_summary(conn)
        chain_ok, chain_errs = verify_hash_chain(conn)
        tables_ok, table_errs = cross_verify_tables_against_ledger(conn)
        recon = run_reconciliation_checks(conn)

        print("=== PUBLIC ACCOUNTS 2026 FLOW TRACE ===")
        print(f"Total inflows recorded : {fmt_cad(rg['total_inflows_cents'])}")
        print(f"Total outflows recorded: {fmt_cad(rg['total_outflows_cents'])}")
        print(f"Net flow balance       : {fmt_cad(rg['total_net_rg_position_cents'])}")
        print(f"Hash chain valid       : {chain_ok} ({len(chain_errs)} errors)")
        print(f"Tables match ledger    : {tables_ok} ({len(table_errs)} mismatches)")
        print(f"Reconciliation passed  : {recon['passed']}")
    finally:
        conn.close()


if __name__ == "__main__":
    run_trace()
