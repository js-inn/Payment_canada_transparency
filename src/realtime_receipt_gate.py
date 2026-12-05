import hashlib
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from treasury_audit_ledger import (
    DEFAULT_RECEIVER_GENERAL,
    append_ledger_event,
    attach_audit_evidence,
    init_db,
    record_disbursement,
    record_program_allocation,
    utc_now_iso,
)


def init_gate_schema(conn: sqlite3.Connection) -> None:
    """
    Adds real-time agency compliance holds and itemized line-item receipt tables
    on top of the core treasury audit ledger.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS agency_compliance_holds (
            hold_id TEXT PRIMARY KEY,
            department_code TEXT NOT NULL,
            minister_or_head_ref TEXT NOT NULL,
            trigger_disbursement_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('HOLD_ACTIVE', 'CLEARED')),
            flagged_at TEXT NOT NULL,
            cleared_at TEXT
        );

        CREATE TABLE IF NOT EXISTS itemized_receipt_lines (
            line_id TEXT PRIMARY KEY,
            disbursement_id TEXT NOT NULL REFERENCES disbursements(disbursement_id),
            evidence_id TEXT NOT NULL REFERENCES audit_evidence(evidence_id),
            line_number INTEGER NOT NULL,
            item_description TEXT NOT NULL,
            quantity REAL NOT NULL DEFAULT 1.0,
            unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
            line_total_cents INTEGER NOT NULL CHECK (line_total_cents >= 0),
            vendor_tax_id_ref TEXT,
            recorded_at TEXT NOT NULL
        );
        """
    )
    conn.commit()


def is_agency_held(conn: sqlite3.Connection, department_code: str) -> Tuple[bool, List[Dict[str, Any]]]:
    rows = conn.execute(
        """
        SELECT hold_id, department_code, minister_or_head_ref,
               trigger_disbursement_id, reason, status, flagged_at
        FROM agency_compliance_holds
        WHERE department_code = ? AND status = 'HOLD_ACTIVE'
        ORDER BY flagged_at ASC
        """,
        (department_code.upper(),),
    ).fetchall()
    holds = [
        {
            "hold_id": r[0],
            "department_code": r[1],
            "minister_or_head_ref": r[2],
            "trigger_disbursement_id": r[3],
            "reason": r[4],
            "status": r[5],
            "flagged_at": r[6],
        }
        for r in rows
    ]
    return len(holds) > 0, holds


def flag_and_hold_agency(
    conn: sqlite3.Connection,
    department_code: str,
    minister_or_head_ref: str,
    trigger_disbursement_id: str,
    reason: str,
) -> str:
    dept = department_code.upper()
    ts = utc_now_iso()
    hold_id = f"HOLD-{dept}-{trigger_disbursement_id}"
    record = {
        "hold_id": hold_id,
        "department_code": dept,
        "minister_or_head_ref": minister_or_head_ref,
        "trigger_disbursement_id": trigger_disbursement_id,
        "reason": reason,
        "status": "HOLD_ACTIVE",
        "flagged_at": ts,
        "cleared_at": None,
    }
    with conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO agency_compliance_holds (
                hold_id, department_code, minister_or_head_ref,
                trigger_disbursement_id, reason, status, flagged_at, cleared_at
            ) VALUES (:hold_id, :department_code, :minister_or_head_ref,
                      :trigger_disbursement_id, :reason, :status, :flagged_at, :cleared_at)
            """,
            record,
        )
        return append_ledger_event(conn, "AGENCY_FLAGGED_AND_HELD", hold_id, record, ts)


def realtime_allocate_with_gate(
    conn: sqlite3.Connection,
    allocation_id: str,
    fiscal_year: str,
    department_code: str,
    program_code: str,
    authority_type: str,
    allocated_cents: int,
    source_ref: str,
) -> str:
    dept = department_code.upper()
    held, holds = is_agency_held(conn, dept)
    if held:
        reasons = "; ".join(f"{h['hold_id']} ({h['reason']})" for h in holds)
        raise PermissionError(
            f"REALTIME GATE BLOCKED ALLOCATION {allocation_id}: "
            f"Agency [{dept}] is FLAGGED & HELD until missing receipts/evidence are filed -> {reasons}"
        )
    return record_program_allocation(
        conn,
        allocation_id=allocation_id,
        fiscal_year=fiscal_year,
        department_code=dept,
        program_code=program_code,
        authority_type=authority_type,
        allocated_cents=allocated_cents,
        source_ref=source_ref,
    )


def realtime_disburse_with_receipt_check(
    conn: sqlite3.Connection,
    disbursement_id: str,
    allocation_id: str,
    department_code: str,
    minister_or_head_ref: str,
    tx_date: str,
    outflow_type: str,
    recipient_ref: str,
    amount_cents: int,
    clearing_ref: Optional[str],
    itemized_lines: Optional[List[Dict[str, Any]]] = None,
    evidence_locator: Optional[str] = None,
    artifact_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    dept = department_code.upper()
    held, holds = is_agency_held(conn, dept)
    if held:
        reasons = "; ".join(h["hold_id"] for h in holds)
        raise PermissionError(
            f"REALTIME GATE BLOCKED DISBURSEMENT {disbursement_id}: "
            f"Agency [{dept}] is currently under compliance hold ({reasons})."
        )

    has_complete_receipt = bool(itemized_lines and evidence_locator and artifact_sha256)
    if itemized_lines:
        lines_sum = sum(int(item["line_total_cents"]) for item in itemized_lines)
        if lines_sum != amount_cents:
            has_complete_receipt = False

    status = "settled_receipt_verified" if has_complete_receipt else "FLAGGED_MISSING_RECEIPT"
    record_disbursement(
        conn,
        disbursement_id=disbursement_id,
        allocation_id=allocation_id,
        tx_date=tx_date,
        outflow_type=outflow_type,
        recipient_ref=recipient_ref,
        amount_cents=amount_cents,
        clearing_ref=clearing_ref,
        status=status,
        receiver_general_ref=DEFAULT_RECEIVER_GENERAL,
    )

    if not has_complete_receipt:
        flag_and_hold_agency(
            conn,
            department_code=dept,
            minister_or_head_ref=minister_or_head_ref,
            trigger_disbursement_id=disbursement_id,
            reason=f"Disbursement {disbursement_id} ({amount_cents} cents) lacks real-time itemized receipt & evidence",
        )
        return {
            "disbursement_id": disbursement_id,
            "department_code": dept,
            "receipt_verified": False,
            "agency_status": "FLAGGED_AND_HELD",
        }

    evidence_id = f"EVID-{disbursement_id}"
    attach_audit_evidence(
        conn,
        evidence_id=evidence_id,
        target_record_type="disbursements",
        target_record_id=disbursement_id,
        evidence_kind="realtime_itemized_taxpayer_receipt",
        source_locator=evidence_locator,
        artifact_sha256=artifact_sha256,
    )
    _insert_itemized_lines(conn, disbursement_id, evidence_id, itemized_lines)
    return {
        "disbursement_id": disbursement_id,
        "department_code": dept,
        "receipt_verified": True,
        "agency_status": "COMPLIANT",
    }


def _insert_itemized_lines(
    conn: sqlite3.Connection,
    disbursement_id: str,
    evidence_id: str,
    itemized_lines: List[Dict[str, Any]],
) -> None:
    ts = utc_now_iso()
    with conn:
        for idx, item in enumerate(itemized_lines, start=1):
            line_id = f"LINE-{disbursement_id}-{idx:03d}"
            row = {
                "line_id": line_id,
                "disbursement_id": disbursement_id,
                "evidence_id": evidence_id,
                "line_number": idx,
                "item_description": item["item_description"],
                "quantity": float(item.get("quantity", 1.0)),
                "unit_price_cents": int(item["unit_price_cents"]),
                "line_total_cents": int(item["line_total_cents"]),
                "vendor_tax_id_ref": item.get("vendor_tax_id_ref"),
                "recorded_at": ts,
            }
            conn.execute(
                """
                INSERT INTO itemized_receipt_lines (
                    line_id, disbursement_id, evidence_id, line_number,
                    item_description, quantity, unit_price_cents,
                    line_total_cents, vendor_tax_id_ref, recorded_at
                ) VALUES (:line_id, :disbursement_id, :evidence_id, :line_number,
                          :item_description, :quantity, :unit_price_cents,
                          :line_total_cents, :vendor_tax_id_ref, :recorded_at)
                """,
                row,
            )
            append_ledger_event(conn, "ITEMIZED_RECEIPT_LINE_RECORDED", line_id, row, ts)


def submit_missing_receipt_and_clear_hold(
    conn: sqlite3.Connection,
    disbursement_id: str,
    itemized_lines: List[Dict[str, Any]],
    evidence_locator: str,
    artifact_sha256: str,
) -> Dict[str, Any]:
    row = conn.execute(
        """
        SELECT d.amount_cents, pa.department_code
        FROM disbursements d
        JOIN program_allocations pa ON pa.allocation_id = d.allocation_id
        WHERE d.disbursement_id = ?
        """,
        (disbursement_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Unknown disbursement_id: {disbursement_id}")

    expected_cents, dept = int(row[0]), str(row[1]).upper()
    lines_sum = sum(int(item["line_total_cents"]) for item in itemized_lines)
    if lines_sum != expected_cents:
        raise ValueError(
            f"Itemized receipt total ({lines_sum} cents) does not match disbursement ({expected_cents} cents)"
        )

    evidence_id = f"EVID-{disbursement_id}"
    attach_audit_evidence(
        conn,
        evidence_id=evidence_id,
        target_record_type="disbursements",
        target_record_id=disbursement_id,
        evidence_kind="remediated_itemized_taxpayer_receipt",
        source_locator=evidence_locator,
        artifact_sha256=artifact_sha256,
    )
    _insert_itemized_lines(conn, disbursement_id, evidence_id, itemized_lines)

    ts = utc_now_iso()
    with conn:
        conn.execute(
            "UPDATE disbursements SET status = 'settled_receipt_verified' WHERE disbursement_id = ?",
            (disbursement_id,),
        )
        conn.execute(
            """
            UPDATE agency_compliance_holds
            SET status = 'CLEARED', cleared_at = ?
            WHERE trigger_disbursement_id = ? AND status = 'HOLD_ACTIVE'
            """,
            (ts, disbursement_id),
        )
        append_ledger_event(
            conn,
            "AGENCY_HOLD_CLEARED",
            f"HOLD-{dept}-{disbursement_id}",
            {
                "department_code": dept,
                "disbursement_id": disbursement_id,
                "evidence_id": evidence_id,
                "cleared_at": ts,
            },
            ts,
        )

    still_held, remaining = is_agency_held(conn, dept)
    return {
        "department_code": dept,
        "disbursement_id": disbursement_id,
        "hold_cleared": not still_held,
        "remaining_holds": len(remaining),
    }


def run_ised_realtime_gate_demo() -> None:
    db_path = Path(__file__).resolve().parent / "realtime_gate_demo.db"
    if db_path.exists():
        db_path.unlink()

    conn = init_db(db_path)
    init_gate_schema(conn)
    try:
        print("=== STEP 1: Initial Real-Time Allocation to ISED ===")
        realtime_allocate_with_gate(
            conn,
            allocation_id="ALLOC-2026-ISED-01",
            fiscal_year="2026-2027",
            department_code="ISED",
            program_code="INNOVATION_R_AND_D_GRANT",
            authority_type="voted",
            allocated_cents=10_000_000_00,
            source_ref="main_estimates_2026_ised",
        )
        print("Allocated $10,000,000.00 CAD to ISED.\n")

        print("=== STEP 2: ISED Disburses $2,500,000.00 WITHOUT Itemized Receipt ===")
        res1 = realtime_disburse_with_receipt_check(
            conn,
            disbursement_id="DISB-ISED-2026-001",
            allocation_id="ALLOC-2026-ISED-01",
            department_code="ISED",
            minister_or_head_ref="MINISTER_OF_ISED",
            tx_date="2026-12-04",
            outflow_type="contribution_payout",
            recipient_ref="VENDOR_9912_TECH_CORP",
            amount_cents=2_500_000_00,
            clearing_ref="LYNX-20261204-7710",
            itemized_lines=None,
        )
        print("Disbursement Result:", res1, "\n")

        print("=== STEP 3: Attempt New Allocation to ISED While Flagged & Held ===")
        try:
            realtime_allocate_with_gate(
                conn,
                allocation_id="ALLOC-2026-ISED-02",
                fiscal_year="2026-2027",
                department_code="ISED",
                program_code="AI_COMPUTE_FUND",
                authority_type="voted",
                allocated_cents=5_000_000_00,
                source_ref="supp_estimates_2026_ised",
            )
        except PermissionError as blocked:
            print("BLOCKED AS EXPECTED:", blocked, "\n")

        print("=== STEP 4: ISED Submits Itemized Receipt & Cryptographic Evidence ===")
        receipt_hash = hashlib.sha256(b"ISED-INV-2026-001-ITEMIZED-PDF").hexdigest()
        cleared = submit_missing_receipt_and_clear_hold(
            conn,
            disbursement_id="DISB-ISED-2026-001",
            itemized_lines=[
                {
                    "item_description": "Edge Sovereign Compute Nodes (100 units)",
                    "quantity": 100,
                    "unit_price_cents": 20_000_00,
                    "line_total_cents": 2_000_000_00,
                    "vendor_tax_id_ref": "BN-882190441RT0001",
                },
                {
                    "item_description": "Independent Security & Audit Verification",
                    "quantity": 1,
                    "unit_price_cents": 500_000_00,
                    "line_total_cents": 500_000_00,
                    "vendor_tax_id_ref": "BN-882190441RT0001",
                },
            ],
            evidence_locator="https://open.canada.ca/proactive-disclosure/ised/DISB-ISED-2026-001",
            artifact_sha256=receipt_hash,
        )
        print("Clearance Result:", cleared, "\n")

        print("=== STEP 5: Retry New Allocation to ISED After Receipt Verified ===")
        realtime_allocate_with_gate(
            conn,
            allocation_id="ALLOC-2026-ISED-02",
            fiscal_year="2026-2027",
            department_code="ISED",
            program_code="AI_COMPUTE_FUND",
            authority_type="voted",
            allocated_cents=5_000_000_00,
            source_ref="supp_estimates_2026_ised",
        )
        print("SUCCESS: New allocation ALLOC-2026-ISED-02 approved after receipt verification.")
    finally:
        conn.close()


if __name__ == "__main__":
    run_ised_realtime_gate_demo()
