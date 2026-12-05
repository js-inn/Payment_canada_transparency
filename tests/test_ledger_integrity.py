import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from allocation_receipt_tracker import render_itemized_receipt, trace_allocation_receipts
from open_gov_audit_queries import (
    audit_receipt_completeness,
    ingest_open_gov_disclosure_csv,
    query_itemized_receipts,
)
from realtime_receipt_gate import (
    init_gate_schema,
    realtime_allocate_with_gate,
    realtime_disburse_with_receipt_check,
    submit_missing_receipt_and_clear_hold,
)
from treasury_audit_ledger import (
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


class TestTreasuryAuditLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_ledger.db"
        self.conn = init_db(self.db_path)
        init_gate_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp_dir.cleanup()

    def test_valid_chain_receiver_general_and_reconciliation_flags(self) -> None:
        record_tax_inflow(
            self.conn,
            inflow_id="INF-2026-09",
            fiscal_year="2026-2027",
            reporting_period="2026-09",
            revenue_stream="federal_revenues",
            amount_cents=10_000_000_00,
            source_ref="fiscal_monitor_2026_09",
        )
        record_program_allocation(
            self.conn,
            allocation_id="ALLOC-INFRA",
            fiscal_year="2026-2027",
            department_code="INFC",
            program_code="TRANSIT",
            authority_type="voted",
            allocated_cents=5_000_000_00,
            source_ref="estimates_2026",
        )
        record_disbursement(
            self.conn,
            disbursement_id="DISB-01",
            allocation_id="ALLOC-INFRA",
            tx_date="2026-09-10",
            outflow_type="contract",
            recipient_ref="VENDOR_A",
            amount_cents=3_000_000_00,
            clearing_ref="LYNX-01",
            status="settled",
        )
        attach_audit_evidence(
            self.conn,
            evidence_id="EVID-01",
            target_record_type="disbursements",
            target_record_id="DISB-01",
            evidence_kind="contract_receipt",
            source_locator="https://example.gc.ca/evid-01",
            artifact_sha256=hashlib.sha256(b"receipt-01").hexdigest(),
        )
        # Second disbursement exceeds $5M allocation cap and lacks evidence
        record_disbursement(
            self.conn,
            disbursement_id="DISB-02",
            allocation_id="ALLOC-INFRA",
            tx_date="2026-09-15",
            outflow_type="contract",
            recipient_ref="VENDOR_B",
            amount_cents=3_500_000_00,
            clearing_ref="LYNX-02",
            status="settled",
        )

        chain_ok, chain_errs = verify_hash_chain(self.conn)
        self.assertTrue(chain_ok, msg=str(chain_errs))

        tables_ok, table_errs = cross_verify_tables_against_ledger(self.conn)
        self.assertTrue(tables_ok, msg=str(table_errs))

        rg = get_receiver_general_summary(self.conn)
        self.assertEqual(rg["total_in_to_rg_cents"], 10_000_000_00)
        self.assertEqual(rg["total_out_from_rg_cents"], 6_500_000_00)
        self.assertEqual(rg["total_net_rg_position_cents"], 3_500_000_00)

        recon = run_reconciliation_checks(self.conn)
        self.assertFalse(recon["passed"])
        self.assertEqual(len(recon["over_allocations"]), 1)
        self.assertEqual(recon["over_allocations"][0]["overage_cents"], 1_500_000_00)
        self.assertEqual(len(recon["missing_evidence"]), 1)
        self.assertEqual(recon["missing_evidence"][0]["disbursement_id"], "DISB-02")

    def test_detects_hash_chain_tamper_and_direct_table_edit(self) -> None:
        record_tax_inflow(
            self.conn,
            inflow_id="INF-TAMPER",
            fiscal_year="2026-2027",
            reporting_period="2026-09",
            revenue_stream="tax",
            amount_cents=1_000_000_00,
            source_ref="ref",
        )

        # Direct table edit without updating ledger_events
        self.conn.execute(
            "UPDATE tax_inflows SET amount_cents = 9_999_999_00 WHERE inflow_id = 'INF-TAMPER'"
        )
        self.conn.commit()
        tables_ok, mismatches = cross_verify_tables_against_ledger(self.conn)
        self.assertFalse(tables_ok)
        self.assertTrue(any("INF-TAMPER" in m for m in mismatches))

        # Tamper with ledger_events payload directly
        self.conn.execute(
            "UPDATE ledger_events SET canonical_payload = '{\"tampered\":true}' WHERE seq = 1"
        )
        self.conn.commit()
        chain_ok, errs = verify_hash_chain(self.conn)
        self.assertFalse(chain_ok)
        self.assertTrue(len(errs) >= 1)


    def test_realtime_gate_flags_blocks_and_clears_ised(self) -> None:
        realtime_allocate_with_gate(
            self.conn,
            allocation_id="ALLOC-ISED-1",
            fiscal_year="2026-2027",
            department_code="ISED",
            program_code="INNOVATION",
            authority_type="voted",
            allocated_cents=5_000_000_00,
            source_ref="estimates",
        )
        out = realtime_disburse_with_receipt_check(
            self.conn,
            disbursement_id="DISB-ISED-1",
            allocation_id="ALLOC-ISED-1",
            department_code="ISED",
            minister_or_head_ref="MINISTER_OF_ISED",
            tx_date="2026-12-04",
            outflow_type="grant",
            recipient_ref="LAB_1",
            amount_cents=1_000_000_00,
            clearing_ref="LYNX-ISED-1",
            itemized_lines=None,
        )
        self.assertEqual(out["agency_status"], "FLAGGED_AND_HELD")

        with self.assertRaises(PermissionError):
            realtime_allocate_with_gate(
                self.conn,
                allocation_id="ALLOC-ISED-2",
                fiscal_year="2026-2027",
                department_code="ISED",
                program_code="COMPUTE",
                authority_type="voted",
                allocated_cents=2_000_000_00,
                source_ref="estimates_2",
            )

        res_clear = submit_missing_receipt_and_clear_hold(
            self.conn,
            disbursement_id="DISB-ISED-1",
            itemized_lines=[
                {
                    "item_description": "Research equipment milestone",
                    "quantity": 1.0,
                    "unit_price_cents": 1_000_000_00,
                    "line_total_cents": 1_000_000_00,
                }
            ],
            evidence_locator="https://example.gc.ca/ised/disb-ised-1",
            artifact_sha256=hashlib.sha256(b"ised-receipt").hexdigest(),
        )
        self.assertTrue(res_clear["hold_cleared"])

        realtime_allocate_with_gate(
            self.conn,
            allocation_id="ALLOC-ISED-2",
            fiscal_year="2026-2027",
            department_code="ISED",
            program_code="COMPUTE",
            authority_type="voted",
            allocated_cents=2_000_000_00,
            source_ref="estimates_2",
        )
        traces = trace_allocation_receipts(self.conn, allocation_id="ALLOC-ISED-1")
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["verified_receipt_cents"], 1_000_000_00)
        stmt = render_itemized_receipt(self.conn, allocation_id="ALLOC-ISED-1")
        self.assertIn("[RECEIPT VERIFIED]", stmt)

    def test_open_gov_csv_ingestion_and_itemized_queries(self) -> None:
        csv_file = Path(self.tmp_dir.name) / "contracts.csv"
        csv_file.write_text(
            "reference_number,owner_org,vendor_name,contract_date,contract_value,description_en\n"
            "REF-100,ISED,ACME CANADA INC.,2026-09-05,$250000.00,Cloud audit module\n"
            "REF-101,PSPC,BLANK VENDOR,2026-09-06,$100000.00,\n",
            encoding="utf-8",
        )
        meta = ingest_open_gov_disclosure_csv(self.conn, csv_file, dataset_kind="contracts")
        self.assertEqual(meta["rows_imported"], 2)

        ised_lines = query_itemized_receipts(self.conn, department_code="ISED")
        self.assertEqual(len(ised_lines), 1)
        self.assertEqual(ised_lines[0]["line_total_cents"], 25000000)

        completeness = audit_receipt_completeness(self.conn)
        self.assertEqual(len(completeness["unitemized_disbursements"]), 1)
        self.assertEqual(len(completeness["line_sum_mismatches"]), 0)


if __name__ == "__main__":
    unittest.main()
