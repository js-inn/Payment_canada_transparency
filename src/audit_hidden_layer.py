import sqlite3
import sys
from pathlib import Path

from open_gov_audit_queries import audit_receipt_completeness, fmt_cad
from treasury_audit_ledger import (
    cross_verify_tables_against_ledger,
    get_receiver_general_summary,
    verify_hash_chain,
)


def fmt_cad_exact(cents: int) -> str:
    return f"{fmt_cad(cents)} ({int(cents):,} cents)"


def inspect_hidden_layer(db_path: Path) -> None:
    if not db_path.exists():
        print(f"Database not found: {db_path}")
        return

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        print(f"=== HIDDEN LAYER FORENSIC SCAN: {db_path.name} ===")

        chain_ok, chain_errs = verify_hash_chain(conn)
        tables_ok, table_errs = cross_verify_tables_against_ledger(conn)
        completeness = audit_receipt_completeness(conn)
        rg = get_receiver_general_summary(conn)

        print(f"1. Hash chain intact        : {chain_ok} ({len(chain_errs)} issues)")
        for err in chain_errs:
            print(f"   [CHAIN ERR] {err}")

        print(f"2. Domain vs ledger match    : {tables_ok} ({len(table_errs)} issues)")
        for err in table_errs:
            print(f"   [TABLE ERR] {err}")

        unitemized = completeness["unitemized_disbursements"]
        mismatches = completeness["line_sum_mismatches"]
        print(f"3. Unitemized disbursements   : {len(unitemized)}")
        for row in unitemized:
            print(
                f"   [UNITEMIZED] {row['disbursement_id']} ({row['department_code']}) "
                f"-> {fmt_cad_exact(row['amount_cents'])}"
            )

        print(f"4. Line-sum mismatches       : {len(mismatches)}")
        for row in mismatches:
            lines_cents = row.get("itemized_sum_cents", row.get("receipt_line_sum_cents", 0))
            print(
                f"   [MISMATCH] {row['disbursement_id']} ({row['department_code']}): "
                f"disb={fmt_cad_exact(row['disbursement_cents'])}, "
                f"lines={fmt_cad_exact(lines_cents)}, "
                f"diff={fmt_cad_exact(row['diff_cents'])}"
            )

        evidence_count = conn.execute("SELECT COUNT(*) AS c FROM audit_evidence").fetchone()["c"]
        line_count = conn.execute("SELECT COUNT(*) AS c FROM itemized_receipt_lines").fetchone()["c"]
        event_count = conn.execute("SELECT COUNT(*) AS c FROM ledger_events").fetchone()["c"]
        print(
            f"5. Layer counts              : ledger_events={event_count}, "
            f"audit_evidence={evidence_count}, itemized_receipt_lines={line_count}"
        )
        print(f"6. RG net position           : {fmt_cad_exact(rg['total_net_rg_position_cents'])}")
    finally:
        conn.close()


if __name__ == "__main__":
    default_db = Path(__file__).resolve().parent / "dnd_audit_2026_27.db"
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else default_db
    inspect_hidden_layer(target)
