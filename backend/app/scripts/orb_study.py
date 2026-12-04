"""Opening Range Breakout study on the platform's own stored US stock bars (integration plan 3.3). Read-only.

    docker compose exec api python -m app.scripts.orb_study [--max-instruments 20] [--workers 2] [--days 365]

The experimental opening_range_breakout family goes through the platform's own validation (walk-forward, criteria,
stress test) for every configuration the plan asks to compare: opening range of 5, 15 and 30 minutes, without
confirmation and with each confirmation alone (session VWAP, relative volume >= 1.5 for the time of day, EMA 50), long
and short, stop on the other side of the range, take profit 1, 2 or 3 R or none (chosen by the validation). Costs: Alpaca
charges no commission on US stocks; spread and slippage are those of the risk settings. Minute bars are aggregated to
5 minutes. Nothing is traded and nothing is written: it prints a table per configuration (out-of-sample trades, average
R, how many setups reach each validation level).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from statistics import mean

CONFIRMATIONS = {"none": {}, "vwap": {"confirm_vwap": True}, "rvol": {"min_rvol": 1.5}, "ema": {"ema_period": 50}}
RANGES = (5, 15, 30)
STUDY_TF = "5m"
BAR_MINUTES = {"1m": 1, "5m": 5, "15m": 15}
STORED_MINUTES_PER_DAY = 24 * 60  # an upper bound on what a stored day can hold (Alpaca's minute bars include extended hours)


def recent_bars(session, store, instrument_id: str, timeframe: str, days: int):
    """The most recent `days` calendar days of a stored series, read through the index. The backtest loader is not used:
    it refuses long minute histories (more than 30,000 bars per run), and the study needs only the recent ones."""
    import pandas as pd

    ds = store.load(session, instrument_id, timeframe, last=days * STORED_MINUTES_PER_DAY // BAR_MINUTES[timeframe])
    if ds is None:
        return None
    return ds.bars[ds.bars.index >= ds.bars.index[-1] - pd.Timedelta(days=days)]


def variants() -> list[tuple[str, dict]]:
    return [(f"OR {m}m / {c}", {"range_minutes": m, "stop_mode": "range", "allow_short": True, **extra})
            for m in RANGES for c, extra in CONFIRMATIONS.items()]


def run_one(iid: str, label: str, fixed: dict, bars_csv: str, spread_bps: float, slippage_bps: float) -> dict:
    import pandas as pd

    from ..backtesting.walk_forward import WalkForwardSpec, walk_forward
    from ..database.settings_store import RiskLimits
    from ..domain.fees import DEFAULT_COMMISSIONS, CommissionModel
    from ..domain.models import AssetClass, Instrument
    from ..market_data.quality import DataKind
    from ..market_data.sources import Dataset
    from ..paper_trading.broker import ExecutionModel
    from ..quant_ai.opportunities import CRITERIA, judge

    bars = pd.read_pickle(bars_csv)
    inst = Instrument(id=iid, asset_class=AssetClass.STOCK, symbol=iid.split(":")[1], quote_currency="USD", calendar="XNYS",
                      lot_size=0.0001, min_qty=0.0001)
    ex = ExecutionModel(spread_bps=spread_bps, slippage_bps=slippage_bps,
                        commissions={**DEFAULT_COMMISSIONS, "stock": CommissionModel(), "etf": CommissionModel()})
    spec = WalkForwardSpec(strategy="opening_range_breakout", instrument_id=iid, timeframe=STUDY_TF, data=Dataset(bars, DataKind.HISTORICAL, "store"),
                           param_grid={"take_profit_r": [1.0, 2.0, 3.0, None]}, initial_capital=100_000.0, n_folds=CRITERIA["min_folds"],
                           fixed_params=fixed, base_currency="EUR", execution=ex, limits=RiskLimits(risk_per_trade=0.005),
                           static_fx={"USD": 0.92}, instruments=[inst], min_trades=3, robustness=True, stress_costs=CRITERIA["stress_cost_multiplier"])
    try:
        result = walk_forward(spec)
    except Exception as exc:  # e.g. too few sessions for four folds: reported, not hidden
        return {"iid": iid, "label": label, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    level, _ = judge(spec, result, "orb_study", datetime.now(timezone.utc))
    r = [t["r_multiple"] for f in result["folds"] for t in f.get("oos_trades", []) if t.get("r_multiple") is not None]
    return {"iid": iid, "label": label, "level": level, "r": r}


def main() -> None:
    import tempfile
    from pathlib import Path

    from ..core.config import get_settings
    from ..database.base import Database
    from ..database.settings_store import load_settings
    from ..market_data.store import BarStore
    from ..market_data.timeframes import resample

    p = argparse.ArgumentParser()
    p.add_argument("--max-instruments", type=int, default=20)
    p.add_argument("--workers", type=int, default=2, help="processes; keep it low on the machine that runs the platform")
    p.add_argument("--days", type=int, default=365, help="calendar days of the most recent history per instrument")
    a = p.parse_args()
    db = Database(get_settings().database_url)
    tmp = Path(tempfile.mkdtemp(prefix="orb_study_"))
    jobs = []
    with db.session() as session:
        risk = load_settings(session).risk
        store = BarStore()
        series = [c for c in store.coverage(session) if c["kind"] != "simulated" and c["timeframe"] in BAR_MINUTES
                  and c["instrument_id"].split(":")[0] in ("STOCK", "ETF")]
        best: dict[str, dict] = {}
        for c in series:  # the finest stored timeframe of each instrument
            if c["instrument_id"] not in best or BAR_MINUTES[c["timeframe"]] < BAR_MINUTES[best[c["instrument_id"]]["timeframe"]]:
                best[c["instrument_id"]] = c
        chosen = sorted(best.values(), key=lambda c: -c["bars"])[: a.max_instruments]
        for c in chosen:
            bars = recent_bars(session, store, c["instrument_id"], c["timeframe"], a.days)
            if bars is None or bars.empty:
                continue
            if c["timeframe"] != STUDY_TF:
                if BAR_MINUTES[c["timeframe"]] > BAR_MINUTES[STUDY_TF]:
                    continue  # coarser than 5 minutes: no 5-minute opening range
                bars = resample(bars, c["timeframe"], STUDY_TF)
            path = tmp / f"{c['instrument_id'].replace(':', '_')}.pkl"
            bars.to_pickle(path)
            jobs += [(c["instrument_id"], label, fixed, str(path), risk.est_spread_bps, risk.est_slippage_bps) for label, fixed in variants()]
    if not jobs:
        raise SystemExit("No stored intraday bars of 1 or 5 minutes for US stocks: the study needs them (the Autopilot downloads them "
                         "for followed stocks when intraday history is on).")
    print(f"{len(jobs) // len(variants())} instruments x {len(variants())} configurations, {STUDY_TF} bars, {a.workers} processes...")
    rows = []
    with ProcessPoolExecutor(max_workers=a.workers) as pool:
        for i, f in enumerate(as_completed([pool.submit(run_one, *j) for j in jobs]), 1):
            rows.append(f.result())
            if i % 12 == 0:
                print(f"  {i}/{len(jobs)}", flush=True)
    print(f"\n{'configuration':22} {'setups':>6} {'errors':>6} {'validated':>9} {'candidate':>9} {'OOS trades':>10} {'avg R':>7} {'win%':>5}")
    for label, _ in variants():
        mine = [r for r in rows if r["label"] == label]
        ok = [r for r in mine if "error" not in r]
        rs = [x for r in ok for x in r["r"]]
        print(f"{label:22} {len(mine):>6} {len(mine) - len(ok):>6} {sum(r['level'] == 'validated' for r in ok):>9} "
              f"{sum(r['level'] == 'candidate' for r in ok):>9} {len(rs):>10} {(mean(rs) if rs else float('nan')):>+7.2f} "
              f"{(sum(x > 0 for x in rs) / len(rs) if rs else float('nan')):>5.0%}")
    passed = [r for r in rows if r.get("level") in ("validated", "candidate")]
    if passed:
        print("\nSetups reaching a level: " + ", ".join(f"{r['iid']} {r['label']} ({r['level']})" for r in passed))
    errors = [r for r in rows if "error" in r]
    if errors:
        print(f"\n{len(errors)} runs could not be validated, e.g. {errors[0]['iid']} {errors[0]['label']}: {errors[0]['error']}")
    print("\nCaution: 12 configurations x many stocks are many tests; a few reach 'candidate' by chance. Only 'validated' "
          "(statistically significant after the multiple-testing correction) is evidence.")


if __name__ == "__main__":
    main()
