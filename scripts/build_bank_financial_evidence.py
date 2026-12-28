
#!/usr/bin/env python3
"""Persist compact SEC evidence used by shared bank normalization."""

import json
import re
import sys
import zipfile
from pathlib import Path
from datetime import date

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "src")
)

from axiom_engine.full_market_coverage import (
    bank_normalization as norm,
)

CARDS = Path(
    "data/generated/full_market_coverage/per-company"
)

TAGS = set(norm.PROVISION_TAGS) | set(norm.BORROWING_TAGS) | {
    "NetCashProvidedByUsedInOperatingActivities",
    "Borrowings",
    "TotalBorrowings",
    "DebtCurrentAndNoncurrent",
}

def main():
    ciks = set()

    for path in CARDS.glob("*.json"):
        card = json.loads(path.read_text())
        company = card.get("company") or {}
        cid = str(company.get("company_id") or "")

        match = re.search(r"CIK([0-9]+)", cid, re.I)
        if match:
            ciks.add(match.group(1).zfill(10))

    # Preserve existing evidence when a refresh lacks a source.
    companies = dict(norm._persisted_companyfacts())

    archive = (
        zipfile.ZipFile(norm.BULK_ZIP)
        if norm.BULK_ZIP.is_file()
        else None
    )
    members = {}

    if archive:
        members = {
            Path(name).name: name
            for name in archive.namelist()
            if name.endswith(".json")
        }

    updated = 0
    skipped = 0
    cutoff = date.today().isoformat()

    try:
        for cik in sorted(ciks):
            filename = f"CIK{cik}.json"
            local = norm.CACHE / filename

            raw = None

            if archive and filename in members:
                try:
                    raw = json.loads(
                        archive.read(members[filename])
                    )
                except (KeyError, ValueError, UnicodeError):
                    raw = None

            if not norm.valid_companyfacts(raw, cik):
                if local.is_file():
                    try:
                        raw = json.loads(local.read_text())
                    except (OSError, ValueError, UnicodeError):
                        raw = None

            if not norm.valid_companyfacts(raw, cik):
                skipped += 1
                continue

            gaap = raw.get("facts", {}).get("us-gaap", {})

            # Only retain companies with relevant provision evidence.
            if not any(
                tag in gaap for tag in norm.PROVISION_TAGS
            ):
                continue

            selected = {}

            for tag in sorted(TAGS):
                concept = gaap.get(tag) or {}
                rows = concept.get("units", {}).get("USD", [])

                rows = [
                    row for row in rows
                    if row.get("form") in norm.ANNUAL_FORMS
                    and row.get("filed")
                    and row["filed"] <= cutoff
                    and row.get("accn")
                    and row.get("end")
                ]

                if rows:
                    selected[tag] = {
                        "units": {"USD": rows}
                    }

            if selected:
                companies[cik] = {
                    "cik": int(cik),
                    "facts": {"us-gaap": selected},
                }
                updated += 1

    finally:
        if archive:
            archive.close()

    output = norm.PERSISTED_EVIDENCE
    output.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "version": "bank-financial-evidence.v1",
        "companies": companies,
    }

    temp = output.with_suffix(".tmp")
    temp.write_text(
        json.dumps(
            payload,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        ) + "\n"
    )
    temp.replace(output)

    print("SEC evidence companies:", len(companies))
    print("SEC evidence updated:", updated)
    print("SEC evidence unavailable or invalid:", skipped)
    print("SEC evidence size MiB:",
          round(output.stat().st_size / 1024**2, 2))

if __name__ == "__main__":
    main()
