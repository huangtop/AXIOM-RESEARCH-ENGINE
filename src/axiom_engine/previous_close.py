from __future__ import annotations

import json
import re
import time as time_module
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

YAHOO_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    "?interval=1d&range=1mo&events=history%2Csplits"
)


class PreviousCloseError(RuntimeError):
    """Base error for completed-session close resolution."""


class PreviousCloseResponseError(PreviousCloseError):
    """Raised when a provider returns unusable history data."""


@dataclass(frozen=True, slots=True)
class DailyClose:
    symbol: str
    session_date: date
    close: Decimal
    currency: str | None
    exchange_timezone: str | None
    provider: str = "yahoo_finance"
    previous_session_date: date | None = None
    previous_close_comparable: Decimal | None = None
    change_pct: Decimal | None = None
    quality_status: str = "legacy"
    split_factor: Decimal | None = None
    split_effective_date: date | None = None

    def __post_init__(self) -> None:
        normalized = self.symbol.strip().upper()
        if not normalized:
            raise ValueError("symbol cannot be empty")
        object.__setattr__(self, "symbol", normalized)
        if self.close <= 0:
            raise ValueError("close must be positive")

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["session_date"] = self.session_date.isoformat()
        payload["close"] = str(self.close)
        payload["previous_session_date"] = (
            self.previous_session_date.isoformat()
            if self.previous_session_date else None
        )
        payload["split_effective_date"] = (
            self.split_effective_date.isoformat()
            if self.split_effective_date else None
        )
        for key in (
            "previous_close_comparable",
            "change_pct",
            "split_factor",
        ):
            value = payload[key]
            payload[key] = str(value) if value is not None else None
        return payload


class DailyCloseProvider(Protocol):
    def previous_close(self, symbol: str, *, as_of: datetime | None = None) -> DailyClose: ...


class YahooPreviousCloseAdapter:
    """Resolve the last completed Yahoo daily bar, never an intraday quote."""

    def __init__(
        self,
        *,
        opener: Callable[..., object] | None = None,
        timeout_seconds: float = 15.0,
        user_agent: str = "AXIOM-Research-Engine/0.7",
        max_attempts: int = 3,
        backoff_seconds: float = 0.5,
        sleep: Callable[[float], None] = time_module.sleep,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_attempts < 1 or backoff_seconds < 0:
            raise ValueError("retry configuration is invalid")
        self._opener = opener or urllib.request.urlopen
        self._timeout_seconds = timeout_seconds
        self._user_agent = user_agent
        self._max_attempts = max_attempts
        self._backoff_seconds = backoff_seconds
        self._sleep = sleep

    def previous_close(self, symbol: str, *, as_of: datetime | None = None) -> DailyClose:
        normalized = symbol.strip().upper()
        if not normalized:
            raise ValueError("symbol cannot be empty")
        provider_symbol = normalized.replace(".", "-") if re.search(r"\.[A-Z]$", normalized) else normalized
        encoded = urllib.parse.quote(provider_symbol, safe="")
        request = urllib.request.Request(
            YAHOO_CHART_URL.format(symbol=encoded),
            headers={"User-Agent": self._user_agent, "Accept": "application/json"},
        )
        payload = None
        last_error: BaseException | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                with self._opener(request, timeout=self._timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8-sig"))
                break
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in {429, 500, 502, 503, 504}:
                    raise PreviousCloseError(f"Yahoo history request failed: HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PreviousCloseResponseError("Yahoo history response is not valid JSON") from exc
            if attempt < self._max_attempts and self._backoff_seconds:
                self._sleep(self._backoff_seconds * (2 ** (attempt - 1)))
        if payload is None:
            detail = f"HTTP {last_error.code}" if isinstance(last_error, urllib.error.HTTPError) else type(last_error).__name__
            raise PreviousCloseError(f"Yahoo history request failed after {self._max_attempts} attempts: {detail}") from last_error
        if not isinstance(payload, Mapping):
            raise PreviousCloseResponseError("Yahoo history response must be an object")
        return _parse_yahoo_close(payload, normalized, as_of=as_of)


def _parse_yahoo_close(
    payload: Mapping[str, Any], symbol: str, *, as_of: datetime | None
) -> DailyClose:
    chart = payload.get("chart")
    if not isinstance(chart, Mapping) or chart.get("error"):
        raise PreviousCloseResponseError("Yahoo chart response contains an error")
    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], Mapping):
        raise PreviousCloseResponseError("Yahoo chart response has no result")
    result = results[0]
    timestamps = result.get("timestamp")
    indicators = result.get("indicators")
    quote = indicators.get("quote") if isinstance(indicators, Mapping) else None
    closes = (
        quote[0].get("close")
        if isinstance(quote, list) and quote and isinstance(quote[0], Mapping)
        else None
    )
    if not isinstance(timestamps, list) or not isinstance(closes, list):
        raise PreviousCloseResponseError("Yahoo chart response is missing daily closes")

    cutoff = as_of or datetime.now(tz=timezone.utc)
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")

    meta = result.get("meta") if isinstance(result.get("meta"), Mapping) else {}
    timezone_name = _text(meta.get("exchangeTimezoneName"))
    exchange_tz = _exchange_zone(timezone_name)
    local_cutoff = cutoff.astimezone(exchange_tz)

    candidates: list[tuple[date, int, Decimal]] = []
    for raw_ts, raw_close in zip(timestamps, closes, strict=False):
        if not isinstance(raw_ts, (int, float)) or raw_close is None:
            continue
        bar_time = datetime.fromtimestamp(raw_ts, tz=timezone.utc).astimezone(exchange_tz)
        session_date = bar_time.date()
        if _regular_session_close(session_date, exchange_tz, meta) > local_cutoff:
            continue
        try:
            close = Decimal(str(raw_close))
        except (InvalidOperation, ValueError):
            continue
        if close.is_finite() and close > 0:
            candidates.append((session_date, int(raw_ts), close))
    # Yahoo may publish a completed daily bar with close=None
    # while retaining the regular-session closing price in metadata.
    if timestamps and closes:
        latest_index = len(timestamps) - 1
        latest_ts = timestamps[latest_index]
        latest_close = (
            closes[latest_index]
            if latest_index < len(closes)
            else None
        )

        if isinstance(latest_ts, (int, float)) and latest_close is None:
            latest_bar_time = datetime.fromtimestamp(
                latest_ts, tz=timezone.utc
            ).astimezone(exchange_tz)
            latest_day = latest_bar_time.date()

            market_ts = meta.get("regularMarketTime")
            market_price = meta.get("regularMarketPrice")

            if (
                isinstance(market_ts, (int, float))
                and market_price is not None
            ):
                market_time = datetime.fromtimestamp(
                    market_ts, tz=timezone.utc
                ).astimezone(exchange_tz)

                try:
                    fallback_price = Decimal(str(market_price))
                except (InvalidOperation, ValueError):
                    fallback_price = Decimal("0")

                if (
                    fallback_price.is_finite()
                    and fallback_price > 0
                    and market_time.date() == latest_day
                    and market_time.hour >= 16
                    and market_time <= local_cutoff
                    and _regular_session_close(
                        latest_day, exchange_tz, meta
                    ) <= local_cutoff
                ):
                    candidates.append(
                        (latest_day, int(latest_ts), fallback_price)
                    )
    
    if not candidates:
        raise PreviousCloseResponseError("Yahoo chart response has no completed positive close")
    session_date, _timestamp, close = max(candidates, key=lambda item: (item[0], item[1]))
    earlier = [
        item for item in candidates
        if item[0] < session_date
    ]

    previous_date = None
    comparable_close = None
    change_pct = None
    quality_status = "missing_previous"

    if earlier:
        previous_date, _, comparable_close = max(
            earlier, key=lambda item: (item[0], item[1])
        )
        change_pct = (
            (close / comparable_close - Decimal("1"))
            * Decimal("100")
        ).quantize(Decimal("0.0001"))

        quality_status = (
            "review_required"
            if abs(change_pct) >= Decimal("30")
            else "provider_comparable"
        )

    split_factor = None
    split_effective_date = None

    events = result.get("events")
    splits = (
        events.get("splits")
        if isinstance(events, Mapping) else None
    )

    if previous_date and isinstance(splits, Mapping):
        valid_splits = []

        for event in splits.values():
            if not isinstance(event, Mapping):
                continue

            try:
                event_date = datetime.fromtimestamp(
                    int(event["date"]),
                    tz=timezone.utc,
                ).astimezone(exchange_tz).date()

                numerator = Decimal(str(event["numerator"]))
                denominator = Decimal(str(event["denominator"]))

                if (
                    numerator.is_finite()
                    and denominator.is_finite()
                    and numerator > 0
                    and denominator > 0
                    and numerator != denominator
                    and previous_date < event_date <= session_date
                ):
                    valid_splits.append(
                        (event_date, numerator / denominator)
                    )

            except (
                KeyError, TypeError, ValueError,
                InvalidOperation, OverflowError, OSError
            ):
                continue

        if valid_splits:
            split_factor = Decimal("1")

            for event_date, factor in sorted(valid_splits):
                split_factor *= factor
                split_effective_date = event_date

    return DailyClose(
        symbol=symbol,
        split_factor=split_factor,
        split_effective_date=split_effective_date,
        previous_session_date=previous_date,
        previous_close_comparable=comparable_close,
        change_pct=change_pct,
        quality_status=quality_status,
        session_date=session_date,
        close=close,
        currency=_text(meta.get("currency")),
        exchange_timezone=timezone_name,
    )


def _exchange_zone(timezone_name: str | None):
    if not timezone_name:
        return timezone.utc
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def _regular_session_close(session_date: date, exchange_tz, meta: Mapping[str, Any]) -> datetime:
    current = meta.get("currentTradingPeriod")
    regular = current.get("regular") if isinstance(current, Mapping) else None
    end = regular.get("end") if isinstance(regular, Mapping) else None
    if isinstance(end, (int, float)):
        provider_close = datetime.fromtimestamp(end, tz=timezone.utc).astimezone(exchange_tz)
        if provider_close.date() == session_date:
            return provider_close
    # Yahoo daily bars are timestamped near session open. A bar is not a
    # completed close merely because its timestamp is earlier than `as_of`.
    return datetime.combine(session_date, time(hour=16), tzinfo=exchange_tz)


def _text(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None
