import csv
import hashlib
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import List, Optional

from treasury_audit_ledger import (
    DEFAULT_RECEIVER_GENERAL,
    attach_audit_evidence,
    cross_verify_tables_against_ledger,
    get_receiver_general_summary,
    init_db,
    record_disbursement,
    record_program_allocation,
    record_tax_inflow,
    run_reconciliation_checks,
    verify_hash_chain,
)


def parse_cad_to_cents(raw_value: str) -> int:
    cleaned = raw_value.replace("$", "").replace(",", "").strip()
    if not cleaned:
        return 0
    try:
        dec = Decimal(cleaned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return int(dec * 100)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid CAD amount: {raw_value!r}") from exc


def format_cents_cad(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    abs_cents = abs(cents)
    dollars = abs_cents // 100
    rem = abs_cents % 100
    return f"{sign}${dollars:,}.{rem:02d} CAD"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def seed_fiscal_monitor_2026_09(conn) -> None:
    source_url = "https://www.canada.ca/en/department-finance/services/publications/fiscal-monitor/2026/09.html"
    source_digest = sha256_text(
        "Department of Finance Canada | The Fiscal Monitor | September 2026 | Total Revenues $39.1B"
    )

    record_tax_inflow(
        conn,
        inflow_id="FM-2026-09-TOTAL-REV",
        fiscal_year="2026-2027",
        reporting_period="2026-09",
        revenue_stream="federal_budgetary_revenues_sept_2026",
        amount_cents=39_100_000_000_00,
        source_ref=source_url,
        receiver_general_ref=DEFAULT_RECEIVER_GENERAL,
    )
    attach_audit_evidence(
        conn,
        evidence_id="EVID-FM-2026-09",
        target_record_type="tax_inflows",
        target_record_id="FM-2026-09-TOTAL-REV",
        evidence_kind="department_of_finance_fiscal_monitor",
        source_locator=source_url,
        artifact_sha256=source_digest,
    )


def ingest_open_gov_contracts_csv(
    conn,
    csv_path: Path,
    fiscal_year: str = "2026-2027",
    default_allocation_cents: int = 50_000_000_00,
) -> int:
    file_hash = sha256_file(csv_path)
    created_allocations = set()
    imported_count = 0

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=1):
            dept = (row.get("owner_org") or row.get("department") or "GC-DEPT").strip().upper()
            alloc_id = f"ALLOC-{fiscal_year}-{dept}"

            if alloc_id not in created_allocations:
                record_program_allocation(
                    conn,
                    allocation_id=alloc_id,
                    fiscal_year=fiscal_year,
                    department_code=dept,
                    program_code="PROACTIVE_DISCLOSURE_CONTRACTS",
                    authority_type="voted_or_statutory",
                    allocated_cents=default_allocation_cents,
                    source_ref=f"open_canada_csv:{csv_path.name}",
                )
                created_allocations.add(alloc_id)

            ref_num = (
                row.get("reference_number")
                or row.get("procurement_id")
                or f"ROW-{idx:05d}"
            ).strip()
            disb_id = f"CONTRACT-{dept}-{ref_num}"
            vendor = (row.get("vendor_name") or "UNSPECIFIED_VENDOR").strip()
            tx_date = (row.get("contract_date") or row.get("award_date") or "2026-09-01").strip()
            raw_val = (
                row.get("contract_value")
                or row.get("original_value")
                or row.get("agreement_value")
                or "0"
            )
            amount_cents = parse_cad_to_cents(raw_val)

            record_disbursement(
                conn,
                disbursement_id=disb_id,
                allocation_id=alloc_id,
                tx_date=tx_date,
                outflow_type="proactive_disclosure_contract",
                recipient_ref=vendor,
                amount_cents=amount_cents,
                clearing_ref=f"OPEN-GOV-REF:{ref_num}",
                status="disclosed",
                receiver_general_ref=DEFAULT_RECEIVER_GENERAL,
            )

            row_hash = sha256_text(f"{file_hash}|{idx}|{json.dumps(row, sort_keys=True)}")
            attach_audit_evidence(
                conn,
                evidence_id=f"EVID-{disb_id}",
                target_record_type="disbursements",
                target_record_id=disb_id,
                evidence_kind="open_canada_proactive_disclosure_csv",
                source_locator=f"https://open.canada.ca/data/en/dataset/d8f85d91-7dec-4fd1-8055-483b77225d8b#{ref_num}",
                artifact_sha256=row_hash,
            )
            imported_count += 1

    return imported_count


def seed_sample_open_gov_disclosures(conn) -> None:
    record_program_allocation(
        conn,
        allocation_id="ALLOC-2026-TBS-PD",
        fiscal_year="2026-2027",
        department_code="TBS",
        program_code="PUBLIC_DIGITAL_INFRASTRUCTURE",
        authority_type="voted",
        allocated_cents=15_000_000_00,
        source_ref="https://open.canada.ca/en/proactive-disclosure",
    )

    record_disbursement(
        conn,
        disbursement_id="PD-CONTRACT-2026-104",
        allocation_id="ALLOC-2026-TBS-PD",
        tx_date="2026-09-14",
        outflow_type="contract_over_10k",
        recipient_ref="CANADIAN PAYMENTS MODERNIZATION VENDOR INC.",
        amount_cents=4_250_000_00,
        clearing_ref="LYNX-SETTLEMENT-20260914-8821",
        status="settled_and_disclosed",
        receiver_general_ref=DEFAULT_RECEIVER_GENERAL,
    )
    attach_audit_evidence(
        conn,
        evidence_id="EVID-PD-2026-104",
        target_record_type="disbursements",
        target_record_id="PD-CONTRACT-2026-104",
        evidence_kind="open_canada_contracts_over_10k",
        source_locator="https://open.canada.ca/data/en/dataset/d8f85d91-7dec-4fd1-8055-483b77225d8b",
        artifact_sha256=sha256_text("TBS|PD-CONTRACT-2026-104|4250000.00|2026-09-14"),
    )

    record_disbursement(
        conn,
        disbursement_id="PD-GRANT-2026-209",
        allocation_id="ALLOC-2026-TBS-PD",
        tx_date="2026-09-22",
        outflow_type="grant_and_contribution",
        recipient_ref="MUNICIPAL TRANSIT OPEN DATA CONSORTIUM",
        amount_cents=6_800_000_00,
        clearing_ref="ACSS-BATCH-20260922-4410",
        status="settled_and_disclosed",
        receiver_general_ref=DEFAULT_RECEIVER_GENERAL,
    )
    attach_audit_evidence(
        conn,
        evidence_id="EVID-PD-2026-209",
        target_record_type="disbursements",
        target_record_id="PD-GRANT-2026-209",
        evidence_kind="open_canada_grants_and_contributions",
        source_locator="https://open.canada.ca/data/en/dataset/432527ab-7aac-45b5-81d6-7597107a7013",
        artifact_sha256=sha256_text("TBS|PD-GRANT-2026-209|6800000.00|2026-09-22"),
    )

    record_disbursement(
        conn,
        disbursement_id="PD-UNVERIFIED-2026-305",
        allocation_id="ALLOC-2026-TBS-PD",
        tx_date="2026-09-29",
        outflow_type="sole_source_amendment",
        recipient_ref="UNDISCLOSED INTERMEDIARY #305",
        amount_cents=5_100_000_00,
        clearing_ref="LYNX-SETTLEMENT-20260929-9904",
        status="settled_unverified",
        receiver_general_ref=DEFAULT_RECEIVER_GENERAL,
    )


def render_citizen_in_out_statement(conn) -> str:
    lines: List[str] = []
    lines.append("=" * 72)
    lines.append("PAYMENT CANADA TRANSPARENCY — CITIZEN 'IN & OUT' PUBLIC LEDGER VIEW")
    lines.append("=" * 72)

    lines.append("\n[1] PUBLIC INFLOWS ('IN' — Collected Tax & Federal Revenues -> Receiver General)")
    inflows = conn.execute(
        """
        SELECT inflow_id, reporting_period, revenue_stream, amount_cents, receiver_general_ref, source_ref
        FROM tax_inflows ORDER BY reporting_period
        """
    ).fetchall()
    total_in_cents = 0
    for inflow_id, period, stream, amt, rg_ref, src in inflows:
        total_in_cents += int(amt)
        lines.append(f"  + {period} | {inflow_id} | {stream}")
        lines.append(f"    Amount : {format_cents_cad(int(amt))} -> RG Rail: {rg_ref}")
        lines.append(f"    Source : {src}")
    lines.append(f"  TOTAL RECORDED INFLOWS: {format_cents_cad(total_in_cents)}")

    rg = get_receiver_general_summary(conn)
    lines.append("\n[1B] RECEIVER GENERAL CONSOLIDATION FLOW")
    lines.append(f"  Inflows Routed to RG : {format_cents_cad(rg['total_in_to_rg_cents'])}")
    lines.append(f"  Outflows Drawn from RG : {format_cents_cad(rg['total_out_from_rg_cents'])}")
    lines.append(f"  Net RG Position      : {format_cents_cad(rg['total_net_rg_position_cents'])}")

    lines.append("\n[2] AUTHORIZED PROGRAMS & DISBURSEMENTS ('OUT' — Paid Out of Receiver General)")
    disbs = conn.execute(
        """
        SELECT
            d.disbursement_id,
            d.tx_date,
            pa.department_code,
            d.outflow_type,
            d.recipient_ref,
            d.amount_cents,
            d.receiver_general_ref,
            d.clearing_ref,
            (SELECT COUNT(*) FROM audit_evidence ae
             WHERE ae.target_record_type='disbursements' AND ae.target_record_id=d.disbursement_id) AS ev_count
        FROM disbursements d
        JOIN program_allocations pa ON pa.allocation_id = d.allocation_id
        ORDER BY d.tx_date ASC, d.disbursement_id ASC
        """
    ).fetchall()

    total_out_cents = 0
    for disb_id, tx_date, dept, otype, recip, amt, rg_ref, clearing, ev_count in disbs:
        total_out_cents += int(amt)
        badge = "VERIFIED PROOF" if ev_count > 0 else "RED FLAG: NO PROOF"
        lines.append(f"  - {tx_date} | [{dept}] {disb_id} ({otype}) -> [{badge}]")
        lines.append(f"    Recipient : {recip}")
        lines.append(f"    Amount    : {format_cents_cad(int(amt))} (via {rg_ref})")
        lines.append(f"    Rail Ref  : {clearing or 'MISSING_CLEARING_REF'}")
    lines.append(f"  TOTAL TRACKED OUTFLOWS: {format_cents_cad(total_out_cents)}")

    chain_ok, chain_errs = verify_hash_chain(conn)
    tables_ok, table_errs = cross_verify_tables_against_ledger(conn)
    recon = run_reconciliation_checks(conn)

    lines.append("\n[3] CRYPTOGRAPHIC INTEGRITY & CITIZEN AUDIT ALERTS")
    lines.append(f"  SHA-256 Ledger Chain Valid : {chain_ok}")
    for e in chain_errs:
        lines.append(f"    ! {e}")
    lines.append(f"  Tables Match Ledger Chain  : {tables_ok}")
    for m in table_errs:
        lines.append(f"    ! {m}")

    lines.append(f"  Reconciliation Clean       : {recon['passed']}")
    for over in recon["over_allocations"]:
        lines.append(
            f"    ! OVER-ALLOCATION: {over['allocation_id']} ({over['department_code']}) "
            f"exceeded cap by {format_cents_cad(over['overage_cents'])}"
        )
    for miss in recon["missing_evidence"]:
        lines.append(
            f"    ! MISSING EVIDENCE: {miss['disbursement_id']} paid "
            f"{format_cents_cad(miss['amount_cents'])} to '{miss['recipient_ref']}' without proof"
        )

    lines.append("=" * 72)
    return "\n".join(lines)


def main(custom_csv: Optional[str] = None) -> None:
    db_path = Path(__file__).resolve().parent / "public_records_demo.db"
    if db_path.exists():
        db_path.unlink()

    conn = init_db(db_path)
    try:
        seed_fiscal_monitor_2026_09(conn)
        if custom_csv:
            count = ingest_open_gov_contracts_csv(conn, Path(custom_csv))
            print(f"Imported {count} Open Government contract rows from {custom_csv}\n")
        else:
            seed_sample_open_gov_disclosures(conn)

        print(render_citizen_in_out_statement(conn))
    finally:
        conn.close()


if __name__ == "__main__":
    import sys

    csv_arg = sys.argv[1] if len(sys.argv) > 1 else None
    main(csv_arg)
