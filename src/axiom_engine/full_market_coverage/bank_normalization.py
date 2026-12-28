"""Shared bank financial input normalization from SEC facts."""

import json
from functools import lru_cache
import zipfile
import re
from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

CACHE = Path("data/generated/provider_cache/sec/companyfacts")

BANK_INDUSTRIES = {
    "banks - regional",
    "banks - diversified",
}

ANNUAL_FORMS = {
    "10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A",
}

PROVISION_TAGS = (
    "ProvisionForCreditLosses",
    "ProvisionForLoanLeaseAndOtherLosses",
    "ProvisionForLoanAndLeaseLosses",
    "ProvisionForLoanLosses",
)

BORROWING_TAGS = (
    "ShortTermBorrowings",
    "LongTermDebtCurrent",
    "LongTermDebtNoncurrent",
    "LongTermDebt",
    "LongTermBorrowings",
    "SubordinatedDebt",
    "JuniorSubordinatedDebt",
    "FederalHomeLoanBankAdvances",
    "FederalFundsPurchased",
    "SecuritiesSoldUnderAgreementsToRepurchase",
)


def number(metric):
    if not isinstance(metric, dict):
        return None
    if metric.get("status") != "ready":
        return None
    try:
        v = Decimal(str(metric["value"]))
        return v if v.is_finite() else None
    except (InvalidOperation, KeyError, TypeError):
        return None


def periods(metric):
    return {
        str(x).rsplit(":", 2)[-2]
        for x in metric.get("source_record_ids", [])
        if str(x).endswith(":FY")
    }



BULK_ZIP = Path("data/onboarding/sec/companyfacts.zip")


PERSISTED_EVIDENCE = Path(
    "data/generated/canonical_financial_population/"
    "bank_financial_evidence.json"
)


@lru_cache(maxsize=1)
def _persisted_companyfacts():
    if not PERSISTED_EVIDENCE.is_file():
        return {}
    payload = json.loads(PERSISTED_EVIDENCE.read_text())
    if payload.get("version") != "bank-financial-evidence.v1":
        raise ValueError("Invalid bank financial evidence version")
    return payload["companies"]


def valid_companyfacts(raw, cik):
    if not isinstance(raw, dict):
        return False
    try:
        return (
            int(raw.get("cik")) == int(cik)
            and isinstance(raw.get("facts"), dict)
        )
    except (TypeError, ValueError, OverflowError):
        return False


def load_companyfacts(cik):
    filename = f"CIK{cik}.json"

    if BULK_ZIP.is_file():
        with zipfile.ZipFile(BULK_ZIP) as archive:
            for member in (
                filename,
                f"companyfacts/{filename}",
            ):
                try:
                    raw = json.loads(archive.read(member))
                except (KeyError, ValueError, UnicodeError):
                    continue

                if valid_companyfacts(raw, cik):
                    return raw

    path = CACHE / filename
    if path.is_file():
        try:
            raw = json.loads(path.read_text())
            if valid_companyfacts(raw, cik):
                return raw
        except (OSError, ValueError, UnicodeError):
            pass

    raw = _persisted_companyfacts().get(cik)
    return raw if valid_companyfacts(raw, cik) else None


def normalize_bank_inputs(
    *, company_id, ticker, financials, snapshot
):
    industry = str(
        (snapshot or {}).get("industry") or ""
    ).strip().lower()

    if industry not in BANK_INDUSTRIES:
        return financials, None

    result = deepcopy(financials)

    diagnostic = {
        "version": "bank-financial-normalization.v1",
        "status": "pending_financial_evidence",
        "reported_financials_preserved": True,
        "applied_metrics": [],
        "missing_metrics": [],
        "evidence": {},
    }

    def missing(reason):
        diagnostic["missing_metrics"].append(reason)
        return result, diagnostic

    match = re.search(r"CIK([0-9]+)", str(company_id), re.I)
    if not match:
        return missing("missing_cik")

    cik = match.group(1).zfill(10)
    raw = load_companyfacts(cik)
    if raw is None:
        return missing("missing_sec_companyfacts")
    if not valid_companyfacts(raw, cik):
        return missing("sec_identity_mismatch")

    facts = raw.get("facts", {}).get("us-gaap", {})

    ocf_metric = financials.get("operating_cash_flow") or {}
    capex_metric = financials.get("capital_expenditures") or {}

    ocf = number(ocf_metric)
    capex = number(capex_metric)

    ends = periods(ocf_metric)

    if ocf is None or len(ends) != 1:
        return missing("annual_ocf_unavailable")

    if ocf_metric.get("currency") != "USD":
        return missing("unsupported_currency")

    end = next(iter(ends))

    def observations(tag, duration):
        rows = facts.get(tag, {}).get("units", {}).get("USD", [])
        out = []

        for row in rows:
            if row.get("end") != end:
                continue
            if row.get("form") not in ANNUAL_FORMS:
                continue
            if not row.get("accn") or not row.get("filed"):
                continue
            if row["filed"] > date.today().isoformat():
                continue

            try:
                v = Decimal(str(row["val"]))
                if not v.is_finite():
                    continue

                if duration:
                    days = (
                        date.fromisoformat(row["end"])
                        - date.fromisoformat(row["start"])
                    ).days
                    if not 300 <= days <= 430:
                        continue
                elif row.get("start"):
                    continue

            except (KeyError, ValueError, InvalidOperation):
                continue

            out.append((tag, row, v))

        return out

    anchors = [
        item for item in observations(
            "NetCashProvidedByUsedInOperatingActivities", True
        )
        if item[2] == ocf
    ]

    if not anchors:
        return missing("reported_ocf_not_matched_to_sec")

    _, anchor, _ = max(
        anchors, key=lambda x: x[1]["filed"]
    )

    accn = anchor["accn"]
    start = anchor["start"]

    def select(tags, duration):
        for tag in tags:
            rows = [
                item for item in observations(tag, duration)
                if item[1]["accn"] == accn
                and (
                    not duration
                    or item[1].get("start") == start
                )
            ]
            values = {item[2] for item in rows}

            if len(values) == 1:
                return rows[0]

        return None

    def evidence(item):
        tag, row, value = item
        return {
            "tag": tag,
            "value": str(value),
            "accession": row["accn"],
            "period_end": row["end"],
            "filed_at": row["filed"],
        }

    provision = select(PROVISION_TAGS, True)

    if (
        provision is not None
        and provision[2] >= 0
        and capex is not None
        and capex_metric.get("currency") == "USD"
        and periods(capex_metric) == ends
    ):
        normalized = ocf - provision[2] - abs(capex)

        result["free_cash_flow"] = {
            **(financials.get("free_cash_flow") or {}),
            "status": "ready",
            "currency": "USD",
            "value": str(normalized),
            "normalization_basis":
                "ocf_less_credit_loss_provision_less_capex",
        }

        diagnostic["applied_metrics"].append("free_cash_flow")
        diagnostic["evidence"]["provision"] = evidence(provision)

    else:
        diagnostic["missing_metrics"].append(
            "aligned_credit_loss_provision_and_cashflow"
        )

    # Prefer explicitly reported aggregate borrowings.
    # Never sum potentially overlapping XBRL debt concepts.
    debt = select(
        ("Borrowings", "TotalBorrowings", "DebtCurrentAndNoncurrent"),
        False,
    )

    diagnostic["evidence"]["borrowing_candidates"] = [
        evidence(item)
        for tag in BORROWING_TAGS
        if (item := select((tag,), False)) is not None
    ]

    if debt is not None and debt[2] >= 0:
        original = financials.get("total_debt") or {}

        if periods(original) == ends:
            result["total_debt"] = {
                **original,
                "status": "ready",
                "currency": "USD",
                "value": str(debt[2]),
                "normalization_basis":
                    "sec_reported_aggregate_borrowings",
            }

            diagnostic["applied_metrics"].append("total_debt")
            diagnostic["evidence"]["total_borrowings"] = evidence(debt)

    if "total_debt" not in diagnostic["applied_metrics"]:
        diagnostic["missing_metrics"].append(
            "verified_total_borrowings"
        )

    diagnostic["status"] = (
        "applied"
        if len(diagnostic["applied_metrics"]) == 2
        else "partially_applied"
        if diagnostic["applied_metrics"]
        else "pending_financial_evidence"
    )

    return result, diagnostic
