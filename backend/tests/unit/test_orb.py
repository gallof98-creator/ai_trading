"""Opening Range Breakout (integration plan 3.3): an experimental family, tested on hand-built sessions."""
import numpy as np
import pandas as pd
import pytest

from app.strategies.registry import create_strategy

NY = "America/New_York"


def session(day, closes, highs=None, lows=None, volumes=None):
    idx = pd.date_range(pd.Timestamp(f"{day} 09:30", tz=NY), periods=len(closes), freq="1min").tz_convert("UTC")
    c = np.asarray(closes, float)
    return pd.DataFrame({"open": np.r_[c[0], c[:-1]], "high": c + 0.05 if highs is None else highs, "low": c - 0.05 if lows is None else lows,
                         "close": c, "volume": np.full(len(c), 500.0) if volumes is None else volumes}, index=idx)


def day_with_break(day, at, to, base=100.0, n=390):
    """Flat at `base` (range 99.95-100.05) with one move to `to` at minute `at`, held for the rest of the session."""
    closes = np.full(n, base)
    closes[at:] = to
    return session(day, closes)


def test_the_first_close_beyond_the_range_opens_and_the_session_end_closes():
    df = day_with_break("2026-11-02", 30, 101.0)
    sig = create_strategy("opening_range_breakout", {"range_minutes": 15}).generate(df)
    assert (sig.target.iloc[:30] == 0).all() and sig.target.iloc[30] == 1 and sig.action.iloc[30] == "BUY"
    # Stop on the other side of the range: 101 - 99.95; take profit 2R.
    assert sig.stop_distance.iloc[30] == pytest.approx(1.05) and sig.take_profit_distance.iloc[30] == pytest.approx(2.10)
    assert sig.target.iloc[383] == 1 and (sig.target.iloc[384:] == 0).all()   # the bar closing at 15:55 is flat: 5 minutes before the close
    # Never carried overnight: the next session starts flat and waits for its own range.
    two = pd.concat([df, day_with_break("2026-11-03", 400, 101.0)])
    assert (create_strategy("opening_range_breakout").generate(two).target.iloc[390:] == 0).all()


def test_no_entry_after_the_entry_window_and_shorts_below_the_range():
    late = day_with_break("2026-11-02", 150, 101.0)
    assert create_strategy("opening_range_breakout", {"entry_until_minutes": 120}).generate(late).target.abs().sum() == 0
    down = day_with_break("2026-11-02", 30, 99.0)
    sig = create_strategy("opening_range_breakout").generate(down)
    assert sig.target.iloc[30] == -1 and sig.stop_distance.iloc[30] == pytest.approx(100.05 - 99.0)
    assert create_strategy("opening_range_breakout", {"allow_short": False}).generate(down).target.abs().sum() == 0


def test_the_vwap_confirmation_takes_a_long_breakout_only_above_the_session_vwap():
    df = day_with_break("2026-11-02", 30, 101.0)
    above, below = df.copy(), df.copy()
    above["vwap"], below["vwap"] = 100.0, 102.0       # the vendor's bar VWAP: the session VWAP below / above the breakout price
    assert create_strategy("opening_range_breakout").generate(below).target.iloc[30] == 1           # no confirmation asked
    assert create_strategy("opening_range_breakout", {"confirm_vwap": True}).generate(above).target.iloc[30] == 1
    assert create_strategy("opening_range_breakout", {"confirm_vwap": True}).generate(below).target.abs().sum() == 0


def test_a_backtest_never_holds_an_opening_range_position_overnight():
    from app.backtesting.engine import BacktestSpec, DeploymentSpec, run_backtest
    from app.domain.models import AssetClass, Instrument
    from app.market_data.quality import DataKind
    from app.market_data.sources import Dataset

    rng = np.random.default_rng(3)
    days = []
    for d in pd.bdate_range("2026-11-02", periods=12):
        move = rng.choice([-1.0, 1.0]) * rng.uniform(0.6, 1.5)
        closes = 100 + np.r_[rng.normal(0, 0.02, 30), np.linspace(0, move, 360)]
        days.append(session(str(d.date()), closes))
    bars = pd.concat(days)
    inst = Instrument(id="STOCK:TEST", asset_class=AssetClass.STOCK, symbol="TEST", quote_currency="USD", calendar="24x7", lot_size=0.0001, min_qty=0.0001)
    spec = BacktestSpec(initial_capital=10_000.0, deployments=[DeploymentSpec("opening_range_breakout", inst.id, "1m", {})],
                        data={(inst.id, "1m"): Dataset(bars, DataKind.HISTORICAL, "test")}, static_fx={"USD": 0.9}, instruments=[inst])
    result = run_backtest(spec)
    trades = result.trades
    assert trades, "no trade on twelve sessions with a breakout each"
    ny = lambda ts: pd.Timestamp(ts).tz_convert(NY)
    assert all(ny(t.entry_ts).date() == ny(t.exit_ts).date() for t in trades), "a position was carried overnight"


def test_the_autopilot_validates_the_opening_range_only_on_stocks_and_intraday_bars(tmp_path):
    from tests.integration.test_semi_auto import make_rt

    rt = make_rt(tmp_path)
    ap = rt.autopilot
    stock = next(i.id for i in rt.registry.all() if i.asset_class.value == "stock")
    crypto = next(i.id for i in rt.registry.all() if i.asset_class.value == "crypto")
    assert ap._suits("opening_range_breakout", stock, "5m") and ap._suits("opening_range_breakout", stock, "1m")
    assert not ap._suits("opening_range_breakout", crypto, "5m"), "a market that never opens has no opening range"
    assert not ap._suits("opening_range_breakout", stock, "1d"), "a daily bar has no opening range"
    assert ap._suits("macd", crypto, "1d") and ap._suits("macd", stock, "1h")      # other strategies unchanged
    assert "opening_range_breakout" not in rt.user_settings.autopilot.strategies    # off by default
