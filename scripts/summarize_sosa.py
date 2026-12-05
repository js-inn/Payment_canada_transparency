from collections import Counter, defaultdict
import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sys


def clean_num(val: str | None) -> Decimal | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("$", "").replace(" ", "")
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def find_col(headers: list[str], candidates: list[str]) -> str | None:
    lower_map = {h.lower().strip(): h for h in headers}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    for h in headers:
        lh = h.lower()
        if any(cand.lower() in lh for cand in candidates):
            return h
    return None


def fmt_dec(val: Decimal) -> str:
    return f"{val:,.2f}"


def main() -> None:
    csv_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/tpsgc_pwgsc_ocama_sosa.csv")
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = reader.fieldnames or []
        rows = list(reader)

    print(f"File: {csv_path} | Rows: {len(rows)}")
    print("Headers:", headers)

    supplier_col = find_col(headers, [
        "supplier", "supplier_name", "supplier-name", "vendor_name",
        "nom_du_fournisseur", "fournisseur", "company"
    ])
    commodity_col = find_col(headers, [
        "commodity", "commodity_code", "commodity_desc", "gsin",
        "sosa-desc", "sosa_desc", "category", "description_en"
    ])
    contract_val_col = find_col(headers, ["contract_value", "contract-value", "value", "amount"])
    amendment_val_col = find_col(headers, ["amendment_value", "amendment-value", "amendment"])

    numeric_cols: list[str] = []
    for h in headers:
        vals = [clean_num(r.get(h)) for r in rows[:200]]
        non_null = [v for v in vals if v is not None]
        if non_null and len(non_null) >= max(1, len(rows[:200]) // 5):
            numeric_cols.append(h)

    preferred_nums = ["contract_value", "original_value", "amendment_value"]
    primary_num = next((c for c in preferred_nums if c in numeric_cols), numeric_cols[0] if numeric_cols else None)

    print(f"Detected supplier col : {supplier_col}")
    print(f"Detected commodity col: {commodity_col}")
    print(f"Detected numeric cols : {numeric_cols}\n")

    supplier_counts: Counter[str] = Counter()
    supplier_sums: dict[str, defaultdict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

    for r in rows:
        sup = (r.get(supplier_col) or "").strip() if supplier_col else ""
        sup = sup or "(BLANK)"
        supplier_counts[sup] += 1
        for ncol in numeric_cols:
            num = clean_num(r.get(ncol))
            if num is not None:
                supplier_sums[sup][ncol] += num

    print("=== TOP 15 SUPPLIERS (BY ROW COUNT) ===")
    for sup, cnt in supplier_counts.most_common(15):
        extra = ""
        if primary_num:
            extra = f" | {primary_num}: {fmt_dec(supplier_sums[sup][primary_num])}"
        print(f"  {cnt:4d} | {sup}{extra}")

    if contract_val_col:
        print(f"\n=== TOP 15 SUPPLIERS (BY {contract_val_col.upper()}) ===")
        ranked_contract = sorted(
            supplier_counts.keys(),
            key=lambda s: supplier_sums[s][contract_val_col],
            reverse=True,
        )
        for sup in ranked_contract[:15]:
            c_total = supplier_sums[sup][contract_val_col]
            a_part = ""
            if amendment_val_col:
                a_part = f" | {amendment_val_col}: {fmt_dec(supplier_sums[sup][amendment_val_col])}"
            print(f"  {fmt_dec(c_total):>18} | {sup} (rows: {supplier_counts[sup]}){a_part}")
    else:
        print("\n=== TOP 15 SUPPLIERS (BY CONTRACT_VALUE) ===")
        print("  No contract_value column found in dataset.")

    if amendment_val_col:
        print(f"\n=== TOP 15 SUPPLIERS (BY LARGEST {amendment_val_col.upper()}) ===")
        ranked_amend = sorted(
            supplier_counts.keys(),
            key=lambda s: supplier_sums[s][amendment_val_col],
            reverse=True,
        )
        for sup in ranked_amend[:15]:
            a_total = supplier_sums[sup][amendment_val_col]
            c_part = ""
            if contract_val_col:
                c_part = f" | {contract_val_col}: {fmt_dec(supplier_sums[sup][contract_val_col])}"
            print(f"  {fmt_dec(a_total):>18} | {sup} (rows: {supplier_counts[sup]}){c_part}")
    else:
        print("\n=== TOP 15 SUPPLIERS (BY LARGEST AMENDMENT_VALUE) ===")
        print("  No amendment_value column found in dataset.")

    commodity_counts: Counter[str] = Counter()
    commodity_sums: dict[str, defaultdict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

    for r in rows:
        cmd = (r.get(commodity_col) or "").strip() if commodity_col else ""
        cmd = cmd or "(BLANK)"
        commodity_counts[cmd] += 1
        for ncol in numeric_cols:
            num = clean_num(r.get(ncol))
            if num is not None:
                commodity_sums[cmd][ncol] += num

    print("\n=== TOP 15 COMMODITIES / CODES (BY ROW COUNT) ===")
    for cmd, cnt in commodity_counts.most_common(15):
        extra = ""
        if primary_num:
            extra = f" | {primary_num}: {fmt_dec(commodity_sums[cmd][primary_num])}"
        print(f"  {cnt:4d} | {cmd[:70]}{extra}")

    print("\n=== NUMERIC COLUMN SUMMARIES ===")
    for ncol in numeric_cols:
        nums = [clean_num(r.get(ncol)) for r in rows]
        valid = [n for n in nums if n is not None]
        if not valid:
            continue
        total = sum(valid, Decimal("0"))
        avg = total / Decimal(len(valid))
        print(f"  Column: {ncol}")
        print(f"    Count : {len(valid)} / {len(rows)}")
        print(f"    Total : {fmt_dec(total)}")
        print(f"    Min   : {fmt_dec(min(valid))}")
        print(f"    Max   : {fmt_dec(max(valid))}")
        print(f"    Mean  : {fmt_dec(avg)}")


if __name__ == "__main__":
    main()
