"""Timeframe study: do the platform's strategies survive Alpaca's real costs on 15-minute, hourly or daily crypto bars?

    cd backend && python -m app.scripts.timeframe_study --cache DIR --out report.json [--workers 4]

Every (pair, strategy, timeframe) goes through the platform's own validation: the same walk-forward, parameter grid,
stress test and criteria (opportunities.judge), with Alpaca's crypto fees (0.25% taker, 0.15% maker) and the risk
settings' default spread and slippage (5 + 5 bps). The out-of-sample trades of every fold are pooled per timeframe:
average R, share of stop exits, how long stops took, and what the costs weigh in R. Research only: nothing is traded.
Data: Alpaca's public crypto bars (no key), cached as CSV.
"""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median

import httpx
import pandas as pd

PAIRS = ["BTC/USD", "ETH/USD", "SOL/USD", "LTC/USD", "LINK/USD", "AVAX/USD", "DOGE/USD", "UNI/USD", "AAVE/USD", "BCH/USD"]
STRATEGIES = ["ema_crossover", "macd", "donchian_breakout", "momentum_breakout", "rsi_reversion", "volatility_expansion",
              "bollinger_reversion", "zscore_reversion"]
# Bars per timeframe: what the Autopilot validates intraday (20,000) and every daily bar Alpaca has.
TIMEFRAMES = {"15m": ("15Min", 20_000), "1h": ("1Hour", 20_000), "1d": ("1Day", 3_000)}
TAKER, MAKER, SPREAD_BPS, SLIPPAGE_BPS = 0.0025, 0.0015, 5.0, 5.0


def fetch(pair: str, tf: str, n: int, cache: Path) -> pd.DataFrame:
    path = cache / f"{pair.replace('/', '_')}_{tf}_{n}.csv"
    if path.exists():
        return pd.read_csv(path, index_col="ts", parse_dates=["ts"])
    step = pd.Timedelta(tf.replace("Min", "min").replace("Hour", "h").replace("Day", "D"))
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    params = {"symbols": pair, "timeframe": tf, "limit": 10_000, "start": (end - step * int(n * 1.1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")}
    rows: list[dict] = []
    with httpx.Client(timeout=60) as client:
        while True:
            for attempt in range(6):
                r = client.get("https://data.alpaca.markets/v1beta3/crypto/us/bars", params=params)
                if r.status_code != 429:
                    break
                time.sleep(15 * (attempt + 1))
            r.raise_for_status()
            body = r.json()
            rows += body.get("bars", {}).get(pair, [])
            if not body.get("next_page_token"):
                break
            params["page_token"] = body["next_page_token"]
    frame = pd.DataFrame(rows)
    frame.index = pd.to_datetime(frame["t"], utc=True).rename("ts")
    frame = frame.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})[["open", "high", "low", "close", "volume"]]
    frame = frame.sort_index().iloc[-n:]
    cache.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    frame.to_csv(tmp)
    tmp.replace(path)  # never a half-written file in the cache (an interrupted run left an empty one)
    return frame


def run_one(pair: str, strategy: str, tf: str, csv: str) -> dict:
    """One validation, exactly as the platform runs it. Returns the level and the out-of-sample trades."""
    from ..backtesting.walk_forward import WalkForwardSpec, walk_forward
    from ..database.settings_store import RiskLimits
    from ..domain.fees import DEFAULT_COMMISSIONS, CommissionModel
    from ..domain.models import AssetClass, Instrument
    from ..market_data.quality import DataKind
    from ..market_data.sources import Dataset
    from ..paper_trading.broker import ExecutionModel
    from ..quant_ai.opportunities import CRITERIA, MODULES, STOP_GRID, horizon_of, judge, take_profit_grid

    bars = pd.read_csv(csv, index_col="ts", parse_dates=["ts"])
    inst = Instrument(id=f"CRYPTO:{pair}", asset_class=AssetClass.CRYPTO, symbol=pair, base_currency=pair.split("/")[0], quote_currency="USD",
                      calendar="24x7", tick_size=0.0001, lot_size=0.00001, min_qty=0.00001)
    exits = MODULES[horizon_of(tf)]["exits"]
    ex = ExecutionModel(spread_bps=SPREAD_BPS, slippage_bps=SLIPPAGE_BPS,
                        commissions={**DEFAULT_COMMISSIONS, "crypto": CommissionModel(rate=TAKER, maker_rate=MAKER)})
    spec = WalkForwardSpec(strategy=strategy, instrument_id=inst.id, timeframe=tf, data=Dataset(bars, DataKind.HISTORICAL, "alpaca:crypto"),
                           param_grid={"stop_atr": sorted({exits["stop_atr"], *STOP_GRID}), "take_profit_atr": take_profit_grid(tf)},
                           initial_capital=100_000.0, n_folds=CRITERIA["min_folds"], fixed_params={"allow_short": False}, base_currency="EUR",
                           execution=ex, limits=RiskLimits(risk_per_trade=0.005, max_exposure_per_asset=0.05, max_concurrent_positions=30),
                           static_fx={"USD": 0.92}, instruments=[inst], min_trades=3, robustness=True, stress_costs=CRITERIA["stress_cost_multiplier"])
    try:
        result = walk_forward(spec)
    except Exception as exc:  # e.g. not enough bars for the folds: reported, not hidden
        return {"pair": pair, "strategy": strategy, "tf": tf, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    level, payload = judge(spec, result, "study", datetime.now(timezone.utc))
    trades = [{k: t.get(k) for k in ("r_multiple", "exit_reason", "commission", "est_cost_quote", "initial_risk_quote", "entry_ts", "exit_ts")}
              for f in result["folds"] for t in f.get("oos_trades", [])]
    return {"pair": pair, "strategy": strategy, "tf": tf, "level": level, "trades": trades,
            "oos_return": (payload.get("out_of_sample") or {}).get("total_return")}


def summarise(rows: list[dict]) -> dict:
    out = {}
    for tf in TIMEFRAMES:
        mine = [r for r in rows if r["tf"] == tf and "error" not in r]
        trades = [t for r in mine for t in r["trades"] if t.get("r_multiple") is not None]
        rs = [t["r_multiple"] for t in trades]
        stops = [t for t in trades if t["exit_reason"] == "stop_loss"]
        costs = [((t.get("commission") or 0) + (t.get("est_cost_quote") or 0)) / t["initial_risk_quote"] for t in trades if t.get("initial_risk_quote")]
        hold = [(pd.Timestamp(t["exit_ts"]) - pd.Timestamp(t["entry_ts"])).total_seconds() / 3600 for t in stops]
        levels = {lv: sum(r["level"] == lv for r in mine) for lv in ("validated", "candidate", "rejected")}
        by_strategy = {}
        for s in STRATEGIES:
            sr = [t["r_multiple"] for r in mine if r["strategy"] == s for t in r["trades"] if t.get("r_multiple") is not None]
            by_strategy[s] = {"trades": len(sr), "mean_r": mean(sr) if sr else None}
        out[tf] = {"setups": len(mine), "errors": sum(1 for r in rows if r["tf"] == tf and "error" in r), "levels": levels,
                   "oos_trades": len(rs), "mean_r": mean(rs) if rs else None, "median_r": median(rs) if rs else None,
                   "win_rate": sum(r > 0 for r in rs) / len(rs) if rs else None,
                   "gross_mean_r_before_costs": mean(r + c for r, c in zip(rs, costs, strict=False)) if len(costs) == len(rs) and rs else None,
                   "stop_share": len(stops) / len(trades) if trades else None, "cost_r_mean": mean(costs) if costs else None,
                   "stop_hold_hours_median": median(hold) if hold else None, "by_strategy": by_strategy}
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--cache", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timeframes", default=",".join(TIMEFRAMES))
    a = p.parse_args()
    cache, tfs = Path(a.cache), a.timeframes.split(",")
    jobs = []
    for tf in tfs:
        alpaca_tf, n = TIMEFRAMES[tf]
        for pair in PAIRS:
            path = cache / f"{pair.replace('/', '_')}_{alpaca_tf}_{n}.csv"
            fetch(pair, alpaca_tf, n, cache)
            jobs += [(pair, s, tf, str(path)) for s in STRATEGIES]
    rows = []
    with ProcessPoolExecutor(max_workers=a.workers) as pool:
        futures = [pool.submit(run_one, *j) for j in jobs]
        for i, f in enumerate(as_completed(futures), 1):
            rows.append(f.result())
            if i % 10 == 0:
                print(f"{i}/{len(jobs)} done", flush=True)
    Path(a.out).write_text(json.dumps({"assumptions": {"taker": TAKER, "maker": MAKER, "spread_bps": SPREAD_BPS, "slippage_bps": SLIPPAGE_BPS,
                                                       "pairs": PAIRS, "strategies": STRATEGIES, "bars": TIMEFRAMES},
                                       "summary": summarise(rows), "rows": rows}, indent=1, default=str))
    print(json.dumps(summarise(rows), indent=1, default=str))


if __name__ == "__main__":
    main()
