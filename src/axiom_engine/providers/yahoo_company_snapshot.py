from __future__ import annotations

import json
import math
import os
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable, Mapping, Protocol


class YahooCompanySnapshotError(RuntimeError):
    pass


class CompanyInfoFetcher(Protocol):
    def company_info(self, symbol: str) -> Mapping[str, object]: ...


@dataclass(frozen=True, slots=True)
class YahooCompanySnapshot:
    symbol: str
    provider: str
    fetched_at: str
    last_refresh: str
    confidence: str
    company_name: str | None
    business_summary: str | None
    summary: str | None
    sector: str | None
    industry: str | None
    country: str | None
    website: str | None
    currency: str | None
    exchange: str | None
    quote_type: str | None
    employees: int | None
    market_cap: str | None
    enterprise_value: str | None
    shares_outstanding: str | None
    revenue_ttm: str | None
    gross_profit_ttm: str | None
    ebitda_ttm: str | None
    net_income_ttm: str | None
    operating_cash_flow_ttm: str | None
    free_cash_flow_ttm: str | None
    total_cash: str | None
    total_debt: str | None
    trailing_eps: str | None
    forward_eps: str | None
    forward_eps_growth: str | None
    normalized_peg_growth: str | None
    normalized_peg_growth_basis: str | None
    normalized_peg_growth_source_field: str | None
    forward_revenue: str | None
    trailing_pe: str | None
    forward_pe: str | None
    price_to_book: str | None
    enterprise_to_revenue: str | None
    enterprise_to_ebitda: str | None
    beta: str | None
    analyst_target_mean: str | None
    analyst_count: int | None
    previous_close: str | None
    estimate_metadata: dict[str, object] | None = None
    annual_estimates: dict[str, object] | None = None
    current_fiscal_year: int | None = None
    split_event: dict[str, object] | None = None
    listing_date: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class YahooCompanyRefreshReport:
    requested: int
    fetched: int
    succeeded: int
    skipped_cached_before_request: int
    failed: int
    failures: dict[str, str]
    cache_ttl_days: int
    output_path: str
    symbol_cache_root: str
    diagnostic_path: str
    error_log_path: str

    @property
    def success_rate(self) -> float:
        return 1.0 if self.fetched == 0 else self.succeeded / self.fetched

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["success_rate"] = round(self.success_rate, 6)
        return payload


class YFinanceCompanyInfoFetcher:
    """Collect Yahoo endpoints independently so one unavailable endpoint is non-fatal."""

    # Corporate actions must not wait for the 30-day fundamentals TTL.
    max_cache_age_days = 1

    def company_info(self, symbol: str) -> Mapping[str, object]:
        try:
            import yfinance as yf
        except ImportError as exc:
            raise YahooCompanySnapshotError(
                "yfinance is required for live Yahoo company snapshots; install with: pip install yfinance"
            ) from exc

        provider_symbol = symbol.replace(".", "-") if re.fullmatch(r"[A-Z]+\.[A-Z]", symbol) else symbol
        ticker = yf.Ticker(provider_symbol)
        payload: dict[str, object] = {}
        endpoint_errors: dict[str, str] = {}

        info = self._mapping_endpoint(ticker, "info", endpoint_errors)
        if not info:
            info = self._call_mapping_endpoint(ticker, "get_info", endpoint_errors)
        payload.update(info)

        fast_info = self._mapping_endpoint(ticker, "fast_info", endpoint_errors)
        payload["__fast_info__"] = fast_info
        payload["__calendar__"] = {}
        payload["__earnings_estimate__"] = self._dataframe_records(ticker, "earnings_estimate", endpoint_errors)
        payload["__revenue_estimate__"] = self._dataframe_records(ticker, "revenue_estimate", endpoint_errors)
        payload["__growth_estimates__"] = self._dataframe_records(
            ticker,
            "growth_estimates",
            endpoint_errors,
        )
        payload["__financials__"] = {}
        payload["__endpoint_errors__"] = endpoint_errors

        if not payload or not any(key for key in payload if not key.startswith("__")):
            if not fast_info and not payload.get("__financials__"):
                details = "; ".join(f"{key}={value}" for key, value in endpoint_errors.items())
                raise YahooCompanySnapshotError(f"Yahoo returned no usable company information for {symbol}: {details}")
        return payload

    @staticmethod
    def _mapping_endpoint(ticker: object, name: str, errors: dict[str, str]) -> dict[str, object]:
        try:
            value = getattr(ticker, name)
            return _as_mapping(value)
        except Exception as exc:  # yfinance exposes multiple provider/library exceptions
            errors[name] = f"{type(exc).__name__}: {exc}"
            return {}

    @staticmethod
    def _call_mapping_endpoint(ticker: object, name: str, errors: dict[str, str]) -> dict[str, object]:
        try:
            value = getattr(ticker, name)()
            return _as_mapping(value)
        except Exception as exc:
            errors[name] = f"{type(exc).__name__}: {exc}"
            return {}

    @staticmethod
    def _dataframe_records(ticker: object, name: str, errors: dict[str, str]) -> object:
        try:
            value = getattr(ticker, name)
            if value is None:
                return []
            if hasattr(value, "to_dict"):
                try:
                    return value.to_dict(orient="index")
                except TypeError:
                    return value.to_dict()
            return json_safe(value)
        except Exception as exc:
            errors[name] = f"{type(exc).__name__}: {exc}"
            return []


class YahooCompanySnapshotCache:
    def __init__(
        self,
        symbol_cache_root: Path,
        *,
        canonical_output_path: Path,
        ttl_days: int = 30,
        diagnostic_path: Path | None = None,
        error_log_path: Path | None = None,
    ) -> None:
        if ttl_days < 1:
            raise ValueError("ttl_days must be positive")
        self.symbol_cache_root = Path(symbol_cache_root)
        self.canonical_output_path = Path(canonical_output_path)
        self.ttl_days = ttl_days
        provider_root = self.symbol_cache_root.parent
        self.diagnostic_path = Path(diagnostic_path or provider_root / "provider_diagnostic.json")
        self.error_log_path = Path(error_log_path or provider_root / "provider_errors.log")

    def is_fresh(self, symbol: str, *, now: datetime) -> bool:
        payload = self.read_symbol(symbol)
        if not payload:
            return False
        annual = payload.get("annual_estimates")
        if not isinstance(annual, Mapping) or not all(
            isinstance(annual.get(basis), Mapping)
            for basis in ("CURRENT_FY", "NEXT_FY")
        ):
            return False
        if not isinstance(payload.get("current_fiscal_year"), int):
            return False

        # Cache freshness includes the provider schema contract, not only TTL.
        # A migrated snapshot may legitimately have no Yahoo +1y growth value;
        # key presence distinguishes that case from a legacy pre-migration cache.
        if "normalized_peg_growth" not in payload:
            return False
        if "normalized_peg_growth_basis" not in payload:
            return False
        fetched_at = payload.get("fetched_at") or payload.get("last_refresh")
        if not isinstance(fetched_at, str):
            return False
        try:
            fetched = datetime.fromisoformat(fetched_at)
        except ValueError:
            return False
        if fetched.tzinfo is None or fetched.utcoffset() is None:
            return False
        return now - fetched <= timedelta(days=self.ttl_days)

    def read_symbol(self, symbol: str) -> dict[str, object]:
        path = self.symbol_path(symbol)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            # Per-symbol provider caches are intentionally ignored by git. On a
            # fresh Actions runner, use the committed canonical snapshot as the
            # durable TTL checkpoint instead of refetching every core company.
            try:
                canonical = json.loads(self.canonical_output_path.read_text(encoding="utf-8"))
                symbols = canonical.get("symbols") if isinstance(canonical, Mapping) else None
                payload = symbols.get(str(symbol).strip().upper()) if isinstance(symbols, Mapping) else None
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                return {}
        return dict(payload) if isinstance(payload, Mapping) else {}

    def write_symbol(self, snapshot: YahooCompanySnapshot) -> None:
        self._atomic_json_write(self.symbol_path(snapshot.symbol), snapshot.to_dict())

    def write_diagnostics(self, diagnostics: Mapping[str, object]) -> None:
        existing: dict[str, object] = {}
        try:
            loaded = json.loads(self.diagnostic_path.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                existing.update(loaded)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass
        existing.update(diagnostics)
        self._atomic_json_write(self.diagnostic_path, dict(sorted(existing.items())))

    def append_error(self, symbol: str, exc: BaseException, *, occurred_at: datetime) -> None:
        self.error_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.error_log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{occurred_at.isoformat()}] {symbol}\n{type(exc).__name__}: {exc}\n\n")

    def rebuild_canonical_output(
        self,
        *,
        generated_at: datetime,
        symbols: Iterable[str] | None = None,
    ) -> int:
        canonical_symbols: dict[str, dict[str, object]] = {}

        try:
            existing = json.loads(
                self.canonical_output_path.read_text(encoding="utf-8")
            )
            if isinstance(existing, Mapping) and isinstance(
                existing.get("symbols"), Mapping
            ):
                canonical_symbols.update(
                    {
                        str(key): dict(value)
                        for key, value in existing["symbols"].items()
                        if isinstance(value, Mapping)
                    }
                )
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass

        # Only publish explicitly selected symbols. A targeted refresh must not
        # promote unrelated per-symbol cache entries into the canonical dataset.
        selected = (
            sorted(
                {
                    str(symbol).strip().upper()
                    for symbol in symbols
                    if str(symbol).strip()
                }
            )
            if symbols is not None
            else None
        )

        if selected is None:
            paths = (
                sorted(self.symbol_cache_root.glob("*.json"))
                if self.symbol_cache_root.exists()
                else []
            )
        else:
            paths = [self.symbol_path(symbol) for symbol in selected]

        for path in paths:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                continue

            if isinstance(payload, Mapping) and payload.get("symbol"):
                canonical_symbols[str(payload["symbol"])] = dict(payload)

        self._atomic_json_write(
            self.canonical_output_path,
            {
                "schema_version": "yahoo-company-snapshot.v031.0",
                "version": "V031.0",
                "provider": "yahoo_finance",
                "generated_at": generated_at.isoformat(),
                "cache_ttl_days": self.ttl_days,
                "symbols": dict(sorted(canonical_symbols.items())),
            },
        )
        return len(canonical_symbols)

    def symbol_path(self, symbol: str) -> Path:
        safe = symbol.strip().upper().replace("/", "_")
        return self.symbol_cache_root / f"{safe}.json"

    @staticmethod
    def _atomic_json_write(path: Path, payload: Mapping[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(json_safe(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)


def refresh_yahoo_company_snapshots(
    symbols: Iterable[str],
    *,
    fetcher: CompanyInfoFetcher,
    cache: YahooCompanySnapshotCache,
    now: datetime | None = None,
    request_delay_seconds: float = 0.0,
    force: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    rate_limit_retries: int = 0,
    rate_limit_backoff_seconds: float = 30.0,
    rate_limit_circuit_breaker: int = 5,
    max_fetch: int | None = None,
) -> YahooCompanyRefreshReport:
    if request_delay_seconds < 0:
        raise ValueError("request_delay_seconds cannot be negative")
    current = now or datetime.now(tz=timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    normalized = sorted({str(item).strip().upper() for item in symbols if str(item).strip()})
    pending: list[str] = []
    skipped = 0
    for symbol in normalized:
        fresh = cache.is_fresh(symbol, now=current)
        max_age = getattr(fetcher, "max_cache_age_days", None)
        if fresh and max_age is not None:
            cached = cache.read_symbol(symbol)
            fetched = datetime.fromisoformat(str(cached.get("fetched_at") or cached["last_refresh"]))
            fresh = (
                "split_event" in cached
                and "listing_date" in cached
                and current - fetched < timedelta(days=max_age)
            )
        if not force and fresh:
            skipped += 1
        else:
            pending.append(symbol)
    if max_fetch is not None:
        if max_fetch < 1:
            raise ValueError("max_fetch must be positive")
        pending = pending[:max_fetch]

    successes = 0
    successful_symbols: list[str] = []
    failures: dict[str, str] = {}
    diagnostics: dict[str, object] = {}
    consecutive_rate_limits = 0
    for index, symbol in enumerate(pending):
        for attempt in range(rate_limit_retries + 1):
            try:
                info = fetcher.company_info(symbol)
                snapshot, diagnostic = snapshot_and_diagnostic_from_info(symbol, info, fetched_at=current)
                cache.write_symbol(snapshot)
                diagnostics[symbol] = diagnostic
                successes += 1
                successful_symbols.append(symbol)
                consecutive_rate_limits = 0
                break
            except Exception as exc:  # preserve batch progress and record the real exception type
                rate_limited = "rate limit" in str(exc).lower() or "too many requests" in str(exc).lower()
                if rate_limited and attempt < rate_limit_retries:
                    sleep(rate_limit_backoff_seconds * (attempt + 1))
                    continue
                failures[symbol] = f"{type(exc).__name__}: {exc}"
                diagnostics[symbol] = {"company": "failed", "error": failures[symbol]}
                cache.append_error(symbol, exc, occurred_at=current)
                consecutive_rate_limits = consecutive_rate_limits + 1 if rate_limited else 0
                break
        if rate_limit_circuit_breaker and consecutive_rate_limits >= rate_limit_circuit_breaker:
            diagnostics["__batch__"] = {"state": "rate_limit_circuit_open", "consecutive_rate_limits": consecutive_rate_limits, "resume_policy": "rerun_cache_first_after_cooldown"}
            break
        if request_delay_seconds and index < len(pending) - 1:
            sleep(request_delay_seconds)

    cache.write_diagnostics(diagnostics)
    cache.rebuild_canonical_output(
        generated_at=current,
        symbols=successful_symbols,
    )
    return YahooCompanyRefreshReport(
        requested=skipped + len(pending),
        fetched=len(pending),
        succeeded=successes,
        skipped_cached_before_request=skipped,
        failed=len(failures),
        failures=failures,
        cache_ttl_days=cache.ttl_days,
        output_path=str(cache.canonical_output_path),
        symbol_cache_root=str(cache.symbol_cache_root),
        diagnostic_path=str(cache.diagnostic_path),
        error_log_path=str(cache.error_log_path),
    )


def snapshot_from_info(symbol: str, info: Mapping[str, object], *, fetched_at: datetime) -> YahooCompanySnapshot:
    snapshot, _ = snapshot_and_diagnostic_from_info(symbol, info, fetched_at=fetched_at)
    return snapshot


def snapshot_and_diagnostic_from_info(
    symbol: str, info: Mapping[str, object], *, fetched_at: datetime
) -> tuple[YahooCompanySnapshot, dict[str, object]]:
    if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must be timezone-aware")
    normalized = symbol.strip().upper()
    if not normalized:
        raise ValueError("symbol cannot be empty")

    fast = _as_mapping(info.get("__fast_info__"))
    calendar = _as_mapping(info.get("__calendar__"))
    earnings = info.get("__earnings_estimate__")
    revenue_estimate = info.get("__revenue_estimate__")
    growth_estimates = info.get("__growth_estimates__")
    financials = info.get("__financials__")

    values: dict[str, object] = {}
    sources: dict[str, str] = {}
    selected_sources: dict[str, str] = {}

    def resolve(field: str, candidates: list[tuple[str, object]], converter: Callable[[object], object | None]) -> object | None:
        for index, (source, candidate) in enumerate(candidates):
            value = converter(candidate)
            if value is not None:
                values[field] = value
                sources[field] = "ok" if index == 0 else "fallback"
                selected_sources[field] = source
                return value
        values[field] = None
        sources[field] = "missing"
        return None

    company_name = resolve("company_name", [("info.longName", info.get("longName")), ("info.shortName", info.get("shortName")), ("fast_info.longName", fast.get("longName"))], _text)
    summary = resolve("summary", [("info.longBusinessSummary", info.get("longBusinessSummary")), ("info.description", info.get("description"))], _text)
    market_cap = resolve("market_cap", [("info.marketCap", info.get("marketCap")), ("fast_info.marketCap", fast.get("marketCap") or fast.get("market_cap"))], _decimal_text)
    previous_close = _first_decimal(info.get("previousClose"), fast.get("previousClose"), fast.get("previous_close"))
    implied_shares = _divide_decimal(market_cap, previous_close)
    shares = resolve("shares", [("info.sharesOutstanding", info.get("sharesOutstanding")), ("info.impliedSharesOutstanding", info.get("impliedSharesOutstanding")), ("market_cap/previous_close", implied_shares)], _decimal_text)
    eps_estimate_value, eps_estimate_row = _estimate_value_with_row(earnings, ("avg", "Average"))
    growth_estimate_value = _row_metric(earnings, ("+1y", "nextYear", "Next Year"), ("growth", "Growth"))
    growth_estimate_row = "+1y" if growth_estimate_value is not None else None
    if growth_estimate_value is None:
        growth_estimate_value, growth_estimate_row = _estimate_value_with_row(earnings, ("growth", "Growth"))
    revenue_estimate_value, revenue_estimate_row = _estimate_value_with_row(revenue_estimate, ("avg", "Average"))
    forward_eps = resolve("forward_eps", [
        (f"earnings_estimate.{eps_estimate_row}.avg" if eps_estimate_row else "earnings_estimate.unknown.avg", eps_estimate_value),
        ("info.forwardEps", info.get("forwardEps")),
    ], _decimal_text)
    forward_eps_growth = resolve("forward_eps_growth", [
        (f"earnings_estimate.{growth_estimate_row}.growth" if growth_estimate_row else "earnings_estimate.unknown.growth", growth_estimate_value),
        ("info.earningsGrowth", info.get("earningsGrowth")),
    ], _decimal_text)

    (
        normalized_peg_growth_value,
        normalized_peg_growth_row,
        normalized_peg_growth_metric,
    ) = _row_metric_with_source(
        growth_estimates,
        ("+1y", "nextYear", "Next Year"),
        ("stockTrend", "stock", "Stock"),
    )

    normalized_peg_growth = _decimal_text(normalized_peg_growth_value)

    normalized_peg_growth_basis = (
        "YAHOO_GROWTH_ESTIMATES_PLUS_1Y"
        if normalized_peg_growth is not None
        else None
    )

    normalized_peg_growth_source_field = (
        f"growth_estimates.{normalized_peg_growth_row}.{normalized_peg_growth_metric}"
        if normalized_peg_growth is not None
        and normalized_peg_growth_row is not None
        and normalized_peg_growth_metric is not None
        else None
    )
    revenue_ttm = resolve("revenue_ttm", [("info.totalRevenue", info.get("totalRevenue")), ("financials.Total Revenue", _financial_value(financials, ("Total Revenue", "TotalRevenue")))], _decimal_text)
    forward_revenue = resolve("forward_revenue", [
        (f"revenue_estimate.{revenue_estimate_row}.avg" if revenue_estimate_row else "revenue_estimate.unknown.avg", revenue_estimate_value),
        ("calendar.revenueAverage", calendar.get("revenueAverage")),
    ], _positive_decimal_text)

    essential = (company_name, market_cap, shares, revenue_ttm, forward_eps)
    present = sum(value is not None for value in essential)
    confidence = "high" if present >= 4 else "medium" if present >= 2 else "low"

    snapshot = YahooCompanySnapshot(
        symbol=normalized,
        provider="yahoo_finance",
        fetched_at=fetched_at.isoformat(),
        last_refresh=fetched_at.isoformat(),
        confidence=confidence,
        company_name=company_name,
        business_summary=summary,
        summary=summary,
        sector=_text(info.get("sector")),
        industry=_text(info.get("industry")),
        country=_text(info.get("country")),
        website=_text(info.get("website")),
        currency=_text(info.get("financialCurrency") or info.get("currency") or fast.get("currency")),
        exchange=_text(info.get("fullExchangeName") or info.get("exchange") or fast.get("exchange")),
        quote_type=_text(info.get("quoteType") or fast.get("quoteType")),
        employees=_integer(info.get("fullTimeEmployees")),
        market_cap=market_cap,
        enterprise_value=_decimal_text(info.get("enterpriseValue")),
        shares_outstanding=shares,
        revenue_ttm=revenue_ttm,
        gross_profit_ttm=_decimal_text(info.get("grossProfits")),
        ebitda_ttm=_decimal_text(info.get("ebitda")),
        net_income_ttm=_decimal_text(info.get("netIncomeToCommon")),
        operating_cash_flow_ttm=_decimal_text(info.get("operatingCashflow")),
        free_cash_flow_ttm=_decimal_text(info.get("freeCashflow")),
        total_cash=_decimal_text(info.get("totalCash")),
        total_debt=_decimal_text(info.get("totalDebt")),
        trailing_eps=_decimal_text(info.get("trailingEps")),
        forward_eps=forward_eps,
        forward_eps_growth=forward_eps_growth,
        normalized_peg_growth=normalized_peg_growth,
        normalized_peg_growth_basis=normalized_peg_growth_basis,
        normalized_peg_growth_source_field=normalized_peg_growth_source_field,
        forward_revenue=forward_revenue,
        trailing_pe=_decimal_text(info.get("trailingPE")),
        forward_pe=_decimal_text(info.get("forwardPE")),
        price_to_book=_decimal_text(info.get("priceToBook")),
        enterprise_to_revenue=_decimal_text(info.get("enterpriseToRevenue")),
        enterprise_to_ebitda=_decimal_text(info.get("enterpriseToEbitda")),
        beta=_decimal_text(info.get("beta")),
        analyst_target_mean=_decimal_text(info.get("targetMeanPrice")),
        analyst_count=_integer(info.get("numberOfAnalystOpinions")),
        previous_close=_decimal_text(previous_close),
        estimate_metadata=_build_estimate_metadata(selected_sources),
        annual_estimates=_build_annual_estimates(earnings, revenue_estimate),
        split_event=_split_event(info, fetched_at),
        listing_date=_listing_date(info, fetched_at),
        current_fiscal_year=(
            _fiscal_year(info.get("nextFiscalYearEnd"))
            or _fiscal_year(calendar.get("nextFiscalYearEnd"))
            or fetched_at.year
        ),
    )
    diagnostic: dict[str, object] = {
        "company_name": sources["company_name"],
        "market_cap": sources["market_cap"],
        "shares": sources["shares"],
        "forward_eps": sources["forward_eps"],
        "forward_eps_growth": sources["forward_eps_growth"],
        "forward_revenue": sources["forward_revenue"],
        "revenue_ttm": sources["revenue_ttm"],
        "summary": sources["summary"],
        "confidence": confidence,
        "split_event": snapshot.split_event,
        "listing_date": snapshot.listing_date,
    }
    endpoint_errors = info.get("__endpoint_errors__")
    if isinstance(endpoint_errors, Mapping) and endpoint_errors:
        diagnostic["endpoint_errors"] = json_safe(endpoint_errors)
    return snapshot, diagnostic


def json_safe(value: object) -> object:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return None if not math.isfinite(value) else value
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item) for item in value]
    if hasattr(value, "item"):
        try:
            return json_safe(value.item())
        except (TypeError, ValueError):
            pass
    if hasattr(value, "to_pydatetime"):
        try:
            return value.to_pydatetime().isoformat()
        except (TypeError, ValueError, AttributeError):
            pass
    return str(value)


def _as_mapping(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    if hasattr(value, "items"):
        try:
            return {str(key): item for key, item in value.items()}
        except Exception:
            return {}
    return {}


def _estimate_value_with_row(payload: object, keys: tuple[str, ...]) -> tuple[object, str | None]:
    if not isinstance(payload, Mapping):
        return None, None
    preferred_rows = ("+1y", "nextYear", "Next Year", "0y", "current", "Current Year")
    for row_name in preferred_rows:
        row = payload.get(row_name)
        if isinstance(row, Mapping):
            for key in keys:
                if row.get(key) is not None:
                    return row[key], row_name
    return None, None


def _row_metric(payload: object, row_names: tuple[str, ...], keys: tuple[str, ...]) -> object:
    if not isinstance(payload, Mapping):
        return None
    for row_name in row_names:
        row = payload.get(row_name)
        if isinstance(row, Mapping):
            for key in keys:
                if row.get(key) is not None:
                    return row[key]
    return None


def _row_metric_with_source(
    payload: object,
    row_names: tuple[str, ...],
    keys: tuple[str, ...],
) -> tuple[object, str | None, str | None]:
    if not isinstance(payload, Mapping):
        return None, None, None

    for row_name in row_names:
        row = payload.get(row_name)
        if isinstance(row, Mapping):
            for key in keys:
                if row.get(key) is not None:
                    return row[key], row_name, key

    return None, None, None



def _derive_eps_growth(
    from_eps: str | None,
    to_eps: str | None,
) -> str | None:
    """Derive horizon-matched EPS growth from adjacent consensus EPS values."""
    if from_eps is None or to_eps is None:
        return None

    try:
        start = Decimal(from_eps)
        end = Decimal(to_eps)
    except (ValueError, TypeError):
        return None

    if start <= 0:
        return None

    growth = (end / start) - Decimal("1")
    return format(growth, "f")


def _build_annual_estimates(earnings: object, revenue: object) -> dict[str, object]:
    current_rows = ("0y", "current", "Current Year")
    next_rows = ("+1y", "nextYear", "Next Year")
    following_rows = ("+2y", "followingYear", "Following Year")

    current_eps = _decimal_text(
        _row_metric(earnings, current_rows, ("avg", "Average"))
    )
    next_eps = _decimal_text(
        _row_metric(earnings, next_rows, ("avg", "Average"))
    )
    following_eps = _decimal_text(
        _row_metric(earnings, following_rows, ("avg", "Average"))
    )

    # Preserve Yahoo/yfinance row-level growth as provider-reported data only.
    # Its semantics are not assumed to equal the transition between the
    # adjacent annual EPS consensus values.
    current_reported_growth = _decimal_text(
        _row_metric(earnings, current_rows, ("growth", "Growth"))
    )
    next_reported_growth = _decimal_text(
        _row_metric(earnings, next_rows, ("growth", "Growth"))
    )

    # PEG growth is canonical and horizon-matched: derive it directly from
    # adjacent annual EPS consensus estimates rather than trusting the
    # provider's row-level "growth" field.
    current_to_next_growth = _derive_eps_growth(current_eps, next_eps)
    next_to_following_growth = _derive_eps_growth(next_eps, following_eps)

    return {
        "CURRENT_FY": {
            "eps": current_eps,
            "revenue": _positive_decimal_text(
                _row_metric(revenue, current_rows, ("avg", "Average"))
            ),
            "reported_growth": current_reported_growth,
            "peg_growth": current_to_next_growth,
            "growth_basis": (
                "CURRENT_FY_TO_NEXT_FY"
                if current_to_next_growth is not None
                else None
            ),
        },
        "NEXT_FY": {
            "eps": next_eps,
            "revenue": _positive_decimal_text(
                _row_metric(revenue, next_rows, ("avg", "Average"))
            ),
            "reported_growth": next_reported_growth,
            "peg_growth": next_to_following_growth,
            "growth_basis": (
                "NEXT_FY_TO_FOLLOWING_FY"
                if next_to_following_growth is not None
                else None
            ),
        },
    }

def _fiscal_year(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float, Decimal)) or str(value).isdigit():
            return datetime.fromtimestamp(float(value), tz=timezone.utc).year
        return date.fromisoformat(str(value)[:10]).year
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _basis_from_yahoo_source(source: str | None) -> str | None:
    source = str(source or "")
    if any(token in source for token in (".+1y.", ".nextYear.", ".Next Year.")):
        return "NEXT_FY"
    if any(token in source for token in (".0y.", ".current.", ".Current Year.")):
        return "CURRENT_FY"
    if source in {"info.forwardEps", "calendar.revenueAverage"}:
        return "PROVIDER_FORWARD"
    if source == "financials.Total Revenue":
        return "TTM"
    return None


def _build_estimate_metadata(selected_sources: Mapping[str, str]) -> dict[str, object]:
    result: dict[str, object] = {}
    for field in ("forward_eps", "forward_revenue"):
        source = selected_sources.get(field)
        if source:
            result[field] = {
                "source": source,
                "forecast_basis": _basis_from_yahoo_source(source),
                "provenance": source,
            }
    growth_source = selected_sources.get("forward_eps_growth")
    if growth_source:
        result["forward_eps_growth"] = {
            "source": growth_source,
            "growth_from_period": "CURRENT_FY",
            "growth_to_period": "NEXT_FY",
            "growth_kind": "period_transition",
            "provenance": growth_source,
        }
    result["ebitda_ttm"] = {
        "source": "info.ebitda",
        "forecast_basis": "TTM",
        "provenance": "info.ebitda",
    }
    return result


def _estimate_value(payload: object, keys: tuple[str, ...]) -> object:
    if not isinstance(payload, Mapping):
        return None
    preferred_rows = ("+1y", "nextYear", "Next Year", "0y", "current", "Current Year")
    for row_name in preferred_rows:
        row = payload.get(row_name)
        if isinstance(row, Mapping):
            for key in keys:
                if row.get(key) is not None:
                    return row[key]
    for row in payload.values():
        if isinstance(row, Mapping):
            for key in keys:
                if row.get(key) is not None:
                    return row[key]
    return None


def _financial_value(payload: object, names: tuple[str, ...]) -> object:
    if not isinstance(payload, Mapping):
        return None
    for name in names:
        row = payload.get(name)
        if isinstance(row, Mapping):
            for value in row.values():
                if value is not None:
                    return value
        elif row is not None:
            return row
    return None


def _text(value: object) -> str | None:
    if value is None:
        return None
    result = str(value).strip()
    return result or None


def _decimal_text(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        decimal = Decimal(str(value))
        if not decimal.is_finite():
            return None
        return format(decimal, "f")
    except (InvalidOperation, ValueError, TypeError):
        return None


def _positive_decimal_text(value: object) -> str | None:
    text = _decimal_text(value)
    return text if text is not None and Decimal(text) > 0 else None


def _integer(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_decimal(*values: object) -> Decimal | None:
    for value in values:
        text = _decimal_text(value)
        if text is not None:
            return Decimal(text)
    return None


def _divide_decimal(numerator: object, denominator: object) -> Decimal | None:
    numerator_text = _decimal_text(numerator)
    denominator_text = _decimal_text(denominator)
    if numerator_text is None or denominator_text is None:
        return None
    denominator_decimal = Decimal(denominator_text)
    if denominator_decimal == 0:
        return None
    return Decimal(numerator_text) / denominator_decimal


def _split_event(info: Mapping[str, object], fetched_at: datetime) -> dict[str, object] | None:
    """Yahoo's latest split uses new shares : old shares, including reverse splits."""
    try:
        numerator, denominator = str(info.get("lastSplitFactor", "")).split(":")
        factor = Decimal(numerator) / Decimal(denominator)
        effective = datetime.fromtimestamp(int(info["lastSplitDate"]), tz=timezone.utc).date()
        if not factor.is_finite() or factor <= 0 or factor == 1 or effective > fetched_at.date():
            return None
    except (ValueError, TypeError, KeyError, ArithmeticError, OSError, OverflowError):
        return None
    return {"effective_date": effective.isoformat(), "factor": format(factor, "f"),
            "source": "yahoo.info.lastSplitFactor/lastSplitDate"}


def _listing_date(info: Mapping[str, object], fetched_at: datetime) -> str | None:
    try:
        timestamp = info.get("firstTradeDateEpochUtc")
        if timestamp is None:
            milliseconds = int(info["firstTradeDateMilliseconds"])
            timestamp = milliseconds // 1000
        first_trade = datetime.fromtimestamp(
            int(timestamp), tz=timezone.utc
        ).date()
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        return None
    return first_trade.isoformat() if first_trade <= fetched_at.date() else None
