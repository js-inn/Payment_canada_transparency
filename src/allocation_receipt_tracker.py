import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from treasury_audit_ledger import (
    cross_verify_tables_against_ledger,
    init_db,
    verify_hash_chain,
)


def fmt_cad(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    abs_cents = abs(int(cents))
    return f"{sign}${abs_cents // 100:,}.{abs_cents % 100:02d} CAD"


def trace_allocation_receipts(
    conn: sqlite3.Connection,
    allocation_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Follows each program allocation from its authorized cap into disbursements
    and attached audit_evidence receipts.
    """
    sql = """
        SELECT
            allocation_id, fiscal_year, department_code, program_code,
            authority_type, allocated_cents, currency, source_ref
        FROM program_allocations
    """
    params: List[Any] = []
    if allocation_id:
        sql += " WHERE allocation_id = ?"
        params.append(allocation_id)
    sql += " ORDER BY fiscal_year ASC, department_code ASC, allocation_id ASC"

    alloc_rows = conn.execute(sql, params).fetchall()
    traced: List[Dict[str, Any]] = []

    for row in alloc_rows:
        (
            alloc_id,
            fy,
            dept,
            prog,
            auth_type,
            allocated_cents,
            currency,
            alloc_source,
        ) = row
        alloc_int = int(allocated_cents)

        disb_rows = conn.execute(
            """
            SELECT
                disbursement_id, tx_date, outflow_type, recipient_ref,
                amount_cents, receiver_general_ref, clearing_ref, status
            FROM disbursements
            WHERE allocation_id = ?
            ORDER BY tx_date ASC, disbursement_id ASC
            """,
            (alloc_id,),
        ).fetchall()

        items: List[Dict[str, Any]] = []
        disbursed_total = 0
        verified_receipt_cents = 0
        missing_receipt_cents = 0

        for d_row in disb_rows:
            (
                disb_id,
                tx_date,
                outflow_type,
                recipient_ref,
                amt_cents,
                rg_ref,
                clearing_ref,
                status,
            ) = d_row
            amt_int = int(amt_cents)
            disbursed_total += amt_int

            ev_rows = conn.execute(
                """
                SELECT
                    evidence_id, evidence_kind, source_locator,
                    artifact_sha256, recorded_at
                FROM audit_evidence
                WHERE target_record_type = 'disbursements'
                  AND target_record_id = ?
                ORDER BY recorded_at ASC, evidence_id ASC
                """,
                (disb_id,),
            ).fetchall()

            receipts = [
                {
                    "evidence_id": ev[0],
                    "evidence_kind": ev[1],
                    "source_locator": ev[2],
                    "artifact_sha256": ev[3],
                    "recorded_at": ev[4],
                }
                for ev in ev_rows
            ]

            has_receipt = len(receipts) > 0
            if has_receipt:
                verified_receipt_cents += amt_int
            else:
                missing_receipt_cents += amt_int

            items.append(
                {
                    "disbursement_id": disb_id,
                    "tx_date": tx_date,
                    "outflow_type": outflow_type,
                    "recipient_ref": recipient_ref,
                    "amount_cents": amt_int,
                    "receiver_general_ref": rg_ref,
                    "clearing_ref": clearing_ref,
                    "status": status,
                    "receipt_status": "RECEIPT_VERIFIED" if has_receipt else "MISSING_RECEIPT",
                    "receipts": receipts,
                }
            )

        remaining_cents = alloc_int - disbursed_total
        overage_cents = max(0, disbursed_total - alloc_int)

        traced.append(
            {
                "allocation_id": alloc_id,
                "fiscal_year": fy,
                "department_code": dept,
                "program_code": prog,
                "authority_type": auth_type,
                "source_ref": alloc_source,
                "currency": currency,
                "allocated_cents": alloc_int,
                "disbursed_cents": disbursed_total,
                "remaining_cents": remaining_cents,
                "overage_cents": overage_cents,
                "verified_receipt_cents": verified_receipt_cents,
                "missing_receipt_cents": missing_receipt_cents,
                "items": items,
            }
        )

    return traced


def render_itemized_receipt(
    conn: sqlite3.Connection,
    allocation_id: Optional[str] = None,
) -> str:
    traces = trace_allocation_receipts(conn, allocation_id=allocation_id)
    chain_ok, chain_errs = verify_hash_chain(conn)
    tables_ok, table_errs = cross_verify_tables_against_ledger(conn)

    lines: List[str] = []
    lines.append("=" * 76)
    lines.append("PAYMENT CANADA TRANSPARENCY — ITEMIZED ALLOCATION & RECEIPT STATEMENT")
    lines.append("=" * 76)
    lines.append(f"Ledger Hash Chain : {'VALID' if chain_ok else 'COMPROMISED'}")
    lines.append(f"Table Cross-Check : {'MATCHED' if tables_ok else 'MISMATCH DETECTED'}")
    for err in chain_errs + table_errs:
        lines.append(f"  ! INTEGRITY ALERT: {err}")

    if not traces:
        lines.append("\nNo program allocations found in ledger.")
        lines.append("=" * 76)
        return "\n".join(lines)

    for tr in traces:
        lines.append("-" * 76)
        lines.append(
            f"ALLOCATION : {tr['allocation_id']} | [{tr['department_code']}] {tr['program_code']}"
        )
        lines.append(
            f"FY / Auth  : {tr['fiscal_year']} | Authority: {tr['authority_type']} | Source: {tr['source_ref']}"
        )
        lines.append(f"Allocated  : {fmt_cad(tr['allocated_cents'])}")
        lines.append(f"Disbursed  : {fmt_cad(tr['disbursed_cents'])}")
        if tr["overage_cents"] > 0:
            lines.append(f"OVERAGE    : +{fmt_cad(tr['overage_cents'])} OVER AUTHORIZED ALLOCATION")
        else:
            lines.append(f"Remaining  : {fmt_cad(tr['remaining_cents'])}")
        lines.append(
            f"Receipts   : Verified {fmt_cad(tr['verified_receipt_cents'])} | "
            f"Missing {fmt_cad(tr['missing_receipt_cents'])}"
        )

        lines.append("\n  ITEMIZED LINE ITEMS & RECEIPTS:")
        if not tr["items"]:
            lines.append("    (No disbursements recorded against this allocation yet.)")
        else:
            for idx, item in enumerate(tr["items"], start=1):
                tag = "[RECEIPT VERIFIED]" if item["receipt_status"] == "RECEIPT_VERIFIED" else "[MISSING RECEIPT]"
                lines.append(
                    f"    {idx:02d}. {item['tx_date']} | {item['disbursement_id']} | "
                    f"{fmt_cad(item['amount_cents'])} {tag}"
                )
                lines.append(f"        Payee / Ref : {item['recipient_ref']}")
                lines.append(
                    f"        Type / Rail : {item['outflow_type']} | RG: {item['receiver_general_ref']} | "
                    f"Clearing: {item['clearing_ref'] or 'NONE'}"
                )
                lines.append(f"        Status      : {item['status']}")
                if item["receipts"]:
                    for rc in item["receipts"]:
                        lines.append(
                            f"        Receipt ID  : {rc['evidence_id']} ({rc['evidence_kind']})"
                        )
                        lines.append(f"        SHA-256     : {rc['artifact_sha256']}")
                        lines.append(f"        Locator     : {rc['source_locator']}")
                else:
                    lines.append("        Receipt ID  : NONE ATTACHED (Unverified payout line item)")

    lines.append("=" * 76)
    return "\n".join(lines)


def main(db_arg: Optional[str] = None, alloc_arg: Optional[str] = None) -> None:
    src_dir = Path(__file__).resolve().parent
    if db_arg:
        db_path = Path(db_arg)
    elif (src_dir / "public_records_demo.db").exists():
        db_path = src_dir / "public_records_demo.db"
    else:
        db_path = src_dir / "treasury_audit.db"

    conn = init_db(db_path)
    try:
        print(f"Using ledger DB: {db_path}\n")
        print(render_itemized_receipt(conn, allocation_id=alloc_arg))
    finally:
        conn.close()


if __name__ == "__main__":
    import sys

    db_file_arg = sys.argv[1] if len(sys.argv) > 1 else None
    allocation_id_arg = sys.argv[2] if len(sys.argv) > 2 else None
    main(db_file_arg, allocation_id_arg)
