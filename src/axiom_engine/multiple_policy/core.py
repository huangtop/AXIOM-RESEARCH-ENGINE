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

        recalibrated_assumptions = set(company.get("assumptions", {}))
        current_evidence = set(company.get("evidence_ids") or [])
        prior_evidence = set(prior.get("evidence_ids") or [])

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
        "target_forward_ps": (0.05, 1000.0),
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
            key: (
                min(float(value), roll_forward_bounds[key][1])
                if key == "target_forward_ps"
                else float(value)
            )
            for key, value in observed.items()
            if value is not None
            and roll_forward_bounds[key][0] <= float(value)
            and (
                key == "target_forward_ps"
                or float(value) <= roll_forward_bounds[key][1]
            )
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
            "milestone_policy": "requires_separate_verified_event_evidence",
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
            "ai_peer_policy": peer_summary,
        },
        "diagnostics": {"rejected": rejected},
    }


def write_multiple_policy(report: Mapping[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report["companies"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")