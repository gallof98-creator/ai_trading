"""Study of the platform's own closed trades: where the losses come from. Read-only.

    docker compose exec api python -m app.scripts.trade_study

For each group (timeframe x asset class, then strategy) it prints: trades, average R, share of exits at the stop and
at the take profit, how long losing stops lasted (median hours), the share of stops hit within the first hour, the stop
distance as a share of the entry price, and the costs in R (commission + estimated spread and slippage, divided by the
initial risk). Trades without a known initial risk (older ones) have no R and are counted apart. Manual exits, internal
crosses, dust and split corrections are excluded: they say nothing about a strategy's rule.
"""
from __future__ import annotations

from collections import defaultdict
from statistics import mean, median

import httpx
import pandas as pd

from .diagnose import BASE, _token

EXCLUDED = ("closed_at_broker", "closed_by_user", "internal_cross", "dust", "split_netted")
MIN_TRADES = 10  # groups with fewer trades are listed together at the end, without statistics


def rows_of(trades: list[dict], key) -> list[dict]:
    groups: dict = defaultdict(list)
    for t in trades:
        groups[key(t)].append(t)
    out = []
    for k, g in groups.items():
        rs = [t["r_multiple"] for t in g if t.get("r_multiple") is not None]
        stops = [t for t in g if t.get("exit_reason") == "stop_loss"]
        hours = [(pd.Timestamp(t["exit_ts"]) - pd.Timestamp(t["entry_ts"])).total_seconds() / 3600 for t in stops]
        dist = [t["initial_stop_distance"] / t["entry_price"] for t in g if t.get("initial_stop_distance") and t.get("entry_price")]
        cost = [((t.get("commission") or 0) + (t.get("est_cost_quote") or 0)) / t["initial_risk_quote"] for t in g if t.get("initial_risk_quote")]
        out.append({"group": k, "trades": len(g), "with_r": len(rs), "mean_r": mean(rs) if rs else None,
                    "stop_share": len(stops) / len(g), "tp_share": sum(t.get("exit_reason") == "take_profit" for t in g) / len(g),
                    "stop_hours_median": median(hours) if hours else None, "stops_within_1h": (sum(h <= 1 for h in hours) / len(hours)) if hours else None,
                    "stop_distance_pct": mean(dist) * 100 if dist else None, "cost_r": mean(cost) if cost else None,
                    "pnl_base": sum(t.get("pnl_base") or 0 for t in g)})
    return sorted(out, key=lambda r: -r["trades"])


def fmt(v, spec: str) -> str:
    return "-" if v is None else format(v, spec)


def table(title: str, rows: list[dict]) -> list[str]:
    lines = [f"\n{title}", f"{'group':42} {'trades':>6} {'R avg':>6} {'stop%':>6} {'TP%':>5} {'stop h':>7} {'<1h':>5} {'stop dist%':>10} {'cost R':>6} {'P&L':>10}"]
    small = []
    for r in rows:
        if r["trades"] < MIN_TRADES:
            small.append(f"{r['group']} ({r['trades']})")
            continue
        lines.append(f"{str(r['group'])[:42]:42} {r['trades']:>6} {fmt(r['mean_r'], '+.2f'):>6} {r['stop_share']:>6.0%} {r['tp_share']:>5.0%} "
                     f"{fmt(r['stop_hours_median'], '.1f'):>7} {fmt(r['stops_within_1h'], '.0%'):>5} {fmt(r['stop_distance_pct'], '.2f'):>10} "
                     f"{fmt(r['cost_r'], '.2f'):>6} {r['pnl_base']:>10,.0f}")
    if small:
        lines.append(f"  fewer than {MIN_TRADES} trades: " + ", ".join(small))
    return lines


def report(trades: list[dict]) -> str:
    own = [t for t in trades if t.get("exit_reason") not in EXCLUDED]
    out = [f"{len(trades)} closed trades, {len(own)} closed by a strategy's own rule (stop, target, signal); "
           f"{sum(t.get('r_multiple') is None for t in own)} of them without a known initial risk (no R)."]
    out += table("By timeframe and asset class", rows_of(own, lambda t: f"{t.get('timeframe') or '?'} {t.get('asset_class') or '?'}"))
    out += table("By evidence level", rows_of(own, lambda t: t.get("evidence_level") or "unknown"))
    out += table("By strategy", rows_of(own, lambda t: t.get("strategy") or "?"))
    out += table("By instrument (most traded)", rows_of(own, lambda t: t.get("instrument_id"))[:25])
    out.append("\nReading: 'stop%' high with 'stop h' short and '<1h' high means stops are hit by ordinary noise (too tight for "
               "the timeframe); 'cost R' is what every trade gives up before it starts (0.30 means 30% of the risk).")
    return "\n".join(out)


def main() -> None:
    client = httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {_token()}"}, timeout=60)
    print(report(client.get("/api/trades", params={"limit": 2000}).raise_for_status().json()))


if __name__ == "__main__":
    main()
