# Extension Guide: Forensic Contract Audit & SQLite Ledger Gate

## Usage in Termux
```bash
# 4. Verify all manifest entries with strict exit code (1 on failure)
python3 - << 'VERIFY_EOF'
import hashlib
import json
from pathlib import Path

MANIFEST_PATH = Path("reports/export_manifest.jsonl")

if not MANIFEST_PATH.exists():
    raise FileNotFoundError(f"Manifest not found: {MANIFEST_PATH}")


def file_sha256_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest(), path.stat().st_size


checked = 0
ok_count = 0
failed_count = 0

with MANIFEST_PATH.open("r", encoding="utf-8") as handle:
    for line_no, raw_line in enumerate(handle, start=1):
        line = raw_line.strip()
        if not line:
            continue
        checked += 1
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            failed_count += 1
            print(f"[INVALID_JSON] Line {line_no}: {exc}")
            continue

        rel_file = entry.get("filename", "")
        expected_sha = str(entry.get("sha256", "")).lower()
        expected_size = entry.get("size_bytes")

        target = Path(rel_file)
        if not rel_file or not target.exists() or not target.is_file():
            failed_count += 1
            print(f"[MISSING] Line {line_no} | {rel_file or '(BLANK)'}")
            continue

        actual_sha, actual_size = file_sha256_and_size(target)
        size_ok = expected_size is None or int(expected_size) == actual_size
        sha_ok = bool(expected_sha) and actual_sha == expected_sha

        if size_ok and sha_ok:
            ok_count += 1
            print(f"[OK] Line {line_no} | {rel_file} | size={actual_size} | sha256={actual_sha[:16]}...")
        else:
            failed_count += 1
            reasons = []
            if not size_ok:
                reasons.append(f"size expected={expected_size} actual={actual_size}")
            if not sha_ok:
                reasons.append(f"sha256 expected={expected_sha[:16]}... actual={actual_sha[:16]}...")
            print(f"[MISMATCH] Line {line_no} | {rel_file} -> {', '.join(reasons)}")

print(f"\nManifest check complete: {checked} checked | {ok_count} OK | {failed_count} FAILED")

if failed_count > 0 or checked == 0:
    raise SystemExit(1)
VERIFY_EOF
```
