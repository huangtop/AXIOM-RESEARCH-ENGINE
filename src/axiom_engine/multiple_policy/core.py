from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping

from axiom_engine.market_price_cache import market_rows, unpack_market_row


METHOD_TO_ASSUMPTION = {
    "forward_pe": "target_forward_pe",
    "price_to_sales": "target_forward_ps",
    "ev_to_ebitda": "target_ev_ebitda",
    "price_to_book": "target_forward_pb",
}
CONFIDENCE = {"none": 0, "low": 1, "medium": 2, "high": 3}


def _peer_assumptions(root: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Build cross-sectional peer medians for every classified operating company.

    A company's own observed multiple is never used in its target.  Sector peers
    are preferred, followed by theme peers and then the broader classified market
    when fewer than three valid peers exist.
    """
    overview_index = root / "data/generated/company_overview/index.json"
    coverage_index = root / "data/generated/full_market_coverage/full_market_coverage.json"
    if not overview_index.is_file() or not coverage_index.is_file():
        return {}, {"company_count": 0, "reason": "peer_inputs_unavailable"}
    overview = json.loads(overview_index.read_text(encoding="utf-8"))
    coverage = json.loads(coverage_index.read_text(encoding="utf-8"))

    yahoo_snapshot_path = (
        root / "data/generated/company/yahoo_company_snapshot.json"
    )
    yahoo_snapshot = (
        json.loads(yahoo_snapshot_path.read_text(encoding="utf-8"))
        if yahoo_snapshot_path.is_file()
        else {"symbols": {}}
    )
    yahoo_symbols = yahoo_snapshot.get("symbols") or {}
    ticker_files = overview.get("ticker_to_file") or {}
    coverage_files = (coverage.get("indexes") or {}).get("ticker_to_file") or {}
    profiles: dict[str, dict[str, Any]] = {}
    for ticker, card_file in coverage_files.items():
        filename = ticker_files.get(ticker)
        profile_path = overview_index.parent / str(filename) if filename else None
        if profile_path is not None and not profile_path.is_file():
            profile_path = overview_index.parent / "per-company" / str(filename)
        card_path = coverage_index.parent / str(card_file)
        if not card_path.is_file():
            continue
        profile = json.loads(profile_path.read_text(encoding="utf-8")) if profile_path is not None and profile_path.is_file() else {}
        path = profile.get("path") or {}
        theme = str(((path.get("theme") or {}).get("id") or "theme:unclassified"))
        sector = str(((path.get("sector") or {}).get("id") or "sector:unclassified"))
        card = json.loads(card_path.read_text(encoding="utf-8"))
        company_id = str(card.get("company_id") or (card.get("company") or {}).get("company_id") or "")
        if not company_id:
            continue
        profiles[company_id] = {
            "ticker": ticker,
            "theme": theme,
            "sector": sector,
            "card": card,
        }

    def value(layer: Mapping[str, Any], key: str) -> float | None:
        try:
            result = float(((layer.get(key) or {}).get("value")))
        except (TypeError, ValueError):
            return None
        return result if result > 0 else None

    observed: dict[str, dict[str, float]] = {}
    bounds = {
        "target_forward_pe": (1.0, 250.0),
        "target_peg": (0.05, 5.0),
        "target_forward_ps": (0.05, 100.0),
        "target_ev_ebitda": (0.5, 100.0),
        "target_forward_pb": (0.1, 100.0),
    }
    for company_id, profile in profiles.items():
        card = profile["card"]
        market, fin, est = card.get("market") or {}, card.get("financials") or {}, card.get("estimates") or {}
        try:
            price = float(market.get("current_price"))
        except (TypeError, ValueError):
            continue
        # PEG calibration must consume the current canonical Yahoo generation
        # directly. Full-market coverage is downstream of multiple policy, so
        # using its estimate layer here introduces a one-generation lag.
        ticker = str(profile.get("ticker") or "").upper()
        yahoo = yahoo_symbols.get(ticker) or {}

        try:
            eps = float(yahoo.get("forward_eps"))
        except (TypeError, ValueError):
            eps = None
        if eps is not None and eps <= 0:
            eps = None

        try:
            growth = float(yahoo.get("normalized_peg_growth"))
        except (TypeError, ValueError):
            growth = None
        if growth is not None and growth <= 0:
            growth = None
        revenue, ebitda = value(est, "forward_revenue"), value(est, "forward_ebitda") or value(est, "ebitda_ttm")
        shares, cash, debt = value(fin, "diluted_shares_outstanding"), value(fin, "cash_and_cash_equivalents"), value(fin, "total_debt")
        bvps = value(fin, "book_value_per_share")
        candidates: dict[str, float] = {}
        if eps:
            candidates["target_forward_pe"] = price / eps
            if growth:
                candidates["target_peg"] = price / eps / (growth * 100.0)
        if shares and revenue:
            candidates["target_forward_ps"] = price * shares / revenue
        if shares and ebitda and cash is not None and debt is not None:
            candidates["target_ev_ebitda"] = (price * shares + debt - cash) / ebitda
        if bvps:
            candidates["target_forward_pb"] = price / bvps
        observed[company_id] = {
            key: number for key, number in candidates.items()
            if bounds[key][0] <= number <= bounds[key][1]
        }

    output: dict[str, dict[str, Any]] = {}
    method_counts: dict[str, int] = {key: 0 for key in bounds}
    for company_id, profile in profiles.items():
        assumptions: dict[str, float] = {}
        evidence_ids: list[str] = []
        for key in bounds:
            sector_peers = [
                values[key] for peer_id, values in observed.items()
                if peer_id != company_id and profiles[peer_id]["sector"] == profile["sector"] and key in values
            ]
            theme_peers = [
                values[key] for peer_id, values in observed.items()
                if peer_id != company_id and profiles[peer_id]["theme"] == profile["theme"] and key in values
            ]
            if profile["sector"] != "sector:unclassified" and len(sector_peers) >= 3:
                peers, scope = sector_peers, profile["sector"]
            elif profile["theme"] != "theme:unclassified" and len(theme_peers) >= 3:
                peers, scope = theme_peers, profile["theme"]
            else:
                peers = [values[key] for peer_id, values in observed.items() if peer_id != company_id and key in values]
                scope = "operating-market"
            if len(peers) < 3:
                continue
            assumptions[key] = statistics.median(peers)
            evidence_ids.append(f"peer-median:{scope}:{key}:n{len(peers)}")
            method_counts[key] += 1
        if assumptions:
            output[company_id] = {
                "company_id": company_id,
                "policy_version": "classified-peer-cross-sectional-median.v031v.9",
                "evidence_ids": evidence_ids,
                "assumptions": assumptions,
            }
    return output, {
        "company_count": len(profiles),
        "policy_company_count": len(output),
        "observed_company_count": len(observed),
        "assumption_company_counts": method_counts,
    }

def _peer_median_evidence(
    evidence_ids: list[str] | set[str],
    assumption: str,
) -> dict[str, int]:
    result: dict[str, int] = {}

    marker = f":{assumption}:n"
    prefix = "peer-median:"

    for evidence_id in evidence_ids:
        text = str(evidence_id)
        if not text.startswith(prefix) or marker not in text:
            continue

        scope, count_text = text[len(prefix):].rsplit(marker, 1)
        try:
            count = int(count_text)
        except ValueError:
            continue

        if scope and count >= 0:
            result[scope] = max(result.get(scope, 0), count)

    return result


def _peer_sample_collapsed(
    prior_evidence: list[str] | set[str],
    current_evidence: list[str] | set[str],
    assumption: str,
) -> bool:
    prior = _peer_median_evidence(prior_evidence, assumption)
    current = _peer_median_evidence(current_evidence, assumption)

    for scope, current_count in current.items():
        prior_count = prior.get(scope)
        if prior_count is not None and current_count < prior_count:
            return True

    return False


MILESTONE_KEYS = (
    "milestone_success_probability",
    "milestone_success_value_per_share",
    "milestone_failure_value_per_share",
)



def _load_milestone_profile(root, symbol):
    path = (
        root / "data/generated/company_overview"
        / "per-company" / f"{symbol}.json"
    )

    if not path.is_file():
        return {}

    return json.loads(path.read_text(encoding="utf-8"))


def _milestone_business_model(profile):
    """Identify valuation economics from existing SEC evidence."""

    primary = profile.get("primary_business") or {}

    category = str(
        (primary.get("category") or {}).get("id") or ""
    )

    evidence = primary.get("offering_evidence") or []

    statements = " ".join(
        str(row.get("statement") or "").lower()
        for row in evidence
        if isinstance(row, Mapping)
        and row.get("provenance_id")
        and float(row.get("confidence") or 0) >= 0.80
    )

    if not statements:
        return None

    if (
        category == "utilities"
        and any(x in statements for x in (
            "fission", "nuclear reactor", "powerhouse"
        ))
        and any(x in statements for x in (
            "sell power", "selling power",
            "power purchase", "build, own, and operate"
        ))
    ):
        return "nuclear_power_project"

    if (
        category == "telecommunications"
        and "satellite" in statements
        and any(x in statements for x in (
            "revenue share", "mobile network",
            "direct-to-cell", "spacemobile"
        ))
    ):
        return "satellite_network"

    if (
        category == "aerospace_and_defense"
        and "launch services" in statements
        and any(x in statements for x in (
            "spacecraft", "launch vehicle",
            "space systems"
        ))
    ):
        return "space_operating_expansion"

    if (
        category == "software_and_data_services"
        and "quantum" in statements
    ):
        platform_count = sum(
            term in statements
            for term in (
                "quantum networking",
                "quantum sensing",
                "quantum security"
            )
        )

        if platform_count >= 2:
            return "technology_platform"

        if any(x in statements for x in (
            "quantum computing",
            "quantum computer",
            "quantum systems"
        )):
            return "technology_commercialization"

    return None


MILESTONE_V2_POLICIES = {
    "technology_commercialization": {
        "years": 5,
        "probability": "0.60",
        "discount": "0.15",
        "multiple": "15",
        "margin": None,
        "growth_cap": "0.80",
        "annual_dilution": "0.05",
    },
    "technology_platform": {
        "years": 5,
        "probability": "0.65",
        "discount": "0.15",
        "multiple": "12",
        "margin": None,
        "growth_cap": "0.55",
        "annual_dilution": "0.055",
    },
    "nuclear_power_project": {
        "years": 8,
        "probability": "0.60",
        "discount": "0.12",
        "multiple": "15",
        "margin": "0.40",
        "annual_dilution": "0.055",
    },
    "satellite_network": {
        "years": 4,
        "probability": "0.60",
        "discount": "0.15",
        "multiple": "18",
        "margin": "0.55",
        "growth_cap": "0.85",
        "annual_dilution": "0.075",
    },
    "space_operating_expansion": {
        "years": 4,
        "probability": "0.80",
        "discount": "0.12",
        "multiple": "25",
        "margin": "0.25",
        "growth_cap": "0.60",
        "annual_dilution": "0.045",
    },
}



MILESTONE_FINANCING_POLICIES = {
    "technology_commercialization": {
        "funding_years": 3,
        "equity_fraction": "0.80",
    },
    "technology_platform": {
        "funding_years": 3,
        "equity_fraction": "0.70",
    },
    "satellite_network": {
        "funding_years": 3,
        "equity_fraction": "0.50",
    },
    "space_operating_expansion": {
        "funding_years": 2,
        "equity_fraction": "0.60",
    },
}



MILESTONE_PROJECT_POLICY = {
    "deployment_fraction": "0.25",
    "capacity_factor": "0.90",
    "power_price_per_mwh": "100",
    "capex_per_mw": "5000000",
    "debt_fraction": "0.70",
    "funding_years": 3,
}

MILESTONE_ISSUE_DISCOUNT = Decimal("0.20")
MILESTONE_MAX_NEW_OWNERSHIP = Decimal("0.80")


def _milestone_financed_shares(
    base_shares,
    equity_funding,
    terminal_ev,
    terminal_net_debt,
    discount,
    years,
):
    """Policy-derived financing dilution.

    Uses success-case equity present value,
    never the subject stock price.
    """

    if equity_funding <= 0:
        return base_shares

    equity_pv = (
        max(
            Decimal("0"),
            terminal_ev - terminal_net_debt
        )
        / (1 + discount) ** years
    )

    if equity_pv <= 0:
        return None

    ownership = equity_funding / (
        equity_pv
        * (1 - MILESTONE_ISSUE_DISCOUNT)
    )

    if ownership >= MILESTONE_MAX_NEW_OWNERSHIP:
        return None

    return base_shares / (1 - ownership)


def _milestone_project_capacity(
    root,
    company_id,
):
    """Extract disclosed agreement capacity.

    Design capacity and industry market size
    are not treated as company deployment.
    """

    import re
    import json

    evidence_root = (
        root
        / "data/generated/canonical_business_evidence"
    )

    index_path = evidence_root / "index.json"

    if not index_path.is_file():
        return None

    index = json.loads(
        index_path.read_text(encoding="utf-8")
    )

    filename = (
        index.get("company_id_to_file") or {}
    ).get(company_id)

    if not filename:
        return None

    evidence_path = evidence_root / filename

    if not evidence_path.is_file():
        return None

    records = json.loads(
        evidence_path.read_text(encoding="utf-8")
    )

    if not records:
        return None

    records = sorted(
        records,
        key=lambda row: str(
            row.get("filing_date") or ""
        ),
        reverse=True,
    )

    # Use only the latest available filing.

    row = records[0]

    text = str(row.get("text") or "")

    evidence_id = row.get("business_evidence_id")

    if not text or not evidence_id:
        return None

    pattern = re.compile(
        r"([0-9][0-9,]*(?:\.[0-9]+)?)"
        r"\s*(gigawatts?|megawatts?|GW|MWe?)\b"
        r"(?:\s*\([^)]{1,12}\))?"
        r"\s*(?:master power agreement"
        r"|power purchase agreement"
        r"|power supply agreement)",
        re.IGNORECASE,
    )

    candidates = []

    for match in pattern.finditer(text):

        context = text[
            max(0, match.start() - 180):
            min(len(text), match.end() + 180)
        ]

        if not re.search(
            r"\b(signed|entered into|executed)\b",
            context,
            re.IGNORECASE,
        ):
            continue

        amount = Decimal(
            match.group(1).replace(",", "")
        )

        unit = match.group(2).lower()

        if unit == "gw" or unit.startswith("giga"):
            amount *= 1000

        if amount <= 0:
            continue

        candidates.append(amount)

    if not candidates:
        return None

    # Avoid summing potentially overlapping agreements.

    return {
        "agreement_capacity_mw": max(candidates),
        "evidence_id": str(evidence_id),
    }



def _milestone_staged_project_scenario(
    plan,
    snapshot,
    policy,
):
    """Research-input staged project financing.

    All monetary inputs are nominal USD.
    No subject share price or analyst target is used.
    Construction and financing inputs are not inferred
    from agreement capacity alone.
    """

    def num(value):
        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except (InvalidOperation, ValueError, TypeError):
            return None

    if not isinstance(plan, Mapping):
        return None

    evidence = plan.get("evidence_ids")

    if (
        not isinstance(evidence, list)
        or not evidence
        or not all(
            isinstance(x, str) and x.strip()
            for x in evidence
        )
    ):
        return None

    schedule = plan.get("annual_schedule")

    years = int(policy["years"])

    if (
        not isinstance(schedule, list)
        or len(schedule) != years
    ):
        return None

    cash = num(snapshot.get("total_cash"))
    debt = num(snapshot.get("total_debt"))
    shares = num(snapshot.get("shares_outstanding"))

    reserve = num(plan.get("minimum_cash_reserve"))
    failure = num(plan.get("failure_value_per_share"))
    capacity_factor = num(plan.get("capacity_factor"))
    power_price = num(plan.get("power_price_per_mwh"))
    capacity_limit = num(plan.get("agreement_capacity_mw"))

    values = (
        cash, debt, shares, reserve, failure,
        capacity_factor, power_price, capacity_limit
    )

    if any(v is None for v in values):
        return None

    if (
        cash < 0 or debt < 0 or shares <= 0
        or reserve < 0 or failure < 0
        or not 0 < capacity_factor <= 1
        or power_price <= 0
        or capacity_limit <= 0
    ):
        return None

    discount = Decimal(str(policy["discount"]))
    multiple = Decimal(str(policy["multiple"]))
    margin = Decimal(str(policy["margin"]))
    annual_dilution = Decimal(
        str(policy["annual_dilution"])
    )

    capacity = Decimal("0")
    parsed = []

    fields = (
        "commissioned_capacity_mw",
        "construction_capex",
        "operating_cash_flow",
        "debt_draw",
        "debt_repayment",
        "interest_paid",
        "equity_raise",
        "equity_issue_price",
    )

    for year, row in enumerate(schedule, 1):

        if not isinstance(row, Mapping):
            return None

        if row.get("year") != year:
            return None

        values = {
            key: num(row.get(key))
            for key in fields
        }

        if any(v is None for v in values.values()):
            return None

        if any(
            value < 0
            for key, value in values.items()
            if key != "operating_cash_flow"
        ):
            return None

        capacity += values["commissioned_capacity_mw"]

        if capacity > capacity_limit:
            return None

        parsed.append(values)

    if capacity <= 0:
        return None

    terminal_revenue = (
        capacity * Decimal("8760")
        * capacity_factor * power_price
    )

    terminal_ev = terminal_revenue * margin * multiple

    original_shares = shares

    # Annual funding and operating cash flow.
    # Debt interest and repayments are explicit.
    # Equity issue price must be research supplied.

    for row in parsed:

        cash += (
            row["operating_cash_flow"]
            + row["debt_draw"]
            + row["equity_raise"]
            - row["construction_capex"]
            - row["interest_paid"]
            - row["debt_repayment"]
        )

        debt += (
            row["debt_draw"]
            - row["debt_repayment"]
        )

        if debt < 0 or cash < reserve:
            return None

        shares *= 1 + annual_dilution

        equity_raise = row["equity_raise"]
        issue_price = row["equity_issue_price"]

        if equity_raise > 0:

            if issue_price <= 0:
                return None

            shares += equity_raise / issue_price

        if shares <= 0:
            return None

    terminal_net_debt = debt - cash

    success = (
        max(
            Decimal("0"),
            terminal_ev - terminal_net_debt
        )
        / shares
        / (1 + discount) ** years
    )

    if success <= failure:
        return None

    if shares < original_shares:
        return None

    return {
        "terminal_revenue": float(
            round(terminal_revenue, 6)
        ),
        "terminal_net_debt": float(
            round(terminal_net_debt, 6)
        ),
        "terminal_diluted_shares": float(
            round(shares, 6)
        ),
        "failure_value_per_share": float(
            round(failure, 6)
        ),
        "capacity_mw": float(capacity),
        "capacity_factor": float(capacity_factor),
        "power_price_per_mwh": float(power_price),
        "evidence_ids": sorted(
            set(evidence)
            | {"milestone-project:staged-research:v2.1"}
        ),
    }



MILESTONE_STAGED_PROJECT_POLICY = {
    "construction_years": 3,
    "interest_rate": "0.08",
    "debt_amortization_years": 15,
    "minimum_dscr": "1.50",
    "cash_conversion": "0.70",
    "reserve_years": "1.00",
}


def _automatic_milestone_project_plan(
    company,
    snapshot,
    profile,
    policy,
    root,
):
    """Capital-constrained staged commercialization.

    Agreement MW is a demand ceiling, not deployed MW.
    Reactor design size is extracted from filing evidence.
    Financing is hypothetical and policy-derived.

    No subject stock price, analyst target, uncommitted
    equity proceeds or customer prepayment is assumed.
    """

    import re

    D = Decimal
    zero = D("0")

    def num(value):
        try:
            result = D(str(value))
            return result if result.is_finite() else None
        except (InvalidOperation, ValueError, TypeError):
            return None

    if root is None:
        return None

    project = _milestone_project_capacity(
        root,
        str(company.get("company_id") or ""),
    )

    if not project:
        return None

    agreement = num(
        project.get("agreement_capacity_mw")
    )

    if agreement is None or agreement <= 0:
        return None

    # Extract disclosed design sizes.
    # Use the smallest evidenced design rather than
    # assuming the largest proposed reactor is ready.

    primary = profile.get("primary_business") or {}

    evidence_ids = {
        str(project["evidence_id"])
    }

    design_sizes = []

    for row in primary.get("offering_evidence") or []:

        confidence = num(row.get("confidence"))

        if confidence is None or confidence < D("0.80"):
            continue

        if not row.get("provenance_id"):
            continue

        statement = str(row.get("statement") or "")

        lower = statement.lower()

        if not any(
            term in lower
            for term in (
                "design",
                "powerhouse",
                "reactor",
            )
        ):
            continue

        matches = re.findall(
            r"([0-9]+(?:\.[0-9]+)?)\s*MWe?\b",
            statement,
            flags=re.IGNORECASE,
        )

        for match in matches:
            size = num(match)

            if size is not None and size > 0:
                design_sizes.append(size)

                if row.get("business_evidence_id"):
                    evidence_ids.add(
                        str(row["business_evidence_id"])
                    )

    if not design_sizes:
        return None

    unit_mw = min(design_sizes)

    cash = num(snapshot.get("total_cash"))
    debt = num(snapshot.get("total_debt"))
    shares = num(snapshot.get("shares_outstanding"))
    ocf = num(snapshot.get("operating_cash_flow_ttm"))

    if any(
        value is None
        for value in (cash, debt, shares, ocf)
    ):
        return None

    if cash < 0 or debt < 0 or shares <= 0:
        return None

    years = int(policy["years"])

    cfg = MILESTONE_STAGED_PROJECT_POLICY
    base = MILESTONE_PROJECT_POLICY

    lead = int(cfg["construction_years"])
    rate = D(cfg["interest_rate"])
    amort = int(cfg["debt_amortization_years"])
    dscr = D(cfg["minimum_dscr"])
    conversion = D(cfg["cash_conversion"])

    capex_mw = D(base["capex_per_mw"])
    leverage = D(base["debt_fraction"])
    capacity_factor = D(base["capacity_factor"])
    power_price = D(base["power_price_per_mwh"])
    margin = D(policy["margin"])

    capacity_limit = (
        agreement * D(base["deployment_fraction"])
    )

    annual_burn = max(zero, -ocf)

    reserve = (
        annual_burn * D(cfg["reserve_years"])
    )

    initial_cash = cash
    initial_debt = debt

    if cash <= reserve:
        return None

    revenue_per_mw = (
        D("8760") * capacity_factor * power_price
    )

    cashflow_per_mw = (
        revenue_per_mw * margin * conversion
    )

    unit_capex = unit_mw * capex_mw

    # Project debt is capped by both loan-to-cost
    # and estimated operating debt-service coverage.

    annuity_factor = (
        rate / (1 - (1 + rate) ** (-amort))
    )

    unit_debt = min(
        unit_capex * leverage,
        cashflow_per_mw * unit_mw
        / dscr / annuity_factor,
    )

    unit_equity = unit_capex - unit_debt

    if unit_equity <= 0:
        return None

    # Commit only units whose remaining construction
    # and operating liquidity can be funded.

    projects = []
    schedule = []

    commissioned = zero
    committed = zero
    project_debt = zero

    for year in range(1, years + 1):

        # Commission at the beginning of the year
        # following the construction period.

        new_capacity = sum(
            (
                item["mw"]
                for item in projects
                if item["commission_year"] == year
            ),
            zero,
        )

        commissioned += new_capacity

        operating_cf = (
            commissioned * cashflow_per_mw
            - annual_burn
        )

        # Existing corporate debt is retained.
        # Apply the policy rate to existing and
        # hypothetical project debt.

        interest = (
            initial_debt + project_debt
        ) * rate

        repayment = min(
            project_debt,
            max(
                zero,
                project_debt * annuity_factor
                - project_debt * rate,
            ),
        )

        active = [
            item for item in projects
            if item["start_year"] <= year
            < item["commission_year"]
        ]

        capex = sum(
            (
                item["capex"] / lead
                for item in active
            ),
            zero,
        )

        draw = sum(
            (
                item["debt"] / lead
                for item in active
            ),
            zero,
        )

        # Approximate half-year interest on new draws.

        interest += draw * rate / 2

        available = (
            cash + operating_cf
            - interest - repayment
            - capex + draw
        )

        remaining_equity = sum(
            (
                (item["capex"] - item["debt"])
                * (item["commission_year"] - year - 1)
                / lead
                for item in active
            ),
            zero,
        )

        # Reserve future corporate burn and committed
        # construction costs before approving expansion.

        future_burn = (
            annual_burn * (years - year)
        )

        future_interest_buffer = (
            initial_debt + project_debt + draw
        ) * rate * (years - year)

        investable = max(
            zero,
            available
            - reserve
            - remaining_equity
            - future_burn
            - future_interest_buffer,
        )

        if year + lead <= years:

            remaining_units = int(
                max(zero, capacity_limit - committed)
                / unit_mw
            )

            # Include construction-period interest
            # in the affordability calculation.

            financing_buffer = (
                unit_debt * rate * lead
            )

            affordable_units = int(
                investable
                / (unit_equity + financing_buffer)
            )

            units = min(
                remaining_units,
                affordable_units,
            )

            if units > 0:

                batch_mw = unit_mw * units
                batch_capex = unit_capex * units
                batch_debt = unit_debt * units

                projects.append({
                    "start_year": year,
                    "commission_year": year + lead,
                    "mw": batch_mw,
                    "capex": batch_capex,
                    "debt": batch_debt,
                })

                committed += batch_mw

                capex += batch_capex / lead
                draw += batch_debt / lead

                interest += (
                    batch_debt / lead * rate / 2
                )

        cash += (
            operating_cf
            + draw
            - capex
            - interest
            - repayment
        )

        project_debt += draw - repayment

        if cash < reserve or project_debt < 0:
            return None

        schedule.append({
            "year": year,
            "commissioned_capacity_mw":
                float(new_capacity),
            "construction_capex":
                float(capex),
            "operating_cash_flow":
                float(operating_cf),
            "debt_draw":
                float(draw),
            "debt_repayment":
                float(repayment),
            "interest_paid":
                float(interest),
            "equity_raise": 0.0,
            "equity_issue_price": 0.0,
        })

    if commissioned <= 0:
        return None

    # Failure recovery: cash remaining after one year
    # of corporate burn and existing liabilities.
    # No speculative reactor salvage value.

    failure = (
        max(
            zero,
            initial_cash
            - annual_burn
            - initial_debt
        )
        / shares
        / (1 + D(policy["discount"]))
    )

    if snapshot.get("fetched_at"):
        evidence_ids.add(
            "yahoo-snapshot:"
            + str(snapshot["fetched_at"])
        )

    evidence_ids.add(
        "milestone-project:staged-policy:v2.2"
    )

    evidence_ids.add(
        "milestone-financing:v2.2:capital-constrained"
    )

    return {
        "agreement_capacity_mw": float(agreement),
        "capacity_factor": float(capacity_factor),
        "power_price_per_mwh": float(power_price),
        "minimum_cash_reserve": float(reserve),
        "failure_value_per_share": float(failure),
        "evidence_ids": sorted(evidence_ids),
        "annual_schedule": schedule,
    }


def _build_operating_scenario(
    company,
    snapshot,
    profile,
    *,
    root=None,
):
    """Automatic V2.1 operating scenario policy.

    Research scenarios take precedence.
    Automatic scenarios remain policy-derived.
    No subject price or analyst target is used.
    """

    def num(value):
        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except (InvalidOperation, ValueError, TypeError):
            return None

    business_model = _milestone_business_model(profile)

    policy = MILESTONE_V2_POLICIES.get(business_model)

    if policy is None:
        return None

    if business_model == "nuclear_power_project":
        project_plan = company.get("project_plan")

        if project_plan is not None:
            return _milestone_staged_project_scenario(
                project_plan,
                snapshot,
                policy,
            )

    retained = company.get("operating_scenario")

    if isinstance(retained, Mapping):
        scenario = dict(retained)

        required = [
            "terminal_net_debt",
            "failure_value_per_share",
        ]

        if business_model == "nuclear_power_project":
            required.extend([
                "capacity_mw",
                "capacity_factor",
                "power_price_per_mwh",
            ])

        if (
            not scenario.get("evidence_ids")
            or any(
                scenario.get(key) is None
                for key in required
            )
        ):
            return None

        return scenario

    # Nuclear projects require independently sourced
    # capacity, commercial operation and financing data.
    # Do not confuse design capacity with deployed MW.

    is_project = (
        business_model == "nuclear_power_project"
    )

    project = None

    if is_project:
        plan = _automatic_milestone_project_plan(
            company,
            snapshot,
            profile,
            policy,
            root,
        )

        if plan is None:
            return None

        return _milestone_staged_project_scenario(
            plan,
            snapshot,
            policy,
        )

    financing = MILESTONE_FINANCING_POLICIES.get(
        business_model
    )

    if financing is None:
        return None

    annual = snapshot.get("annual_estimates") or {}

    current = annual.get("CURRENT_FY") or {}
    following = annual.get("NEXT_FY") or {}

    revenue = num(current.get("revenue"))
    next_revenue = num(following.get("revenue"))
    eps = num(current.get("eps"))
    ebitda = num(snapshot.get("ebitda_ttm"))

    cash = num(snapshot.get("total_cash"))
    debt = num(snapshot.get("total_debt"))
    shares = num(snapshot.get("shares_outstanding"))

    operating_cf = num(
        snapshot.get("operating_cash_flow_ttm")
    )

    free_cf = num(
        snapshot.get("free_cash_flow_ttm")
    )

    required = (
        revenue, next_revenue, eps, ebitda,
        cash, debt, shares, operating_cf, free_cf
    )

    if any(v is None for v in required):
        return None

    if (
        revenue <= 0
        or next_revenue <= 0
        or shares <= 0
        or cash < 0
        or debt < 0
    ):
        return None

    if eps > 0 and ebitda > 0:
        return None

    years = policy["years"]

    project_capex = Decimal("0")
    project_inputs = {}

    growth = next_revenue / revenue - 1

    if growth <= 0:
        return None

    growth = min(
        growth,
        Decimal(str(policy["growth_cap"]))
    )

    terminal_revenue = (
        next_revenue
        * (1 + growth) ** (years - 1)
    )

    # Estimate annual cash consumption from actual FCF.

    annual_burn = max(
        Decimal("0"),
        -free_cf
    )

    funding_years = financing["funding_years"]

    # Project capex is modeled separately.
    # Use operating cash burn to avoid counting
    # historical capex twice in project scenarios.

    if is_project:
        annual_burn = max(
            Decimal("0"),
            -operating_cf
        )

    cumulative_burn = (
        annual_burn * funding_years
        + project_capex
    )

    # Retain a six-month liquidity reserve.

    liquidity_reserve = (
        annual_burn * Decimal("0.50")
    )

    funding_gap = max(
        Decimal("0"),
        cumulative_burn + liquidity_reserve - cash
    )

    equity_fraction = Decimal(
        financing["equity_fraction"]
    )

    equity_funding = funding_gap * equity_fraction

    debt_funding = funding_gap * (
        1 - equity_fraction
    )

    terminal_cash = max(
        Decimal("0"),
        cash + funding_gap - cumulative_burn
    )

    terminal_debt = debt + debt_funding

    terminal_net_debt = (
        terminal_debt - terminal_cash
    )

    # Baseline dilution from V2 policy.

    diluted_shares = shares * (
        1 + Decimal(policy["annual_dilution"])
    ) ** years

    # Additional financing dilution cannot be
    # reliably calculated without an issue-price
    # assumption. Fail closed instead of using
    # the subject market price.

    terminal_ev = (
        terminal_revenue
        * Decimal(str(policy["multiple"]))
    )

    if policy.get("margin") is not None:
        terminal_ev *= Decimal(
            str(policy["margin"])
        )

    diluted_shares = _milestone_financed_shares(
        diluted_shares,
        equity_funding,
        terminal_ev,
        terminal_net_debt,
        Decimal(str(policy["discount"])),
        years,
    )

    if diluted_shares is None:
        return None

    # Conservative failure scenario:
    # one year of cash consumption followed by
    # repayment of existing debt.
    # No unverified intangible recovery value.

    failure_equity = max(
        Decimal("0"),
        cash - annual_burn - debt
    )

    failure_value = (
        failure_equity
        / shares
        / (1 + Decimal(policy["discount"]))
    )

    evidence_ids = sorted({
        str(row.get("business_evidence_id"))
        for row in (
            (profile.get("primary_business") or {})
            .get("offering_evidence") or []
        )
        if isinstance(row, Mapping)
        and row.get("business_evidence_id")
    })

    if not evidence_ids:
        return None

    fetched_at = snapshot.get("fetched_at")

    if not fetched_at:
        return None

    evidence_ids.extend([
        f"yahoo-snapshot:{fetched_at}",
        f"milestone-financing:v2.1:{business_model}",
    ])

    if project is not None:
        evidence_ids.append(
            project["evidence_id"]
        )

    return {
        **project_inputs,
        "terminal_revenue": float(
            round(terminal_revenue, 6)
        ),
        "terminal_net_debt": float(
            round(terminal_net_debt, 6)
        ),
        "terminal_diluted_shares": float(
            round(diluted_shares, 6)
        ),
        "failure_value_per_share": float(
            round(failure_value, 6)
        ),
        "evidence_ids": evidence_ids,
    }


def _derive_milestone_assumptions(
    snapshot,
    peer_ps=None,
    *,
    profile=None,
    operating_scenario=None,
):
    """V2 commercialization scenario valuation.

    Policy-derived research only.
    No subject share price or analyst price target.
    """

    def num(value):
        try:
            result = Decimal(str(value))
            return result if result.is_finite() else None
        except (InvalidOperation, ValueError, TypeError):
            return None

    business_model = _milestone_business_model(
        profile or {}
    )

    policy = MILESTONE_V2_POLICIES.get(business_model)

    if policy is None:
        return None

    annual = snapshot.get("annual_estimates") or {}
    current = annual.get("CURRENT_FY") or {}
    following = annual.get("NEXT_FY") or {}

    revenue = num(current.get("revenue"))
    next_revenue = num(following.get("revenue"))
    eps = num(current.get("eps"))
    ebitda = num(snapshot.get("ebitda_ttm"))
    shares = num(snapshot.get("shares_outstanding"))
    cash = num(snapshot.get("total_cash"))
    debt = num(snapshot.get("total_debt"))

    required = (
        revenue, next_revenue, eps,
        ebitda, shares, cash, debt
    )

    if any(v is None for v in required):
        return None

    if (
        revenue <= 0 or next_revenue <= 0
        or shares <= 0 or cash < 0 or debt < 0
    ):
        return None

    if eps > 0 and ebitda > 0:
        return None

    years = policy["years"]
    probability = Decimal(policy["probability"])
    discount_rate = Decimal(policy["discount"])
    multiple = Decimal(policy["multiple"])

    discount = (1 + discount_rate) ** years

    diluted_shares = shares * (
        1 + Decimal(policy["annual_dilution"])
    ) ** years

    scenario = operating_scenario or {}

    # An explicit operating scenario may provide
    # independently researched terminal economics.

    terminal_revenue = num(
        scenario.get("terminal_revenue")
    )

    terminal_net_debt = num(
        scenario.get("terminal_net_debt")
    )

    explicit_shares = num(
        scenario.get("terminal_diluted_shares")
    )

    if explicit_shares is not None:
        if explicit_shares < shares:
            return None
        diluted_shares = explicit_shares

    if business_model == "nuclear_power_project":
        capacity = num(scenario.get("capacity_mw"))
        power_price = num(
            scenario.get("power_price_per_mwh")
        )
        capacity_factor = num(
            scenario.get("capacity_factor")
        )

        if (
            capacity is None
            or power_price is None
            or capacity_factor is None
            or capacity <= 0
            or power_price <= 0
            or not 0 < capacity_factor <= 1
        ):
            return None

        terminal_revenue = (
            capacity * Decimal("8760")
            * capacity_factor * power_price
        )

    elif terminal_revenue is None:
        growth = next_revenue / revenue - 1

        if growth <= 0:
            return None

        growth = min(
            growth,
            Decimal(policy["growth_cap"])
        )

        terminal_revenue = (
            next_revenue * (1 + growth) ** (years - 1)
        )

    if terminal_revenue is None or terminal_revenue <= 0:
        return None

    # Do not assume future project financing is zero.

    if terminal_net_debt is None:
        return None

    if policy["margin"] is None:
        enterprise_value = terminal_revenue * multiple
    else:
        enterprise_value = (
            terminal_revenue
            * Decimal(policy["margin"])
            * multiple
        )

    success_value = max(
        Decimal("0"),
        enterprise_value - terminal_net_debt
    ) / diluted_shares / discount

    # Failure recovery must be independently estimated.
    # EBITDA loss is not a substitute for cash burn.

    failure_value = num(
        scenario.get("failure_value_per_share")
    )

    if failure_value is None or failure_value < 0:
        return None

    if success_value <= failure_value:
        return None

    return {
        "milestone_success_probability": float(probability),
        "milestone_success_value_per_share": float(
            round(success_value, 6)
        ),
        "milestone_failure_value_per_share": float(
            round(failure_value, 6)
        ),
    }


def build_multiple_policy(
    root: Path,
    *,
    benchmark_path: str = "data/generated/historical_multiple_benchmark/historical_multiple_benchmark.json",
    company_snapshot_path: str = "data/generated/company/yahoo_company_snapshot.json",
    market_path: str = "data/generated/market/previous_close_cache.json",
    existing_policy_path: str = "data/knowledge/valuation_assumptions.json",
    minimum_confidence: str = "medium",
) -> dict[str, Any]:
    benchmark_file = root / benchmark_path
    payload = json.loads(benchmark_file.read_text(encoding="utf-8")) if benchmark_file.is_file() else {"schema_version": "historical-multiple-benchmark.v030.13.3", "benchmarks": []}
    if payload.get("schema_version") != "historical-multiple-benchmark.v030.13.3":
        raise ValueError("unsupported historical multiple benchmark")
    threshold = CONFIDENCE[minimum_confidence]
    companies, peer_summary = _peer_assumptions(root)

    milestone_peer_ps = {}

    for company_id, row in companies.items():
        evidence = row.get("evidence_ids") or []

        classified_peer = any(
            str(item).startswith("peer-median:")
            and ":target_forward_ps:n" in str(item)
            and not str(item).startswith(
                "peer-median:operating-market:"
            )
            for item in evidence
        )

        if classified_peer:
            milestone_peer_ps[company_id] = (
                row.get("assumptions") or {}
            ).get("target_forward_ps")
    existing_file = root / existing_policy_path
    existing = json.loads(existing_file.read_text(encoding="utf-8")) if existing_file.is_file() else []
    for prior in existing:
        company_id = str(prior.get("company_id") or "")
        assumptions = prior.get("assumptions") or {}
        if not company_id or not assumptions:
            continue
        company = companies.setdefault(company_id, {
            "company_id": company_id,
            "policy_version": str(prior.get("policy_version") or "preserved-existing-policy.v031v.9"),
            "evidence_ids": list(prior.get("evidence_ids") or []),
            "assumptions": {},
        })
        # Preserve already-published target multiples against ordinary market
        # movement. PEG is the exception during this contract migration: legacy
        # target_peg values were calibrated from fiscal-transition growth, while
        # production PEG valuation now uses normalized_peg_growth. If the new peer
        # calibration produced target_peg, do not overwrite it with the legacy value.
        preserved_assumptions = dict(assumptions)

        prior_milestone_roles = (
            prior.get("assumption_roles") or {}
        )

        for key in MILESTONE_KEYS:
            if prior_milestone_roles.get(key) == "policy_derived":
                preserved_assumptions.pop(key, None)

        recalibrated_assumptions = set(company.get("assumptions", {}))
        current_evidence = set(company.get("evidence_ids") or [])
        retained_plan = prior.get("project_plan")

        if isinstance(retained_plan, Mapping):
            company["project_plan"] = dict(retained_plan)

        retained_scenario = prior.get("operating_scenario")

        automatic_scenario = (
            isinstance(retained_scenario, Mapping)
            and any(
                str(item).startswith((
                    "milestone-financing:",
                    "milestone-project:staged-research:",
                ))
                for item in (
                    retained_scenario.get("evidence_ids") or []
                )
            )
        )

        if (
            isinstance(retained_scenario, Mapping)
            and not automatic_scenario
        ):
            company["operating_scenario"] = dict(
                retained_scenario
            )



        stale_scenario_evidence = set()

        if automatic_scenario:
            stale_scenario_evidence = set(
                retained_scenario.get("evidence_ids") or []
            )

        prior_evidence = {
            item for item in (prior.get("evidence_ids") or [])
            if not str(item).startswith("milestone-policy:")
            and item not in stale_scenario_evidence
        }

        # During normalized-PEG migration, a temporarily incomplete Yahoo
        # generation can collapse the valid peer sample. Do not let a smaller
        # same-scope sample overwrite an already-published PEG target.
        preserve_prior_peg = (
            "target_peg" in recalibrated_assumptions
            and "target_peg" in preserved_assumptions
            and _peer_sample_collapsed(
                prior_evidence,
                current_evidence,
                "target_peg",
            )
        )

        if preserve_prior_peg:
            company["assumptions"]["target_peg"] = preserved_assumptions[
                "target_peg"
            ]
            recalibrated_assumptions.remove("target_peg")

            # The current PEG calibration is based on a collapsed peer sample, so its
            # PEG provenance must not be published.
            current_evidence = {
                evidence_id
                for evidence_id in current_evidence
                if not (
                    str(evidence_id).startswith("peer-median:")
                    and ":target_peg:" in str(evidence_id)
                )
            }

            # The preserved PEG value predates the current calibration generation.
            # Historical policy files may contain accumulated peer-median generations,
            # and those evidence IDs cannot be proven to correspond to the preserved
            # target value. Do not republish stale PEG peer provenance.
            prior_evidence = {
                evidence_id
                for evidence_id in prior_evidence
                if not (
                    str(evidence_id).startswith("peer-median:")
                    and ":target_peg:" in str(evidence_id)
                )
            }

        elif "target_peg" in recalibrated_assumptions:
            preserved_assumptions.pop("target_peg", None)

        company["assumptions"].update(preserved_assumptions)

        # Preserve provenance for assumptions retained from
        # the existing research policy.
        prior_roles = prior.get("assumption_roles") or {}

        if isinstance(prior_roles, dict):
            roles = company.setdefault("assumption_roles", {})

            for key in preserved_assumptions:
                if key in prior_roles:
                    roles[key] = prior_roles[key]

        if recalibrated_assumptions:
            prior_evidence = {
                evidence_id
                for evidence_id in prior_evidence
                if not (
                    str(evidence_id).startswith("peer-median:")
                    and any(
                        f":{assumption}:" in str(evidence_id)
                        for assumption in recalibrated_assumptions
                    )
                )
            }

        company["evidence_ids"] = sorted(
            current_evidence | prior_evidence
        )
    rejected: list[dict[str, Any]] = []
    securities_file = root / "data/universe/securities.json"
    securities = json.loads(securities_file.read_text(encoding="utf-8")) if securities_file.is_file() else []
    company_by_symbol = {str(row.get("ticker") or "").upper(): str(row.get("company_id")) for row in securities if row.get("ticker") and row.get("company_id")}

    def number(value: Any) -> Decimal | None:
        try:
            result = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
        return result if result.is_finite() else None

    def positive(value: Any) -> Decimal | None:
        result = number(value)
        return result if result is not None and result > 0 else None

    # Preserve explicit company/scenario assumptions as independent model inputs.
    # Analyst target prices are deliberately excluded: reverse-engineering one
    # target into several multiples forces those models to return the same value.
    scenario_file = root / "data/valuation/valuation_scenarios.json"
    assumption_file = root / "data/valuation/valuation_assumptions.json"
    scenarios = json.loads(scenario_file.read_text(encoding="utf-8")) if scenario_file.is_file() else []
    scenario_company = {
        str(row.get("scenario_id")): str(row.get("company_id"))
        for row in scenarios
        if row.get("scenario_type") == "base"
    }
    key_map = {
        "target_pe": "target_forward_pe",
        "target_peg": "target_peg",
        "target_ps": "target_forward_ps",
        "target_pb": "target_forward_pb",
        "target_ev_ebitda": "target_ev_ebitda",
    }
    explicit = json.loads(assumption_file.read_text(encoding="utf-8")) if assumption_file.is_file() else []
    for row in explicit:
        target_key = key_map.get(str(row.get("key") or ""))
        legacy_company_id = scenario_company.get(str(row.get("scenario_id") or ""))
        symbol = str(legacy_company_id or "").rsplit("-", 1)[-1].upper()
        company_id = company_by_symbol.get(symbol)
        value = number(row.get("value"))
        if not target_key or not company_id or value is None or value <= 0:
            continue
        company = companies.setdefault(company_id, {
            "company_id": company_id,
            "policy_version": "explicit-base-scenario.v031v.7",
            "evidence_ids": [],
            "assumptions": {},
        })
        company["assumptions"][target_key] = float(value)
        company["evidence_ids"].extend(str(value) for value in row.get("source_ref_ids") or [])
    for row in payload.get("benchmarks", []):
        method = row.get("method")
        target = METHOD_TO_ASSUMPTION.get(str(method))
        value = (row.get("benchmark") or {}).get("target_multiple")
        if target is None or row.get("status") != "ready" or CONFIDENCE.get(str(row.get("confidence")), 0) < threshold or not isinstance(value, (int, float)) or value <= 0:
            rejected.append({"company_id": row.get("company_id"), "method": method, "reason": "benchmark_not_policy_eligible"})
            continue
        company_id = str(row["company_id"])
        company = companies.setdefault(company_id, {"company_id": company_id, "policy_version": "historical-median-multiple.v031v.6", "evidence_ids": [], "assumptions": {}})
        evidence_id = f"historical-multiple-benchmark:{company_id}:{method}:{row.get('selected_window')}:{row.get('latest_observation_date')}"
        company["evidence_ids"].append(evidence_id)
        company["assumptions"][target] = value
        company["policy_version"] = "historical-median-over-analyst-consensus.v031v.6"

    # Subject-company market multiples remain the production anchor for the
    # two forward market-multiple models, but P/E and P/S are normalized for
    # forward fundamental expansion with alpha=0.5:
    #
    #   target_multiple = current_multiple / sqrt(forward_fundamental / trailing_fundamental)
    #
    # This prevents a large forward EPS/revenue step-up from being valued at an
    # unchanged trailing multiple.  EV/EBITDA and P/B are intentionally left
    # unchanged in this revision because the Yahoo snapshot does not provide
    # horizon-matched forward EBITDA or forward BVPS.
    snapshot_file = root / company_snapshot_path
    snapshot_payload = json.loads(snapshot_file.read_text(encoding="utf-8")) if snapshot_file.is_file() else {}

    # Canonical market-price domain. Yahoo company snapshots remain a source for
    # company fundamentals / analyst estimates, but never for the stock price.
    market_file = root / market_path
    market_payload = (
        json.loads(market_file.read_text(encoding="utf-8"))
        if market_file.is_file()
        else {"symbols": {}}
    )
    market_symbols = market_rows(market_payload)

    roll_forward_bounds = {
        "target_forward_pe": (1.0, 500.0),
        "target_forward_ps": (0.05, float("inf")),
        "target_ev_ebitda": (0.5, 250.0),
        "target_forward_pb": (0.1, 100.0),
    }
    market_roll_forward_count = 0
    normalized_pe_count = 0
    normalized_ps_count = 0

    def sqrt_ratio(forward_value: Decimal | None, trailing_value: Decimal | None) -> Decimal | None:
        if forward_value is None or trailing_value is None or forward_value <= 0 or trailing_value <= 0:
            return None
        ratio = forward_value / trailing_value
        return ratio.sqrt() if ratio > 0 else None

    for symbol, snapshot in (snapshot_payload.get("symbols") or {}).items():
        if not isinstance(snapshot, Mapping):
            continue
        company_id = company_by_symbol.get(str(symbol).upper())
        if not company_id:
            continue

        market_row = unpack_market_row(market_symbols.get(str(symbol).upper()))
        price = positive(market_row.get("close"))

        shares = positive(snapshot.get("shares_outstanding"))
        revenue_ttm = positive(snapshot.get("revenue_ttm"))
        trailing_eps = positive(snapshot.get("trailing_eps"))

        annual = snapshot.get("annual_estimates")
        current_fy = annual.get("CURRENT_FY") if isinstance(annual, Mapping) else None
        current_fy_eps = positive(current_fy.get("eps")) if isinstance(current_fy, Mapping) else None
        current_fy_revenue = positive(current_fy.get("revenue")) if isinstance(current_fy, Mapping) else None

        # P/E normalization: rebuild the observed current P/E from the
        # canonical market close and trailing EPS, then compress it by the
        # square root of CURRENT_FY consensus EPS expansion versus trailing EPS.
        # Yahoo snapshot.trailing_pe is deliberately ignored so market price has
        # exactly one source of truth across valuation.
        current_pe = (
            price / trailing_eps
            if price is not None and trailing_eps is not None and trailing_eps > 0
            else None
        )
        pe_scale = sqrt_ratio(current_fy_eps, trailing_eps)
        normalized_pe = (
            current_pe / pe_scale
            if current_pe is not None and pe_scale is not None
            else current_pe
        )

        # P/S normalization: current subject-company P/S compressed by the
        # square root of CURRENT_FY consensus revenue expansion versus TTM revenue.
        current_ps = (price * shares / revenue_ttm) if price and shares and revenue_ttm else None
        ps_scale = sqrt_ratio(current_fy_revenue, revenue_ttm)
        normalized_ps = current_ps / ps_scale if current_ps is not None and ps_scale is not None else current_ps

        observed = {
            "target_forward_pe": normalized_pe,
            "target_forward_ps": normalized_ps,
            # Deliberately unchanged in this revision.
            "target_ev_ebitda": positive(snapshot.get("enterprise_to_ebitda")),
            "target_forward_pb": positive(snapshot.get("price_to_book")),
        }
        bounded = {
            key: float(value)
            for key, value in observed.items()
            if value is not None and roll_forward_bounds[key][0] <= float(value) <= roll_forward_bounds[key][1]
        }
        if not bounded:
            continue

        company = companies.setdefault(company_id, {
            "company_id": company_id,
            "policy_version": "yahoo-market-roll-forward-normalized-pe-ps.v031v.12",
            "evidence_ids": [],
            "assumptions": {},
        })
        company["assumptions"].update(bounded)

        assumption_roles = company.setdefault("assumption_roles", {})
        assumption_roles.update({key: "market_anchored" for key in bounded})
        if "target_forward_pe" in bounded and pe_scale is not None:
            assumption_roles["target_forward_pe"] = "market_anchored_fundamental_normalized"
            normalized_pe_count += 1
        if "target_forward_ps" in bounded and ps_scale is not None:
            assumption_roles["target_forward_ps"] = "market_anchored_fundamental_normalized"
            normalized_ps_count += 1

        market_as_of = str(
            market_row.get("session_date")
            or market_row.get("fetched_at")
            or "undated"
        )
        snapshot_as_of = str(
            snapshot.get("fetched_at")
            or snapshot.get("last_refresh")
            or "undated"
        )
        evidence = set()
        for key in bounded:
            if key in {"target_forward_pe", "target_forward_ps"}:
                evidence.add(
                    f"canonical-market-close:{str(symbol).upper()}:{key}:{market_as_of}"
                )
            else:
                evidence.add(
                    f"yahoo-market-multiple:{str(symbol).upper()}:{key}:{snapshot_as_of}"
                )
        if pe_scale is not None and "target_forward_pe" in bounded:
            evidence.add(
                f"fundamental-normalization:{str(symbol).upper()}:target_forward_pe:"
                f"alpha0.5:ttm_eps={trailing_eps}:current_fy_eps={current_fy_eps}"
            )
        if ps_scale is not None and "target_forward_ps" in bounded:
            evidence.add(
                f"fundamental-normalization:{str(symbol).upper()}:target_forward_ps:"
                f"alpha0.5:ttm_revenue={revenue_ttm}:current_fy_revenue={current_fy_revenue}"
            )
        company["evidence_ids"] = sorted(set(company.get("evidence_ids") or []) | evidence)
        company["policy_version"] = "yahoo-market-roll-forward-normalized-pe-ps.v031v.12"
        market_roll_forward_count += 1

    milestone_count = 0

    for symbol, snapshot in (
        snapshot_payload.get("symbols") or {}
    ).items():

        if not isinstance(snapshot, Mapping):
            continue

        company_id = company_by_symbol.get(
            str(symbol).upper()
        )

        company = companies.get(company_id)

        if company is None:
            continue

        assumptions = company.setdefault("assumptions", {})
        roles = company.setdefault("assumption_roles", {})

        # Never overwrite explicit research assumptions.
        if any(
            key in assumptions
            for key in MILESTONE_KEYS
        ):
            continue

        profile = _load_milestone_profile(root, symbol)

        operating_scenario = _build_operating_scenario(
            company,
            snapshot,
            profile,
            root=root,
        )

        if operating_scenario is None:
            continue

        derived = _derive_milestone_assumptions(
            snapshot,
            milestone_peer_ps.get(company_id),
            profile=profile,
            operating_scenario=operating_scenario,
        )

        if derived is None:
            continue

        assumptions.update(derived)

        company["operating_scenario"] = dict(
            operating_scenario
        )

        roles.update({
            key: "policy_derived"
            for key in MILESTONE_KEYS
        })

        company["evidence_ids"] = sorted(
            set(company.get("evidence_ids") or [])
            | set(
                operating_scenario.get("evidence_ids") or []
            )
            | {
                f"milestone-policy:v2.1:{symbol}:"
                "commercialization-scenario"
            }
        )

        milestone_count += 1

    return {
        "schema_version": "valuation-multiple-policy.v031v.6",
        "version": "V031V.6",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": benchmark_path,
        "policy": {
            "minimum_confidence": minimum_confidence,
            "primary": "subject_market_multiple_roll_forward_with_pe_ps_fundamental_normalization",
            "fallback": "historical_then_classified_peer_median",
            "analyst_target_as_multiple_source": "forbidden",
            "current_spot_multiple_as_target": "allowed_with_alpha_0_5_fundamental_normalization_for_pe_ps",
            "own_current_spot_multiple_as_target": "allowed_but_marked_market_anchored_and_excluded_from_independent_aggregation",
            "peer_current_multiple_policy": "exclude_subject_company_and_require_at_least_three_peers",
            "peg_policy": "independent_classified_peer_profile_median",
            "milestone_policy": "verified_research_or_policy_derived_scenario.v2.1",
            "normalized_models": ["forward_pe", "forward_ps"],
            "normalization_alpha": 0.5,
            "market_price_source": market_path,
        },
        "companies": sorted(companies.values(), key=lambda row: row["company_id"]),
        "summary": {
            "company_count": len(companies),
            "assumption_count": sum(len(row["assumptions"]) for row in companies.values()),
            "market_roll_forward_company_count": market_roll_forward_count,
            "normalized_forward_pe_company_count": normalized_pe_count,
            "normalized_forward_ps_company_count": normalized_ps_count,
            "rejected_count": len(rejected),
            "milestone_policy_company_count": milestone_count,
            "ai_peer_policy": peer_summary,
        },
        "diagnostics": {"rejected": rejected},
    }


def write_multiple_policy(report: Mapping[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report["companies"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")