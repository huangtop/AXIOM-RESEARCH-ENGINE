"""Reconcile current valuation share basis after corporate actions."""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping


def _number(value: object) -> Decimal | None:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _disable_historical_book_value(
    financials: dict[str, Any], *, cutoff: date | None
) -> bool:
    book = financials.get("book_value_per_share") or {}
    book_date = _date(book.get("as_of_date"))
    if book.get("value") is None or (
        cutoff is not None and book_date is not None and book_date >= cutoff
    ):
        return False
    book.update(
        original_value=book.get("value"),
        value=None,
        status="unavailable",
        reason_code="CORPORATE_ACTION_BOOK_VALUE_BASIS_UNCONFIRMED",
    )
    return True


def reconcile_corporate_action_basis(
    financials: dict[str, Any], snapshot: Mapping[str, Any]
) -> dict[str, Any]:
    """Use explicit split evidence first, then guard other share discontinuities.

    The discontinuity path intentionally records an unknown action type. A large
    share-count change can be caused by a merger, acquisition financing, listing,
    spin-off, or issuance; the valuation layer must not invent which one occurred.
    """
    metric = financials.get("diluted_shares_outstanding") or {}
    historical = _number(metric.get("value"))
    current = _number(snapshot.get("shares_outstanding"))
    period = _date(metric.get("as_of_date"))
    fetched = _date(snapshot.get("fetched_at") or snapshot.get("last_refresh"))
    listing = _date(snapshot.get("listing_date"))
    event = snapshot.get("split_event") or {}
    factor = _number(event.get("factor"))
    effective = _date(event.get("effective_date"))
    result: dict[str, Any] = {
        "status": "current_basis",
        "event_type": None,
        "split_event": event or None,
        "listing_date": snapshot.get("listing_date"),
    }

    if not historical or historical <= 0 or not current or current <= 0:
        result["status"] = "insufficient_evidence"
        return result

    ratio = current / historical
    split_is_effective = bool(
        factor
        and factor > 0
        and factor != 1
        and effective
        and fetched
        and effective <= fetched
    )
    predates_split = bool(effective and (period is None or period < effective))

    if split_is_effective and predates_split:
        if metric.get("corporate_action_adjustment"):
            result["status"] = "already_adjusted"
        elif abs(ratio - 1) <= Decimal("0.20"):
            result["status"] = "already_adjusted"
        elif abs(ratio / factor - 1) <= Decimal("0.20"):
            metric.update(
                value=format(historical * factor, "f"),
                corporate_action_adjustment={
                    "type": "stock_split",
                    "original_value": format(historical, "f"),
                    "factor": str(factor),
                    "effective_date": str(effective),
                    "source": event.get("source"),
                },
            )
            result.update(status="adjusted", event_type="stock_split")
        else:
            metric.update(
                original_value=metric.get("value"),
                value=None,
                status="unavailable",
                reason_code="STOCK_SPLIT_SHARE_BASIS_UNCONFIRMED",
            )
            result.update(status="unconfirmed", event_type="stock_split")
        if _disable_historical_book_value(financials, cutoff=effective):
            result["book_value_status"] = "unconfirmed"
        return result

    predates_listing = bool(listing and period and period < listing)
    major_discontinuity = ratio < Decimal("0.67") or ratio > Decimal("1.50")
    if predates_listing or major_discontinuity:
        metric.update(
            value=format(current, "f"),
            corporate_action_adjustment={
                "type": "new_listing" if predates_listing else "share_count_discontinuity",
                "original_value": format(historical, "f"),
                "current_value": format(current, "f"),
                "ratio": format(ratio, "f"),
                "source": "yahoo_company_snapshot.shares_outstanding",
            },
        )
        event_type = "new_listing" if predates_listing else "unknown_corporate_action"
        result.update(status="reconciled_to_current_shares", event_type=event_type)
        if _disable_historical_book_value(financials, cutoff=listing):
            result["book_value_status"] = "unconfirmed"
    return result
