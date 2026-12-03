"""Correct the two trades a missed stock split turned into fictitious results (SNDK, 8-for-1, November 2026).

    docker compose exec api python -m app.scripts.correct_split --instrument STOCK:SNDK --ratio 8            # preview only
    docker compose exec api python -m app.scripts.correct_split --instrument STOCK:SNDK --ratio 8 --apply    # correct

What happened (BUG-2026-12-03f): a short of N shares at P, split N-for-1 by `ratio`, was kept in the books as N at P.
  (A) The strategy's cover of N post-split shares at C was booked as N x (P - C): a gain of almost the whole price.
      In fact N post-split shares at P / ratio were covered:  N x (P / ratio - C).
  (B) The other N x (ratio - 1) short shares were netted by the broker against the next purchase (at price L). The books
      saw that purchase as a long, and the shares the broker no longer held as a "close at the broker" at the stale price P.
      In fact they are the rest of the short, covered at L:  N (ratio - 1) x (P / ratio - L).
The account itself was always right (it comes from the broker); only these trade records and the statistics built on
them are corrected. Through the running platform (an administrator's token, audited), never by writing the database
behind its back; the original records are kept on each trade.
"""
from __future__ import annotations

import argparse
import json
import sys

import httpx

from .diagnose import BASE, _token


def _factor(t: dict) -> float:
    """Quote -> base factor actually applied to this trade (conversion cost included)."""
    if t.get("pnl_net_quote") and t.get("pnl_base") is not None:
        return t["pnl_base"] / t["pnl_net_quote"]
    return t.get("fx_rate") or 1.0


def plan(trades: list[dict], instrument_id: str, ratio: float) -> tuple[list[dict], list[str]]:
    """The corrections for the pattern above, or ([], reasons) when the trades do not match it exactly."""
    mine = [t for t in trades if t["instrument_id"] == instrument_id and not t.get("correction")]
    covers = [t for t in mine if t["direction"] < 0 and t["exit_reason"] == "signal" and t["entry_price"] / t["exit_price"] > ratio / 2]
    if len(covers) != 1:
        return [], [f"expected one short covered far below its entry (the split), found {len(covers)}"]
    a = covers[0]
    nets = [t for t in mine if t["exit_reason"] == "closed_at_broker" and abs(t["exit_price"] - a["entry_price"]) < 1e-6
            and abs(t["qty"] - a["qty"] * (ratio - 1)) < 1e-6]
    if len(nets) != 1:
        return [], [f"expected one 'closed at the broker' of {a['qty'] * (ratio - 1):g} shares at the stale price {a['entry_price']:g}, found {len(nets)}"]
    b = nets[0]
    entry = a["entry_price"] / ratio
    dist = (a.get("initial_stop_distance") or 0) / ratio or None

    def figures(t: dict, qty: float, exit_price: float) -> dict:
        gross = qty * (entry - exit_price)                      # a short: entry above exit is a gain
        pnl_quote = gross - (t.get("commission") or 0.0)
        net = pnl_quote - (t.get("funding_quote") or 0.0)
        f = _factor(t)
        risk = dist * qty if dist else None
        return {"direction": -1, "qty": qty, "entry_price": entry, "exit_price": exit_price, "pnl_quote": pnl_quote, "pnl_net_quote": net,
                "pnl_base": net * f, "pnl": net * f, "initial_stop_distance": dist, "initial_risk_quote": risk,
                "initial_risk_base": risk * f if risk else None, "r_multiple": net / risk if risk else None}

    def match(t: dict) -> dict:
        return {"instrument_id": t["instrument_id"], "exit_reason": t["exit_reason"], "exit_ts": t["exit_ts"], "entry_price": t["entry_price"],
                "qty": t["qty"]}

    correction_a = {"match": match(a), "set": figures(a, a["qty"], a["exit_price"])}
    # B is the rest of the same short: opened when A was, covered by the purchase that the books took for a long entry.
    correction_b = {"match": match(b), "set": {**figures(b, b["qty"], b["entry_price"]), "entry_ts": a["entry_ts"], "exit_ts": b["entry_ts"],
                                                "exit_reason": "split_netted", "shadow": None}}
    return [correction_a, correction_b], []


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--instrument", required=True)
    p.add_argument("--ratio", type=float, required=True, help="shares after the split for one before (8 for 8-for-1)")
    p.add_argument("--apply", action="store_true", help="correct (without it: preview only)")
    a = p.parse_args()
    client = httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {_token()}"}, timeout=60)
    trades = client.get("/api/trades", params={"limit": 2000}).raise_for_status().json()
    corrections, why = plan(trades, a.instrument, a.ratio)
    if not corrections:
        sys.exit("Nothing corrected: " + "; ".join(why))
    note = f"stock split {a.ratio:g}-for-1 of {a.instrument} missed by the books (BUG-2026-12-03f)"
    r = client.post("/api/analytics/trades/correct", json={"corrections": corrections, "note": note, "apply": a.apply})
    if r.status_code >= 400:
        sys.exit(f"Refused: {r.status_code} {r.text[:300]}")
    out = r.json()
    for t in out["trades"]:
        before, after = t["before"], t["after"]
        print(f"{before['instrument_id']} {before['exit_reason']} {before['exit_ts'][:16]}")
        for k in ("direction", "qty", "entry_price", "exit_price", "exit_reason", "entry_ts", "exit_ts", "pnl_quote", "pnl_base", "r_multiple"):
            if before.get(k) != after.get(k):
                print(f"   {k}: {before.get(k)} -> {after.get(k)}")
    total_before = sum(t["before"].get("pnl_base") or 0 for t in out["trades"])
    total_after = sum(t["after"].get("pnl_base") or 0 for t in out["trades"])
    print(f"\nresult of these trades in the base currency: {total_before:,.2f} -> {total_after:,.2f}")
    print("APPLIED (originals kept on each trade)" if out["applied"] else "PREVIEW ONLY: run again with --apply to correct")
    if "--json" in sys.argv:
        print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
