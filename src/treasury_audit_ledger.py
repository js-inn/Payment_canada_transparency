import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

GENESIS_HASH = "GENESIS_ROOT_V1"
DEFAULT_RECEIVER_GENERAL = "RG-CANADA-CRF"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_json(data: Dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_event_hash(
    seq: int,
    event_type: str,
    prev_hash: str,
    canonical_payload: str,
) -> str:
    message = f"{seq}|{event_type}|{prev_hash}|{canonical_payload}".encode("utf-8")
    return hashlib.sha256(message).hexdigest()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tax_inflows (
            inflow_id TEXT PRIMARY KEY,
            fiscal_year TEXT NOT NULL,
            reporting_period TEXT NOT NULL,
            revenue_stream TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
            currency TEXT NOT NULL DEFAULT 'CAD',
            receiver_general_ref TEXT NOT NULL DEFAULT 'RG-CANADA-CRF',
            source_ref TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS program_allocations (
            allocation_id TEXT PRIMARY KEY,
            fiscal_year TEXT NOT NULL,
            department_code TEXT NOT NULL,
            program_code TEXT NOT NULL,
            authority_type TEXT NOT NULL,
            allocated_cents INTEGER NOT NULL CHECK (allocated_cents >= 0),
            currency TEXT NOT NULL DEFAULT 'CAD',
            source_ref TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS disbursements (
            disbursement_id TEXT PRIMARY KEY,
            allocation_id TEXT NOT NULL REFERENCES program_allocations(allocation_id),
            tx_date TEXT NOT NULL,
            outflow_type TEXT NOT NULL,
            recipient_ref TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
            currency TEXT NOT NULL DEFAULT 'CAD',
            receiver_general_ref TEXT NOT NULL DEFAULT 'RG-CANADA-CRF',
            clearing_ref TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS receiver_general_flows (
            rg_flow_id TEXT PRIMARY KEY,
            rg_account_ref TEXT NOT NULL DEFAULT 'RG-CANADA-CRF',
            direction TEXT NOT NULL CHECK (direction IN ('IN_TO_RG', 'OUT_FROM_RG')),
            related_record_type TEXT NOT NULL,
            related_record_id TEXT NOT NULL,
            tx_date TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
            currency TEXT NOT NULL DEFAULT 'CAD',
            clearing_ref TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_evidence (
            evidence_id TEXT PRIMARY KEY,
            target_record_type TEXT NOT NULL,
            target_record_id TEXT NOT NULL,
            evidence_kind TEXT NOT NULL,
            source_locator TEXT NOT NULL,
            artifact_sha256 TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ledger_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            record_id TEXT NOT NULL,
            canonical_payload TEXT NOT NULL,
            prev_hash TEXT NOT NULL,
            event_hash TEXT NOT NULL UNIQUE,
            recorded_at TEXT NOT NULL
        );
        """
    )
    _ensure_column(
        conn,
        "tax_inflows",
        "receiver_general_ref",
        f"TEXT NOT NULL DEFAULT '{DEFAULT_RECEIVER_GENERAL}'",
    )
    _ensure_column(
        conn,
        "disbursements",
        "receiver_general_ref",
        f"TEXT NOT NULL DEFAULT '{DEFAULT_RECEIVER_GENERAL}'",
    )
    conn.commit()
    return conn


def get_last_chain_state(conn: sqlite3.Connection) -> Tuple[int, str]:
    row = conn.execute(
        "SELECT seq, event_hash FROM ledger_events ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return 0, GENESIS_HASH
    return int(row[0]), str(row[1])


def append_ledger_event(
    conn: sqlite3.Connection,
    event_type: str,
    record_id: str,
    payload_dict: Dict[str, Any],
    recorded_at: str,
) -> str:
    last_seq, prev_hash = get_last_chain_state(conn)
    next_seq = last_seq + 1
    payload_str = canonical_json(payload_dict)
    event_hash = compute_event_hash(next_seq, event_type, prev_hash, payload_str)

    conn.execute(
        """
        INSERT INTO ledger_events (
            seq, event_type, record_id, canonical_payload, prev_hash, event_hash, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (next_seq, event_type, record_id, payload_str, prev_hash, event_hash, recorded_at),
    )
    return event_hash


def record_receiver_general_flow(
    conn: sqlite3.Connection,
    rg_flow_id: str,
    direction: str,
    related_record_type: str,
    related_record_id: str,
    tx_date: str,
    amount_cents: int,
    clearing_ref: str | None = None,
    rg_account_ref: str = DEFAULT_RECEIVER_GENERAL,
    currency: str = "CAD",
    recorded_at: str | None = None,
) -> str:
    ts = recorded_at or utc_now_iso()
    record = {
        "rg_flow_id": rg_flow_id,
        "rg_account_ref": rg_account_ref,
        "direction": direction,
        "related_record_type": related_record_type,
        "related_record_id": related_record_id,
        "tx_date": tx_date,
        "amount_cents": amount_cents,
        "currency": currency,
        "clearing_ref": clearing_ref,
        "created_at": ts,
    }
    conn.execute(
        """
        INSERT INTO receiver_general_flows (
            rg_flow_id, rg_account_ref, direction, related_record_type,
            related_record_id, tx_date, amount_cents, currency, clearing_ref, created_at
        ) VALUES (:rg_flow_id, :rg_account_ref, :direction, :related_record_type,
                  :related_record_id, :tx_date, :amount_cents, :currency, :clearing_ref, :created_at)
        """,
        record,
    )
    return append_ledger_event(conn, "RECEIVER_GENERAL_FLOW_RECORDED", rg_flow_id, record, ts)


def record_tax_inflow(
    conn: sqlite3.Connection,
    inflow_id: str,
    fiscal_year: str,
    reporting_period: str,
    revenue_stream: str,
    amount_cents: int,
    source_ref: str,
    currency: str = "CAD",
    receiver_general_ref: str = DEFAULT_RECEIVER_GENERAL,
    record_rg_flow: bool = True,
) -> str:
    ts = utc_now_iso()
    record = {
        "inflow_id": inflow_id,
        "fiscal_year": fiscal_year,
        "reporting_period": reporting_period,
        "revenue_stream": revenue_stream,
        "amount_cents": amount_cents,
        "currency": currency,
        "receiver_general_ref": receiver_general_ref,
        "source_ref": source_ref,
        "created_at": ts,
    }
    with conn:
        conn.execute(
            """
            INSERT INTO tax_inflows (
                inflow_id, fiscal_year, reporting_period, revenue_stream,
                amount_cents, currency, receiver_general_ref, source_ref, created_at
            ) VALUES (:inflow_id, :fiscal_year, :reporting_period, :revenue_stream,
                      :amount_cents, :currency, :receiver_general_ref, :source_ref, :created_at)
            """,
            record,
        )
        ev_hash = append_ledger_event(conn, "TAX_INFLOW_RECORDED", inflow_id, record, ts)
        if record_rg_flow:
            record_receiver_general_flow(
                conn,
                rg_flow_id=f"RGF-IN-{inflow_id}",
                direction="IN_TO_RG",
                related_record_type="tax_inflows",
                related_record_id=inflow_id,
                tx_date=reporting_period,
                amount_cents=amount_cents,
                clearing_ref=f"RG-DEPOSIT:{inflow_id}",
                rg_account_ref=receiver_general_ref,
                currency=currency,
                recorded_at=ts,
            )
        return ev_hash


def record_program_allocation(
    conn: sqlite3.Connection,
    allocation_id: str,
    fiscal_year: str,
    department_code: str,
    program_code: str,
    authority_type: str,
    allocated_cents: int,
    source_ref: str,
    currency: str = "CAD",
) -> str:
    ts = utc_now_iso()
    record = {
        "allocation_id": allocation_id,
        "fiscal_year": fiscal_year,
        "department_code": department_code,
        "program_code": program_code,
        "authority_type": authority_type,
        "allocated_cents": allocated_cents,
        "currency": currency,
        "source_ref": source_ref,
        "created_at": ts,
    }
    with conn:
        conn.execute(
            """
            INSERT INTO program_allocations (
                allocation_id, fiscal_year, department_code, program_code,
                authority_type, allocated_cents, currency, source_ref, created_at
            ) VALUES (:allocation_id, :fiscal_year, :department_code, :program_code,
                      :authority_type, :allocated_cents, :currency, :source_ref, :created_at)
            """,
            record,
        )
        return append_ledger_event(
            conn, "PROGRAM_ALLOCATION_RECORDED", allocation_id, record, ts
        )


def record_disbursement(
    conn: sqlite3.Connection,
    disbursement_id: str,
    allocation_id: str,
    tx_date: str,
    outflow_type: str,
    recipient_ref: str,
    amount_cents: int,
    clearing_ref: str | None,
    status: str,
    currency: str = "CAD",
    receiver_general_ref: str = DEFAULT_RECEIVER_GENERAL,
    record_rg_flow: bool = True,
) -> str:
    ts = utc_now_iso()
    record = {
        "disbursement_id": disbursement_id,
        "allocation_id": allocation_id,
        "tx_date": tx_date,
        "outflow_type": outflow_type,
        "recipient_ref": recipient_ref,
        "amount_cents": amount_cents,
        "currency": currency,
        "receiver_general_ref": receiver_general_ref,
        "clearing_ref": clearing_ref,
        "status": status,
        "created_at": ts,
    }
    with conn:
        conn.execute(
            """
            INSERT INTO disbursements (
                disbursement_id, allocation_id, tx_date, outflow_type,
                recipient_ref, amount_cents, currency, receiver_general_ref,
                clearing_ref, status, created_at
            ) VALUES (:disbursement_id, :allocation_id, :tx_date, :outflow_type,
                      :recipient_ref, :amount_cents, :currency, :receiver_general_ref,
                      :clearing_ref, :status, :created_at)
            """,
            record,
        )
        ev_hash = append_ledger_event(
            conn, "DISBURSEMENT_RECORDED", disbursement_id, record, ts
        )
        if record_rg_flow:
            record_receiver_general_flow(
                conn,
                rg_flow_id=f"RGF-OUT-{disbursement_id}",
                direction="OUT_FROM_RG",
                related_record_type="disbursements",
                related_record_id=disbursement_id,
                tx_date=tx_date,
                amount_cents=amount_cents,
                clearing_ref=clearing_ref,
                rg_account_ref=receiver_general_ref,
                currency=currency,
                recorded_at=ts,
            )
        return ev_hash


def attach_audit_evidence(
    conn: sqlite3.Connection,
    evidence_id: str,
    target_record_type: str,
    target_record_id: str,
    evidence_kind: str,
    source_locator: str,
    artifact_sha256: str,
) -> str:
    ts = utc_now_iso()
    record = {
        "evidence_id": evidence_id,
        "target_record_type": target_record_type,
        "target_record_id": target_record_id,
        "evidence_kind": evidence_kind,
        "source_locator": source_locator,
        "artifact_sha256": artifact_sha256,
        "recorded_at": ts,
    }
    with conn:
        conn.execute(
            """
            INSERT INTO audit_evidence (
                evidence_id, target_record_type, target_record_id,
                evidence_kind, source_locator, artifact_sha256, recorded_at
            ) VALUES (:evidence_id, :target_record_type, :target_record_id,
                      :evidence_kind, :source_locator, :artifact_sha256, :recorded_at)
            """,
            record,
        )
        return append_ledger_event(
            conn, "AUDIT_EVIDENCE_ATTACHED", evidence_id, record, ts
        )


def verify_hash_chain(conn: sqlite3.Connection) -> Tuple[bool, List[str]]:
    rows = conn.execute(
        """
        SELECT seq, event_type, record_id, canonical_payload, prev_hash, event_hash
        FROM ledger_events
        ORDER BY seq ASC
        """
    ).fetchall()

    errors: List[str] = []
    expected_seq = 1
    expected_prev_hash = GENESIS_HASH

    for row in rows:
        seq, event_type, record_id, canonical_payload, prev_hash, event_hash = row
        if seq != expected_seq:
            errors.append(
                f"Sequence gap at row: expected {expected_seq}, got {seq} (record_id={record_id})"
            )

        if prev_hash != expected_prev_hash:
            errors.append(
                f"Broken prev_hash link at seq={seq} (record_id={record_id}): expected {expected_prev_hash}, got {prev_hash}"
            )

        recomputed_hash = compute_event_hash(seq, event_type, prev_hash, canonical_payload)
        if recomputed_hash != event_hash:
            errors.append(
                f"Hash mismatch at seq={seq} (record_id={record_id}): stored={event_hash} != recomputed={recomputed_hash}"
            )

        expected_seq = seq + 1
        expected_prev_hash = event_hash

    return len(errors) == 0, errors


def cross_verify_tables_against_ledger(conn: sqlite3.Connection) -> Tuple[bool, List[str]]:
    mismatches: List[str] = []

    def _latest_payload(event_type: str, record_id: str) -> Dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT canonical_payload FROM ledger_events
            WHERE event_type = ? AND record_id = ?
            ORDER BY seq DESC LIMIT 1
            """,
            (event_type, record_id),
        ).fetchone()
        return json.loads(row[0]) if row else None

    for r in conn.execute(
        """
        SELECT inflow_id, fiscal_year, reporting_period, revenue_stream,
               amount_cents, currency, receiver_general_ref, source_ref, created_at
        FROM tax_inflows
        """
    ).fetchall():
        expected = {
            "inflow_id": r[0],
            "fiscal_year": r[1],
            "reporting_period": r[2],
            "revenue_stream": r[3],
            "amount_cents": int(r[4]),
            "currency": r[5],
            "receiver_general_ref": r[6],
            "source_ref": r[7],
            "created_at": r[8],
        }
        if _latest_payload("TAX_INFLOW_RECORDED", r[0]) != expected:
            mismatches.append(f"tax_inflows mismatch for {r[0]}")

    for r in conn.execute(
        """
        SELECT allocation_id, fiscal_year, department_code, program_code,
               authority_type, allocated_cents, currency, source_ref, created_at
        FROM program_allocations
        """
    ).fetchall():
        expected = {
            "allocation_id": r[0],
            "fiscal_year": r[1],
            "department_code": r[2],
            "program_code": r[3],
            "authority_type": r[4],
            "allocated_cents": int(r[5]),
            "currency": r[6],
            "source_ref": r[7],
            "created_at": r[8],
        }
        if _latest_payload("PROGRAM_ALLOCATION_RECORDED", r[0]) != expected:
            mismatches.append(f"program_allocations mismatch for {r[0]}")

    for r in conn.execute(
        """
        SELECT disbursement_id, allocation_id, tx_date, outflow_type,
               recipient_ref, amount_cents, currency, receiver_general_ref,
               clearing_ref, status, created_at
        FROM disbursements
        """
    ).fetchall():
        expected = {
            "disbursement_id": r[0],
            "allocation_id": r[1],
            "tx_date": r[2],
            "outflow_type": r[3],
            "recipient_ref": r[4],
            "amount_cents": int(r[5]),
            "currency": r[6],
            "receiver_general_ref": r[7],
            "clearing_ref": r[8],
            "status": r[9],
            "created_at": r[10],
        }
        if _latest_payload("DISBURSEMENT_RECORDED", r[0]) != expected:
            mismatches.append(f"disbursements mismatch for {r[0]}")

    for r in conn.execute(
        """
        SELECT rg_flow_id, rg_account_ref, direction, related_record_type,
               related_record_id, tx_date, amount_cents, currency, clearing_ref, created_at
        FROM receiver_general_flows
        """
    ).fetchall():
        expected = {
            "rg_flow_id": r[0],
            "rg_account_ref": r[1],
            "direction": r[2],
            "related_record_type": r[3],
            "related_record_id": r[4],
            "tx_date": r[5],
            "amount_cents": int(r[6]),
            "currency": r[7],
            "clearing_ref": r[8],
            "created_at": r[9],
        }
        if _latest_payload("RECEIVER_GENERAL_FLOW_RECORDED", r[0]) != expected:
            mismatches.append(f"receiver_general_flows mismatch for {r[0]}")

    for r in conn.execute(
        """
        SELECT evidence_id, target_record_type, target_record_id,
               evidence_kind, source_locator, artifact_sha256, recorded_at
        FROM audit_evidence
        """
    ).fetchall():
        expected = {
            "evidence_id": r[0],
            "target_record_type": r[1],
            "target_record_id": r[2],
            "evidence_kind": r[3],
            "source_locator": r[4],
            "artifact_sha256": r[5],
            "recorded_at": r[6],
        }
        if _latest_payload("AUDIT_EVIDENCE_ATTACHED", r[0]) != expected:
            mismatches.append(f"audit_evidence mismatch for {r[0]}")

    return len(mismatches) == 0, mismatches


def get_receiver_general_summary(conn: sqlite3.Connection) -> Dict[str, Any]:
    rows = conn.execute(
        """
        SELECT
            rg_account_ref,
            COALESCE(SUM(CASE WHEN direction = 'IN_TO_RG' THEN amount_cents ELSE 0 END), 0) AS in_cents,
            COALESCE(SUM(CASE WHEN direction = 'OUT_FROM_RG' THEN amount_cents ELSE 0 END), 0) AS out_cents
        FROM receiver_general_flows
        GROUP BY rg_account_ref
        ORDER BY rg_account_ref ASC
        """
    ).fetchall()

    accounts: List[Dict[str, Any]] = []
    total_in = 0
    total_out = 0
    for acct, in_c, out_c in rows:
        in_int = int(in_c)
        out_int = int(out_c)
        total_in += in_int
        total_out += out_int
        accounts.append(
            {
                "rg_account_ref": acct,
                "in_to_rg_cents": in_int,
                "out_from_rg_cents": out_int,
                "net_rg_position_cents": in_int - out_int,
            }
        )

    return {
        "accounts": accounts,
        "total_in_to_rg_cents": total_in,
        "total_out_from_rg_cents": total_out,
        "total_net_rg_position_cents": total_in - total_out,
    }


def check_allocation_caps(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            pa.allocation_id,
            pa.fiscal_year,
            pa.department_code,
            pa.program_code,
            pa.allocated_cents,
            COALESCE(SUM(d.amount_cents), 0) AS disbursed_cents
        FROM program_allocations pa
        LEFT JOIN disbursements d
            ON d.allocation_id = pa.allocation_id
        GROUP BY
            pa.allocation_id,
            pa.fiscal_year,
            pa.department_code,
            pa.program_code,
            pa.allocated_cents
        HAVING COALESCE(SUM(d.amount_cents), 0) > pa.allocated_cents
        ORDER BY pa.allocation_id ASC
        """
    ).fetchall()

    findings: List[Dict[str, Any]] = []
    for row in rows:
        allocation_id, fiscal_year, department_code, program_code, allocated_cents, disbursed_cents = row
        allocated_int = int(allocated_cents)
        disbursed_int = int(disbursed_cents)
        findings.append(
            {
                "check": "ALLOCATION_EXCEEDED",
                "allocation_id": allocation_id,
                "fiscal_year": fiscal_year,
                "department_code": department_code,
                "program_code": program_code,
                "allocated_cents": allocated_int,
                "disbursed_cents": disbursed_int,
                "overage_cents": disbursed_int - allocated_int,
            }
        )
    return findings


def check_missing_disbursement_evidence(
    conn: sqlite3.Connection,
) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            d.disbursement_id,
            d.allocation_id,
            d.tx_date,
            d.outflow_type,
            d.recipient_ref,
            d.amount_cents,
            d.status
        FROM disbursements d
        WHERE NOT EXISTS (
            SELECT 1
            FROM audit_evidence ae
            WHERE ae.target_record_type = 'disbursements'
              AND ae.target_record_id = d.disbursement_id
        )
        ORDER BY d.tx_date ASC, d.disbursement_id ASC
        """
    ).fetchall()

    findings: List[Dict[str, Any]] = []
    for row in rows:
        disbursement_id, allocation_id, tx_date, outflow_type, recipient_ref, amount_cents, status = row
        findings.append(
            {
                "check": "MISSING_AUDIT_EVIDENCE",
                "disbursement_id": disbursement_id,
                "allocation_id": allocation_id,
                "tx_date": tx_date,
                "outflow_type": outflow_type,
                "recipient_ref": recipient_ref,
                "amount_cents": int(amount_cents),
                "status": status,
            }
        )
    return findings


def run_reconciliation_checks(conn: sqlite3.Connection) -> Dict[str, Any]:
    over_allocations = check_allocation_caps(conn)
    missing_evidence = check_missing_disbursement_evidence(conn)
    rg_summary = get_receiver_general_summary(conn)
    return {
        "passed": len(over_allocations) == 0 and len(missing_evidence) == 0,
        "over_allocations": over_allocations,
        "missing_evidence": missing_evidence,
        "receiver_general": rg_summary,
    }


def run_demo() -> None:
    db_file = Path(__file__).resolve().parent / "treasury_audit.db"
    if db_file.exists():
        db_file.unlink()

    conn = init_db(db_file)
    try:
        record_tax_inflow(
            conn,
            inflow_id="INF-2026-Q1-PIT",
            fiscal_year="2026-2027",
            reporting_period="2026-Q1",
            revenue_stream="personal_income_tax",
            amount_cents=150_000_000_00,
            source_ref="fiscal_monitor_2026_q1",
        )

        record_program_allocation(
            conn,
            allocation_id="ALLOC-2026-INFRA-01",
            fiscal_year="2026-2027",
            department_code="INFC",
            program_code="PUBLIC_TRANSIT_CAPITAL",
            authority_type="voted",
            allocated_cents=25_000_000_00,
            source_ref="main_estimates_2026_2027",
        )

        record_disbursement(
            conn,
            disbursement_id="DISB-2026-0001",
            allocation_id="ALLOC-2026-INFRA-01",
            tx_date="2026-06-15",
            outflow_type="transfer_payment",
            recipient_ref="recip_hash_9f84a1c2",
            amount_cents=5_000_000_00,
            clearing_ref="LYNX-20260615-00491",
            status="settled",
        )

        sample_doc_hash = hashlib.sha256(
            b"public_accounts_vol3_transfer_schedule_2026"
        ).hexdigest()
        attach_audit_evidence(
            conn,
            evidence_id="EVID-2026-0001",
            target_record_type="disbursements",
            target_record_id="DISB-2026-0001",
            evidence_kind="public_accounts_schedule",
            source_locator="https://example.gc.ca/public-accounts/2026/vol3/schedule-a",
            artifact_sha256=sample_doc_hash,
        )

        record_disbursement(
            conn,
            disbursement_id="DISB-2026-0002",
            allocation_id="ALLOC-2026-INFRA-01",
            tx_date="2026-07-01",
            outflow_type="contract",
            recipient_ref="recip_hash_3b12d9e0",
            amount_cents=22_000_000_00,
            clearing_ref="LYNX-20260701-00812",
            status="settled",
        )

        chain_ok, chain_errs = verify_hash_chain(conn)
        tables_ok, table_errs = cross_verify_tables_against_ledger(conn)
        print("Chain valid:", chain_ok)
        for err in chain_errs:
            print("  CHAIN ERROR:", err)
        print("Tables match ledger:", tables_ok)
        for err in table_errs:
            print("  TABLE MISMATCH:", err)

        recon = run_reconciliation_checks(conn)
        print("Reconciliation passed:", recon["passed"])
        print("Receiver General summary:", recon["receiver_general"])
        for item in recon["over_allocations"]:
            print("  OVER ALLOCATION:", item)
        for item in recon["missing_evidence"]:
            print("  MISSING EVIDENCE:", item)
    finally:
        conn.close()


if __name__ == "__main__":
    run_demo()
