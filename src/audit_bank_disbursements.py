from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any


CORP_SUFFIX_RE = re.compile(
    r"\b(INC|INCORPORATED|LTD|LIMITED|CORP|CORPORATION|LLC|LP|LLP|ULC|SCC|S\.C\.C\.|LES|THE|GROUP|GROUPE|SERVICES|SERVICE|CONSULTING|CANADA)\b",
    re.IGNORECASE,
)
NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")

BANK_PROCESSOR_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("SCOTIABANK", re.compile(r"\b(SCOTIABANK|BANK OF NOVA SCOTIA)\b")),
    ("BMO", re.compile(r"\b(BMO|BANK OF MONTREAL)\b")),
    ("ATB", re.compile(r"\b(ATB|ALBERTA TREASURY BRANCHES)\b")),
    ("TD", re.compile(r"\b(TD|TD BANK|TORONTO DOMINION|TORONTO-DOMINION)\b")),
    ("CIBC", re.compile(r"\b(CIBC|CANADIAN IMPERIAL BANK|CANADIAN IMPERIAL BANK OF COMMERCE)\b")),
    ("RBC", re.compile(r"\b(RBC|ROYAL BANK|ROYAL BANK OF CANADA)\b")),
    ("MONERIS", re.compile(r"\b(MONERIS|MONERIS SOLUTIONS)\b")),
]


def to_dec(val: str | None) -> Decimal:
    if val is None:
        return Decimal("0")
    s = str(val).strip().replace(",", "").replace("$", "").replace(" ", "")
    if not s:
        return Decimal("0")
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal("0")


def fmt(val: Decimal) -> str:
    return f"{val:,.2f}"


def normalize_vendor_name(name: str | None) -> str:
    raw = (name or "").strip().upper()
    if not raw:
        return ""
    cleaned = CORP_SUFFIX_RE.sub(" ", raw)
    cleaned = NON_ALNUM_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def classify_vendor(vendor_name: str | None) -> str:
    upper_raw = " ".join((vendor_name or "").strip().upper().split())
    norm_upper = normalize_vendor_name(vendor_name)
    for label, pattern in BANK_PROCESSOR_PATTERNS:
        if pattern.search(upper_raw) or (norm_upper and pattern.search(norm_upper)):
            return f"BANK_OR_PROCESSOR:{label}"
    return "STANDARD_VENDOR"


def normalize_postal(postal: str | None) -> str:
    return re.sub(r"\s+", "", (postal or "").strip().upper())


def score_delta(delta: Decimal, expected: Decimal) -> tuple[str, int, str, str]:
    abs_d = abs(delta)
    denom = abs(expected) if expected != Decimal("0") else abs_d
    rel_ratio = (abs_d / denom) if denom > Decimal("0") else Decimal("1")

    if delta < Decimal("0"):
        direction = "DOWNWARD_VARIANCE"
        base_score = 65
        if abs_d >= Decimal("5000000"):
            magnitude_pts = 30
        elif abs_d >= Decimal("500000"):
            magnitude_pts = 20
        elif abs_d >= Decimal("50000"):
            magnitude_pts = 10
        else:
            magnitude_pts = 5
        ratio_pts = 5 if rel_ratio >= Decimal("0.25") else 0
        risk_score = min(100, base_score + magnitude_pts + ratio_pts)
        gate_action = "HOLD_DOWNWARD_ANOMALY" if risk_score >= 80 else "REVIEW_DEOBLIGATION"
        reason = "Contract value lower than original + amendment without matching reduction"
        return direction, risk_score, gate_action, reason

    direction = "UPWARD_VARIANCE"
    base_score = 45
    if abs_d >= Decimal("10000000"):
        magnitude_pts = 30
    elif abs_d >= Decimal("1000000"):
        magnitude_pts = 20
    elif abs_d >= Decimal("100000"):
        magnitude_pts = 10
    else:
        magnitude_pts = 5
    ratio_pts = 10 if rel_ratio >= Decimal("0.50") else (5 if rel_ratio >= Decimal("0.20") else 0)
    risk_score = min(100, base_score + magnitude_pts + ratio_pts)
    gate_action = "HOLD_UPWARD_ANOMALY" if risk_score >= 75 else "REVIEW_UNEXPLAINED_INCREASE"
    reason = "Contract value exceeds original + amendment (unlogged task auth or amendment)"
    return direction, risk_score, gate_action, reason


def row_digest(item: dict[str, Any]) -> str:
    canonical = json.dumps(
        {k: (str(v) if isinstance(v, Decimal) else v) for k, v in sorted(item.items())},
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_contracts(csv_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not csv_path.exists():
        raise FileNotFoundError(f"Contracts CSV not found: {csv_path}")
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = list(reader.fieldnames or [])
        rows = list(reader)
    return headers, rows


def run_arithmetic_mismatch_check(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    for row_num, row in enumerate(rows, start=2):
        c_val = to_dec(row.get("contract_value"))
        o_val = to_dec(row.get("original_value"))
        a_val = to_dec(row.get("amendment_value"))
        expected = o_val + a_val
        delta = c_val - expected
        if delta != Decimal("0"):
            vendor_raw = (row.get("vendor_name") or "").strip() or "(BLANK)"
            vendor_category = classify_vendor(vendor_raw)
            direction, risk_score, gate_action, reason = score_delta(delta, expected)
            record: dict[str, Any] = {
                "flag_type": "ARITHMETIC_MISMATCH",
                "delta_direction": direction,
                "risk_score": risk_score,
                "gate_action": gate_action,
                "score_reason": reason,
                "row_num": row_num,
                "reference_number": (row.get("reference_number") or "").strip(),
                "procurement_id": (row.get("procurement_id") or "").strip(),
                "vendor_name": vendor_raw,
                "vendor_category": vendor_category,
                "owner_org": (row.get("owner_org") or "").strip() or "(BLANK)",
                "contract_date": (row.get("contract_date") or "").strip(),
                "commodity_code": (row.get("commodity_code") or "").strip(),
                "contract_value": c_val,
                "original_value": o_val,
                "amendment_value": a_val,
                "expected_value": expected,
                "delta": delta,
                "abs_delta": abs(delta),
            }
            record["record_sha256"] = row_digest(record)
            flags.append(record)
    flags.sort(key=lambda item: (item["risk_score"], item["abs_delta"]), reverse=True)
    return flags


def run_beneficiary_cross_reference(rows: list[dict[str, str]]) -> dict[str, list[dict[str, Any]]]:
    vendor_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "rows": 0,
        "contract_value": Decimal("0"),
        "original_value": Decimal("0"),
        "amendment_value": Decimal("0"),
        "postals": set(),
        "commodities": set(),
        "orgs": set(),
        "category": "STANDARD_VENDOR",
    })
    by_norm_name: dict[str, set[str]] = defaultdict(set)
    by_postal: dict[str, set[str]] = defaultdict(set)
    by_sig: dict[tuple[str, str, str], set[str]] = defaultdict(set)

    for row in rows:
        raw_vendor = (row.get("vendor_name") or "").strip() or "(BLANK)"
        c_val = to_dec(row.get("contract_value"))
        o_val = to_dec(row.get("original_value"))
        a_val = to_dec(row.get("amendment_value"))
        postal = normalize_postal(row.get("vendor_postal_code"))
        cmd = (row.get("commodity_code") or "").strip()
        org = (row.get("owner_org") or "").strip()
        dt = (row.get("contract_date") or "").strip()

        st = vendor_stats[raw_vendor]
        st["rows"] += 1
        st["contract_value"] += c_val
        st["original_value"] += o_val
        st["amendment_value"] += a_val
        st["category"] = classify_vendor(raw_vendor)
        if postal:
            st["postals"].add(postal)
            by_postal[postal].add(raw_vendor)
        if cmd:
            st["commodities"].add(cmd)
        if org:
            st["orgs"].add(org)

        norm_key = normalize_vendor_name(raw_vendor)
        if norm_key and raw_vendor != "(BLANK)":
            by_norm_name[norm_key].add(raw_vendor)

        formatted_val = fmt(c_val)
        if raw_vendor != "(BLANK)" and c_val != Decimal("0"):
            by_sig[(dt, formatted_val, cmd)].add(raw_vendor)

    name_clusters: list[dict[str, Any]] = []
    for norm_key, names in by_norm_name.items():
        if len(names) > 1:
            sorted_names = sorted(names)
            total_val = sum((vendor_stats[n]["contract_value"] for n in sorted_names), Decimal("0"))
            total_amend = sum((vendor_stats[n]["amendment_value"] for n in sorted_names), Decimal("0"))
            categories = sorted({vendor_stats[n]["category"] for n in sorted_names})
            name_clusters.append({
                "flag_type": "SAME_NORMALIZED_VENDOR",
                "cluster_key": norm_key,
                "vendor_categories": categories,
                "vendors": sorted_names,
                "combined_contract_value": total_val,
                "combined_amendment_value": total_amend,
            })
    name_clusters.sort(key=lambda item: item["combined_contract_value"], reverse=True)

    postal_clusters: list[dict[str, Any]] = []
    for postal, names in by_postal.items():
        if len(names) > 1:
            sorted_names = sorted(names)
            total_val = sum((vendor_stats[n]["contract_value"] for n in sorted_names), Decimal("0"))
            categories = sorted({vendor_stats[n]["category"] for n in sorted_names})
            postal_clusters.append({
                "flag_type": "SHARED_POSTAL_CODE",
                "cluster_key": postal,
                "vendor_categories": categories,
                "vendors": sorted_names,
                "combined_contract_value": total_val,
            })
    postal_clusters.sort(key=lambda item: item["combined_contract_value"], reverse=True)

    sig_clusters: list[dict[str, Any]] = []
    for (dt, val_str, cmd), names in by_sig.items():
        if len(names) > 1:
            sorted_names = sorted(names)
            categories = sorted({vendor_stats[n]["category"] for n in sorted_names})
            sig_clusters.append({
                "flag_type": "SAME_SIG_MULTI_VENDOR",
                "contract_date": dt,
                "contract_value": to_dec(val_str),
                "commodity_code": cmd or "(BLANK)",
                "vendor_categories": categories,
                "vendors": sorted_names,
            })
    sig_clusters.sort(key=lambda item: item["contract_value"], reverse=True)

    return {
        "same_normalized_vendor": name_clusters,
        "shared_postal_code": postal_clusters,
        "same_sig_multi_vendor": sig_clusters,
    }


def _ensure_vendor_category_column(conn: sqlite3.Connection) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(contract_audit_flags)").fetchall()}
    if "vendor_category" not in cols:
        conn.execute("ALTER TABLE contract_audit_flags ADD COLUMN vendor_category TEXT NOT NULL DEFAULT 'STANDARD_VENDOR'")


def write_sqlite_gate(db_path: Path, source_file: str, mismatches: list[dict[str, Any]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS contract_audit_flags (
                record_sha256 TEXT PRIMARY KEY,
                source_file TEXT NOT NULL,
                row_num INTEGER NOT NULL,
                reference_number TEXT,
                procurement_id TEXT,
                vendor_name TEXT,
                vendor_category TEXT NOT NULL DEFAULT 'STANDARD_VENDOR',
                owner_org TEXT,
                contract_date TEXT,
                commodity_code TEXT,
                contract_value TEXT NOT NULL,
                original_value TEXT NOT NULL,
                amendment_value TEXT NOT NULL,
                expected_value TEXT NOT NULL,
                delta TEXT NOT NULL,
                delta_direction TEXT NOT NULL,
                risk_score INTEGER NOT NULL,
                gate_action TEXT NOT NULL,
                score_reason TEXT NOT NULL
            )
            """
        )
        _ensure_vendor_category_column(conn)
        conn.execute("DELETE FROM contract_audit_flags WHERE source_file = ?", (source_file,))
        conn.executemany(
            """
            INSERT OR REPLACE INTO contract_audit_flags (
                record_sha256, source_file, row_num, reference_number, procurement_id,
                vendor_name, vendor_category, owner_org, contract_date, commodity_code,
                contract_value, original_value, amendment_value, expected_value,
                delta, delta_direction, risk_score, gate_action, score_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    m["record_sha256"],
                    source_file,
                    m["row_num"],
                    m["reference_number"],
                    m["procurement_id"],
                    m["vendor_name"],
                    m["vendor_category"],
                    m["owner_org"],
                    m["contract_date"],
                    m["commodity_code"],
                    str(m["contract_value"]),
                    str(m["original_value"]),
                    str(m["amendment_value"]),
                    str(m["expected_value"]),
                    str(m["delta"]),
                    m["delta_direction"],
                    m["risk_score"],
                    m["gate_action"],
                    m["score_reason"],
                )
                for m in mismatches
            ],
        )
        conn.commit()


def serialize_report(
    csv_path: Path,
    total_rows: int,
    mismatches: list[dict[str, Any]],
    xref: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    upward = [m for m in mismatches if m["delta"] > Decimal("0")]
    downward = [m for m in mismatches if m["delta"] < Decimal("0")]
    return {
        "source_file": str(csv_path),
        "total_rows": total_rows,
        "mismatch_count": len(mismatches),
        "upward_mismatch_count": len(upward),
        "downward_mismatch_count": len(downward),
        "upward_delta_sum": str(sum((m["delta"] for m in upward), Decimal("0"))),
        "downward_delta_sum": str(sum((m["delta"] for m in downward), Decimal("0"))),
        "net_mismatch_delta": str(sum((m["delta"] for m in mismatches), Decimal("0"))),
        "total_abs_mismatch_delta": str(sum((m["abs_delta"] for m in mismatches), Decimal("0"))),
        "mismatches": [
            {
                **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in item.items()},
            }
            for item in mismatches
        ],
        "cross_reference": {
            "same_normalized_vendor": [
                {
                    **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in item.items()},
                }
                for item in xref["same_normalized_vendor"]
            ],
            "shared_postal_code": [
                {
                    **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in item.items()},
                }
                for item in xref["shared_postal_code"]
            ],
            "same_sig_multi_vendor": [
                {
                    **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in item.items()},
                }
                for item in xref["same_sig_multi_vendor"]
            ],
        },
    }


def print_audit_summary(
    csv_path: Path,
    total_rows: int,
    mismatches: list[dict[str, Any]],
    xref: dict[str, list[dict[str, Any]]],
    top_n: int = 15,
) -> None:
    upward = [m for m in mismatches if m["delta"] > Decimal("0")]
    downward = [m for m in mismatches if m["delta"] < Decimal("0")]
    up_sum = sum((m["delta"] for m in upward), Decimal("0"))
    down_sum = sum((m["delta"] for m in downward), Decimal("0"))
    bank_flags = [m for m in mismatches if m["vendor_category"].startswith("BANK_OR_PROCESSOR:")]

    print(f"Audit Source       : {csv_path} ({total_rows} rows)")
    print(f"Arithmetic Flags   : {len(mismatches)} total (upward={len(upward)} [{fmt(up_sum)}], downward={len(downward)} [{fmt(down_sum)}])")
    print(f"Bank/Proc Flags    : {len(bank_flags)}")
    print(
        "Cross-Ref Clusters : "
        f"norm_names={len(xref['same_normalized_vendor'])}, "
        f"shared_postals={len(xref['shared_postal_code'])}, "
        f"same_sig_vendors={len(xref['same_sig_multi_vendor'])}\n"
    )

    print(f"=== TOP {top_n} SCORED ARITHMETIC FLAGS ===")
    for item in mismatches[:top_n]:
        print(
            f"  [{item['risk_score']:3d}] {item['gate_action']:<28} | Row {item['row_num']:4d} "
            f"| delta={fmt(item['delta']):>13} | {item['vendor_category']:<24} | {item['vendor_name']}"
        )

    print(f"\n=== TOP {top_n} SAME NORMALIZED VENDOR CLUSTERS ===")
    for item in xref["same_normalized_vendor"][:top_n]:
        print(
            f"  [{item['cluster_key']}] combined_val={fmt(item['combined_contract_value']):>13} "
            f"| amend={fmt(item['combined_amendment_value']):>12} -> {item['vendors']}"
        )

    print(f"\n=== TOP {top_n} SAME DATE + VALUE + COMMODITY ACROSS VENDORS ===")
    for item in xref["same_sig_multi_vendor"][:top_n]:
        print(
            f"  {item['contract_date']} | val={fmt(item['contract_value']):>13} "
            f"| cmd={item['commodity_code']} -> {item['vendors']}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit contract disbursements with vendor category tags, directional delta scoring, and SQLite gate.")
    parser.add_argument("csv_path", nargs="?", default="data/contracts.csv", help="Path to contracts CSV file")
    parser.add_argument("--top", type=int, default=15, help="Number of top findings to display per section")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional output path for JSON audit report")
    parser.add_argument("--sqlite-out", type=Path, default=None, help="Optional SQLite database path for ledger gate flags")
    parser.add_argument("--min-hold-score", type=int, default=80, help="Fail --strict when any flag meets or exceeds this score")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any flag reaches --min-hold-score")
    args = parser.parse_args()

    csv_path = Path(args.csv_path)
    _, rows = load_contracts(csv_path)
    mismatches = run_arithmetic_mismatch_check(rows)
    xref = run_beneficiary_cross_reference(rows)

    print_audit_summary(csv_path, len(rows), mismatches, xref, top_n=args.top)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = serialize_report(csv_path, len(rows), mismatches, xref)
        args.json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"\nSaved JSON audit report to {args.json_out}")

    if args.sqlite_out:
        write_sqlite_gate(args.sqlite_out, str(csv_path), mismatches)
        print(f"Wrote {len(mismatches)} scored flags to SQLite gate: {args.sqlite_out}")

    if args.strict and any(m["risk_score"] >= args.min_hold_score for m in mismatches):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
