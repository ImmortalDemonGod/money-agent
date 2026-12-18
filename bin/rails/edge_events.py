"""Replay paper orders and FILL activities for a fresh, isolated registration.

Trading API contracts:
https://docs.alpaca.markets/us/reference/getallorders-1
https://docs.alpaca.markets/us/reference/getaccountactivities-2
https://docs.alpaca.markets/us/docs/account-activities

Both feeds must agree. Neither API promises snapshot isolation or gapless integer
IDs. A disagreement, even one caused by an in-flight fill, cannot certify a sample.
Identical omissions from both feeds before first observation are undetectable.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import hashlib
import json
from urllib.parse import urlencode

MAX_PAGES = 50  # per stream, plus one request to prove exhaustion


def timestamp(value: str) -> dt.datetime:
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("naive timestamp")
    return stamp


def _text(row, key):
    value = row[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing {key}")
    return value


def _number(row, key):
    value = Decimal(_text(row, key))
    if not value.is_finite() or value < 0:
        raise ValueError(f"invalid {key}")
    return value


def _pages(get, path, params, cursor, limit):
    """Follow exclusive ID cursors through an explicit empty page, even after short pages."""
    rows, pages = {}, []
    for _ in range(MAX_PAGES + 1):
        page = get(path + "?" + urlencode(params))
        if not isinstance(page, list) or len(page) > limit:
            raise ValueError("invalid broker page")
        if not page:
            return rows, pages
        if len(pages) == MAX_PAGES:
            break
        if _text(page[-1], "id") in rows:
            raise ValueError("broker cursor failed to advance")
        pages.append(page)
        for row in page:
            key = _text(row, "id")
            if key in rows and rows[key] != row:
                raise ValueError("conflicting duplicate broker ID")
            rows[key] = row
        # /orders forbids combining an ID cursor with either time filter.
        if cursor == "after_order_id":
            params.pop("after", None)
        params[cursor] = page[-1]["id"]
    raise ValueError("broker page limit exceeded")


def _history(orders, fills, through):
    # Status and filled_qty evolve. Preserve initial order identities and immutable
    # execution details. Canonicalize ties by ID without assuming broker tie order.
    def digest(rows, time_key, fields):
        records = [[row[k] for k in fields] for row in rows.values()
                   if timestamp(row[time_key]) <= through]
        data = json.dumps(sorted(records), separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(data.encode()).hexdigest()

    return {
        "orders_sha256": digest(orders, "submitted_at",
                                ("id", "submitted_at", "symbol", "side", "qty")),
        "fills_sha256": digest(fills, "transaction_time",
                               ("id", "transaction_time", "order_id", "symbol", "side",
                                "type", "qty", "price", "cum_qty", "leaves_qty")),
    }


def replay(get, after, until, previous):
    """Full replay, never incremental addition to a previous sample count."""
    start, end = timestamp(after), timestamp(until)
    if end < start:
        raise ValueError("inverted broker window")
    orders, order_pages = _pages(get, "/v2/orders", {
        "status": "all", "direction": "asc", "limit": 500, "after": after,
    }, "after_order_id", 500)
    fills, fill_pages = _pages(get, "/v2/account/activities", {
        "activity_types": "FILL", "direction": "asc", "page_size": 100,
        "after": after, "until": until,
    }, "page_token", 100)

    # Creation-time filters are insufficient to establish execution times. Check
    # transaction_time separately and require the corresponding in-window order.
    executed, completed = {}, set()
    for event in sorted(fills.values(), key=lambda r: (timestamp(r["transaction_time"]),
                                                        _number(r, "cum_qty"))):
        oid = _text(event, "order_id")
        order = orders[oid]
        if (event["activity_type"] != "FILL" or event["type"] not in ("fill", "partial_fill")
                or event["symbol"] != order["symbol"] or event["side"] != order["side"]
                or not timestamp(order["submitted_at"]) <= timestamp(event["transaction_time"]) <= end
                or oid in completed):
            raise ValueError("unmatched or out-of-window execution")
        qty = _number(event, "qty")
        cumulative = _number(event, "cum_qty")
        remaining = _number(event, "leaves_qty")
        if (qty <= 0 or _number(event, "price") <= 0
                or cumulative != executed.get(oid, 0) + qty
                or cumulative + remaining != _number(order, "qty")
                or (event["type"] == "fill") != (remaining == 0)):
            raise ValueError("incomplete execution history")
        executed[oid] = cumulative
        if event["type"] == "fill":
            completed.add(oid)

    for oid, order in orders.items():
        if (not start < timestamp(order["submitted_at"]) <= end
                or not _text(order, "symbol") or _text(order, "side") not in ("buy", "sell")
                or _number(order, "qty") <= 0
                or _number(order, "filled_qty") != executed.get(oid, 0)
                or (_text(order, "status") == "filled") != (oid in completed)):
            raise ValueError("orders and execution history disagree")

    if previous is not None:
        boundary = timestamp(previous["through"])
        if not start <= boundary <= end or _history(orders, fills, boundary) != previous["history"]:
            raise ValueError("previously observed broker history changed")
    summary = {
        "through": until, "history": _history(orders, fills, end),
        "order_pages": len(order_pages), "fill_pages": len(fill_pages),
        "orders": len(orders), "fill_events": len(fills), "filled_orders": len(completed),
        "partial_fill_events": len(fills) - len(completed),
    }
    return summary, order_pages, fill_pages
