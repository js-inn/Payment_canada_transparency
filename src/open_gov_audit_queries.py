import csv
import hashlib
import json
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional

from realtime_receipt_gate import _insert_itemized_lines, init_gate_schema
from treasury_audit_ledger import (
    DEFAULT_RECEIVER_GENERAL,
    attach_audit_evidence,
    init_db,
    record_disbursement,
    record_program_allocation,
)


def parse_cad_cents(raw_val: Optional[str]) -> int:
    if not raw_val:
        return 0
    cleaned = raw_val.replace("$", "").replace(",", "").strip()
    if not cleaned:
        return 0
    try:
        dec = Decimal(cleaned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return int(dec * 100)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid currency value: {raw_val!r}") from exc


def fmt_cad(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    val = abs(int(cents))
    return f"{sign}${val // 100:,}.{val % 100:02d} CAD"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ingest_open_gov_disclosure_csv(
    conn: sqlite3.Connection,
    csv_path: Path,
    dataset_kind: str = "contracts",
    fiscal_year: str = "2026-2027",
    default_allocation_cents: int = 100_000_000_00,
) -> Dict[str, Any]:
    """
    Ingests a real Open Government Proactive Disclosure CSV (Contracts over $10k
    or Grants and Contributions) and records itemized scope/receipt entries
    when description and value fields are present.
    """
    raw_bytes = csv_path.read_bytes()
    file_sha256 = sha256_bytes(raw_bytes)
    seen_allocs = set()
    imported = 0

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, raw_row in enumerate(reader, start=1):
            row = {
                str(k).strip(): (
                    " | ".join(str(x) for x in v) if isinstance(v, list) else v
                )
                for k, v in raw_row.items()
                if k is not None
            }
            dept = (
                row.get("owner_org")
                or row.get("owner_org_title")
                or row.get("department")
                or "GC-OPEN-GOV"
            ).strip().upper()
            alloc_id = f"ALLOC-{fiscal_year}-{dept}-{dataset_kind.upper()}"

            if alloc_id not in seen_allocs:
                record_program_allocation(
                    conn,
                    allocation_id=alloc_id,
                    fiscal_year=fiscal_year,
                    department_code=dept,
                    program_code=f"OPEN_GOV_{dataset_kind.upper()}",
                    authority_type="proactive_disclosure",
                    allocated_cents=default_allocation_cents,
                    source_ref=f"open.canada.ca:{csv_path.name}",
                )
                seen_allocs.add(alloc_id)

            ref_no = (
                row.get("reference_number")
                or row.get("agreement_number")
                or row.get("procurement_id")
                or f"ROW-{idx:05d}"
            ).strip()
            disb_id = f"OG-{dataset_kind.upper()[:4]}-{dept}-{ref_no}"

            recipient = (
                row.get("vendor_name")
                or row.get("recipient_legal_name")
                or row.get("recipient_operating_name")
                or "DISCLOSED_RECIPIENT"
            ).strip()

            tx_date = (
                row.get("contract_date")
                or row.get("agreement_start_date")
                or row.get("award_date")
                or "2026-09-01"
            ).strip()

            amount_cents = parse_cad_cents(
                row.get("contract_value")
                or row.get("agreement_value")
                or row.get("original_value")
                or "0"
            )

            desc = (
                row.get("description_en")
                or row.get("naics_description_en")
                or row.get("prog_name_en")
                or row.get("purpose_en")
                or ""
            ).strip()

            has_itemized_desc = bool(desc) and amount_cents > 0
            status = "disclosed_itemized" if has_itemized_desc else "disclosed_unitemized"

            record_disbursement(
                conn,
                disbursement_id=disb_id,
                allocation_id=alloc_id,
                tx_date=tx_date,
                outflow_type=f"open_gov_{dataset_kind}",
                recipient_ref=recipient,
                amount_cents=amount_cents,
                clearing_ref=f"OPEN-GOV:{ref_no}",
                status=status,
                receiver_general_ref=DEFAULT_RECEIVER_GENERAL,
            )

            row_digest = sha256_bytes(
                f"{file_sha256}|{idx}|{json.dumps(row, sort_keys=True)}".encode("utf-8")
            )
            ev_id = f"EVID-{disb_id}"
            attach_audit_evidence(
                conn,
                evidence_id=ev_id,
                target_record_type="disbursements",
                target_record_id=disb_id,
                evidence_kind=f"open_canada_{dataset_kind}_csv",
                source_locator=f"open.canada.ca://{csv_path.name}#row={idx}",
                artifact_sha256=row_digest,
            )

            if has_itemized_desc:
                _insert_itemized_lines(
                    conn,
                    disbursement_id=disb_id,
                    evidence_id=ev_id,
                    itemized_lines=[
                        {
                            "item_description": desc,
                            "quantity": 1.0,
                            "unit_price_cents": amount_cents,
                            "line_total_cents": amount_cents,
                            "vendor_tax_id_ref": row.get("vendor_postal_code") or None,
                        }
                    ],
                )

            imported += 1

    return {
        "file": str(csv_path),
        "file_sha256": file_sha256,
        "rows_imported": imported,
    }


def query_itemized_receipts(
    conn: sqlite3.Connection,
    department_code: Optional[str] = None,
    recipient_contains: Optional[str] = None,
    disbursement_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    sql = """
        SELECT
            irl.line_id,
            irl.disbursement_id,
            pa.department_code,
            d.tx_date,
            d.recipient_ref,
            d.amount_cents AS disbursement_amount_cents,
            irl.line_number,
            irl.item_description,
            irl.quantity,
            irl.unit_price_cents,
            irl.line_total_cents,
            irl.evidence_id,
            ae.artifact_sha256,
            ae.source_locator
        FROM itemized_receipt_lines irl
        JOIN disbursements d ON d.disbursement_id = irl.disbursement_id
        JOIN program_allocations pa ON pa.allocation_id = d.allocation_id
        LEFT JOIN audit_evidence ae ON ae.evidence_id = irl.evidence_id
        WHERE 1=1
    """
    params: List[Any] = []
    if department_code:
        sql += " AND UPPER(pa.department_code) = UPPER(?)"
        params.append(department_code)
    if recipient_contains:
        sql += " AND UPPER(d.recipient_ref) LIKE UPPER(?)"
        params.append(f"%{recipient_contains}%")
    if disbursement_id:
        sql += " AND irl.disbursement_id = ?"
        params.append(disbursement_id)

    sql += " ORDER BY d.tx_date ASC, irl.disbursement_id ASC, irl.line_number ASC"
    rows = conn.execute(sql, params).fetchall()

    return [
        {
            "line_id": r[0],
            "disbursement_id": r[1],
            "department_code": r[2],
            "tx_date": r[3],
            "recipient_ref": r[4],
            "disbursement_amount_cents": int(r[5]),
            "line_number": int(r[6]),
            "item_description": r[7],
            "quantity": float(r[8]),
            "unit_price_cents": int(r[9]),
            "line_total_cents": int(r[10]),
            "evidence_id": r[11],
            "artifact_sha256": r[12],
            "source_locator": r[13],
        }
        for r in rows
    ]


def audit_receipt_completeness(conn: sqlite3.Connection) -> Dict[str, Any]:
    """
    Auditor helper: finds disbursements missing itemized lines, missing evidence,
    or where itemized line totals do not equal the disbursement amount.
    """
    missing_lines = conn.execute(
        """
        SELECT d.disbursement_id, pa.department_code, d.recipient_ref, d.amount_cents
        FROM disbursements d
        JOIN program_allocations pa ON pa.allocation_id = d.allocation_id
        WHERE NOT EXISTS (
            SELECT 1 FROM itemized_receipt_lines irl
            WHERE irl.disbursement_id = d.disbursement_id
        )
        ORDER BY d.disbursement_id ASC
        """
    ).fetchall()

    mismatched_sums = conn.execute(
        """
        SELECT
            d.disbursement_id,
            pa.department_code,
            d.recipient_ref,
            d.amount_cents,
            COALESCE(SUM(irl.line_total_cents), 0) AS itemized_sum_cents
        FROM disbursements d
        JOIN program_allocations pa ON pa.allocation_id = d.allocation_id
        JOIN itemized_receipt_lines irl ON irl.disbursement_id = d.disbursement_id
        GROUP BY d.disbursement_id, pa.department_code, d.recipient_ref, d.amount_cents
        HAVING COALESCE(SUM(irl.line_total_cents), 0) != d.amount_cents
        ORDER BY d.disbursement_id ASC
        """
    ).fetchall()

    return {
        "unitemized_disbursements": [
            {
                "disbursement_id": r[0],
                "department_code": r[1],
                "recipient_ref": r[2],
                "amount_cents": int(r[3]),
            }
            for r in missing_lines
        ],
        "line_sum_mismatches": [
            {
                "disbursement_id": r[0],
                "department_code": r[1],
                "recipient_ref": r[2],
                "disbursement_cents": int(r[3]),
                "itemized_sum_cents": int(r[4]),
                "diff_cents": int(r[4]) - int(r[3]),
            }
            for r in mismatched_sums
        ],
    }


def run_open_gov_receipt_test(csv_arg: Optional[str] = None) -> None:
    src_dir = Path(__file__).resolve().parent
    db_path = src_dir / "opengov_audit_test.db"
    if db_path.exists():
        db_path.unlink()

    if csv_arg:
        csv_path = Path(csv_arg)
    else:
        csv_path = src_dir / "sample_open_gov_contracts.csv"
        csv_path.write_text(
            "\n".join(
                [
                    "reference_number,owner_org,vendor_name,contract_date,contract_value,description_en",
                    "C-2026-0041,ISED,NORTHERN QUANTUM LABS INC.,2026-09-10,$1,450,000.00,Quantum sensing & photonics calibration milestones",
                    "C-2026-0042,PSPC,PRAIRIE CIVIC INFRASTRUCTURE LTD.,2026-09-18,$890,500.00,Federal facility energy retrofit & metering",
                    "C-2026-0043,DND,ARCTIC MARITIME TELEMETRY CORP.,2026-09-25,$325,000.00,",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    conn = init_db(db_path)
    init_gate_schema(conn)
    try:
        ingest_meta = ingest_open_gov_disclosure_csv(conn, csv_path, dataset_kind="contracts")
        print("=== OPEN GOV CSV INGESTION ===")
        print(ingest_meta, "\n")

        print("=== ITEMIZED RECEIPT QUERY: DEPARTMENT = ISED ===")
        for line in query_itemized_receipts(conn, department_code="ISED"):
            print(
                f"  {line['disbursement_id']} | {line['tx_date']} | {line['recipient_ref']} | "
                f"{line['item_description']} -> {fmt_cad(line['line_total_cents'])} "
                f"[sha256={line['artifact_sha256'][:12]}...]"
            )

        print("\n=== AUDITOR COMPLETENESS & LINE-SUM CHECK ===")
        audit = audit_receipt_completeness(conn)
        print("Unitemized disbursements:", audit["unitemized_disbursements"])
        print("Line sum mismatches     :", audit["line_sum_mismatches"])
    finally:
        conn.close()


if __name__ == "__main__":
    import sys

    run_open_gov_receipt_test(sys.argv[1] if len(sys.argv) > 1 else None)
