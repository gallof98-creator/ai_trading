"""Execution quality (integration plan 3.4): for every executed order, the price it was sent on against the price it got
(slippage, in basis points, positive = worse for the account), the same against the strategy's signal price, and the
time from sending to the first execution (latency). Grouped by account, asset class, entry or exit, and order type.

Orders recorded before these fields existed (4 December 2026) carry none of them: they are counted, never estimated.
Fills on the platform's simulated venue are the cost model, not a measurement: they are reported apart.
"""
from __future__ import annotations

from datetime import datetime
from statistics import mean, median


def _ts(v) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def measure(order: dict) -> dict | None:
    """One executed order's figures; None for an order that did not execute."""
    if not order.get("avg_fill_price") or not order.get("filled_qty"):  # a cancelled order may have filled in part
        return None
    sign = 1 if order.get("side") == "buy" else -1
    fill = float(order["avg_fill_price"])

    def bps(ref):
        return sign * (fill - float(ref)) / float(ref) * 10_000 if ref else None

    sent, first = _ts(order.get("submitted_at")), _ts(order.get("first_fill_at"))
    return {"order_id": order.get("id"), "broker_id": order.get("broker_id"), "instrument_id": order.get("instrument_id"),
            "asset_class": str(order.get("instrument_id") or "?").split(":")[0].lower(), "kind": "exit" if order.get("reduce_only") else "entry",
            "type": order.get("type"), "venue": "simulated" if order.get("is_simulated", True) else "broker", "strategy": order.get("strategy"),
            "slippage_bps": bps(order.get("requested_price")), "signal_slippage_bps": bps(order.get("signal_price")),
            "latency_s": (first - sent).total_seconds() if sent and first else None}


def _stats(values: list[float]) -> dict | None:
    if not values:
        return None
    ordered = sorted(values)
    return {"n": len(values), "mean": mean(values), "median": median(values), "p90": ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))],
            "worst": ordered[-1]}


def report(orders: list[dict], by: tuple[str, ...] = ("venue", "broker_id", "asset_class", "kind", "type")) -> dict:
    rows = [m for m in (measure(o) for o in orders) if m is not None]
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault(tuple(r.get(k) for k in by), []).append(r)
    out = []
    for key, rs in sorted(groups.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        out.append({**dict(zip(by, key, strict=True)), "orders": len(rs),
                    "slippage_bps": _stats([r["slippage_bps"] for r in rs if r["slippage_bps"] is not None]),
                    "signal_slippage_bps": _stats([r["signal_slippage_bps"] for r in rs if r["signal_slippage_bps"] is not None]),
                    "latency_s": _stats([r["latency_s"] for r in rs if r["latency_s"] is not None])})
    measured = sum(r["slippage_bps"] is not None for r in rows)
    return {"executed_orders": len(rows), "with_requested_price": measured, "without_measurement": len(rows) - measured,
            "groups": out, "worst": sorted((r for r in rows if r["slippage_bps"] is not None), key=lambda r: -r["slippage_bps"])[:10],
            "note": "Positive slippage is a cost to the account. Orders recorded before 4 December 2026 carry no requested price "
                    "and are counted as without measurement. The simulated venue's fills are its cost model, not a measurement."}
