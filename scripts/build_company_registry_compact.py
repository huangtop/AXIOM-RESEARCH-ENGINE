#!/usr/bin/env python3
"""Publish the compact company registry consumed by the V34 WordPress shell."""

from __future__ import annotations

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = (
    ROOT
    / "wp-content/uploads/axiom-company-registry/company_registry_compact.json"
)


def main() -> int:
    companies = json.loads(
        (ROOT / "data/universe/companies.json").read_text(encoding="utf-8")
    )
    securities = json.loads(
        (ROOT / "data/universe/securities.json").read_text(encoding="utf-8")
    )
    overview = json.loads(
        (ROOT / "data/generated/company_overview/index.json").read_text(
            encoding="utf-8"
        )
    )
    canonical_symbols = {
        str(ticker).strip().upper()
        for ticker, filename in (overview.get("ticker_to_file") or {}).items()
        if str(filename) == f"{str(ticker).strip().upper()}.json"
    }
    company_by_id = {
        row["company_id"]: row
        for row in companies
        if row.get("company_id") and row.get("status") == "active"
    }
    registry = {}

    for security in securities:
        ticker = str(security.get("ticker") or "").strip().upper()
        company_id = str(security.get("company_id") or "").strip()
        company = company_by_id.get(company_id)
        if (
            ticker not in canonical_symbols
            or company is None
            or security.get("status") != "active"
        ):
            continue

        registry[ticker] = {
            "company_id": company_id,
            "display_name": str(
                company.get("display_name")
                or company.get("legal_name")
                or ticker
            ).strip(),
            "ticker": ticker,
            "exchange": str(security.get("exchange") or "").strip().upper(),
            "currency": str(security.get("currency") or "").strip().upper(),
        }

    missing = canonical_symbols - set(registry)
    if missing:
        print(
            "Excluded stale overview symbols without active universe identity: "
            + ", ".join(sorted(missing))
        )

    payload = {
        "schema_version": "axiom-company-registry-compact.v1",
        "company_count": len(registry),
        "companies": {ticker: registry[ticker] for ticker in sorted(registry)},
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {payload['company_count']} symbols to {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
