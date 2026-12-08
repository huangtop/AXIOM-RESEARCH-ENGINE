"""Daily return quality control for market publication."""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo


PRICE_TOLERANCE = Decimal("0.005")
RETURN_TOLERANCE_PP = Decimal("0.5")

PUBLISHABLE_STATUSES = frozenset({
    "provider_comparable",
    "provider_corroborated",
})


def positive_decimal(value):
    result = Decimal(str(value))

    if not result.is_finite() or result <= 0:
        raise ValueError("Invalid price")

    return result


def review_daily_return(row, info):
    """Compare Chart and Quote data for the same session."""

    result = {
        "symbol": row.symbol,
        "session_date": row.session_date.isoformat(),
        "chart_change_pct": str(row.change_pct),
        "status": "review_required",
    }

    try:
        quote_time = datetime.fromtimestamp(
            int(info["regularMarketTime"]),
            tz=ZoneInfo("America/New_York"),
        )

        result["quote_time"] = quote_time.isoformat()

        if quote_time.date() != row.session_date:
            result["status"] = "quote_date_mismatch"
            return result

        price = positive_decimal(
            info["regularMarketPrice"]
        )

        previous = positive_decimal(
            info["regularMarketPreviousClose"]
        )

        chart_price = positive_decimal(row.close)

        chart_previous = positive_decimal(
            row.previous_close_comparable
        )

        chart_pct = Decimal(str(row.change_pct))

        if not chart_pct.is_finite():
            raise ValueError("Invalid chart return")

        quote_pct = (
            price / previous - Decimal("1")
        ) * Decimal("100")

        close_gap = abs(price / chart_price - 1)
        previous_gap = abs(previous / chart_previous - 1)
        return_gap = abs(chart_pct - quote_pct)

        result.update({
            "quote_close": str(price),
            "quote_previous_close": str(previous),
            "quote_change_pct": str(quote_pct),
            "close_relative_gap": str(close_gap),
            "previous_relative_gap": str(previous_gap),
            "return_gap_pp": str(return_gap),
            "last_split_factor":
                info.get("lastSplitFactor"),
            "last_split_date":
                info.get("lastSplitDate"),
        })

        if quote_time.hour < 16:
            result["status"] = "quote_unconfirmed"

        elif (
            close_gap <= PRICE_TOLERANCE
            and previous_gap <= PRICE_TOLERANCE
            and return_gap <= RETURN_TOLERANCE_PP
        ):
            result["status"] = "provider_corroborated"

        else:
            result["status"] = "basis_conflict"

    except (
        KeyError, TypeError, ValueError,
        InvalidOperation, OverflowError, OSError
    ) as exc:
        result["error"] = str(exc)

    return result


def publication_row(row, review=None):
    """Keep raw evidence separate from publishable returns."""

    status = row.quality_status

    if (
        status == "review_required"
        and review
        and review.get("symbol") == row.symbol
        and review.get("session_date")
            == row.session_date.isoformat()
        and review.get("chart_change_pct")
            == str(row.change_pct)
    ):
        status = review.get("status", status)

    valid = (
        status in PUBLISHABLE_STATUSES
        and row.change_pct is not None
        and row.change_pct.is_finite()
        and row.previous_session_date is not None
        and row.previous_session_date < row.session_date
    )

    raw = (
        str(row.change_pct)
        if row.change_pct is not None else None
    )

    return {
        "symbol": row.symbol,
        "session_date": row.session_date.isoformat(),
        "previous_session_date": (
            row.previous_session_date.isoformat()
            if row.previous_session_date else None
        ),
        "chart_close": str(row.close),
        "previous_close_comparable": (
            str(row.previous_close_comparable)
            if row.previous_close_comparable is not None
            else None
        ),
        "raw_change_pct": raw,
        "change_pct": raw if valid else None,
        "quality_status": status,
        "include_in_aggregate": valid,
        "split_factor": (
            str(row.split_factor)
            if row.split_factor is not None else None
        ),
        "split_effective_date": (
            row.split_effective_date.isoformat()
            if row.split_effective_date else None
        ),
        "review": review,
    }
