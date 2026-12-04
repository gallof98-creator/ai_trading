"""Portfolio factors (integration plan 3.5): sector from the SEC industry code, beta to benchmarks, risk budget per
strategy. Every limit is off by default and changes nothing then."""
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from app.database.settings_store import RiskLimits
from app.domain.models import AssetClass, Instrument, Order, Side
from app.risk.engine import RiskEngine
from app.risk.factors import beta, sector_from_sic
from app.risk.models import Exposure, OrderIntent, PortfolioState

TS = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
EQ = 10_000.0


def stock(sym: str, cls: AssetClass = AssetClass.STOCK) -> Instrument:
    return Instrument(id=f"{cls.value.upper()}:{sym}", asset_class=cls, symbol=sym, quote_currency="USD")


def state(exposures, sectors=None, betas=None) -> PortfolioState:
    return PortfolioState(ts=TS, equity=EQ, day_start_equity=EQ, peak_equity=EQ, exposures=exposures, sectors=sectors or {}, betas=betas or {})


def held(sym: str, notional: float, strategy: str = "s1", risk: float | None = 50.0, cls: str = "stock") -> Exposure:
    return Exposure("b1", f"{cls.upper()}:{sym}", strategy, cls, "USD", notional, 0.0, risk)  # cash account: no margin


def wide(**kw) -> RiskLimits:  # the other exposure limits out of the way
    return RiskLimits(risk_per_trade=0.01, max_exposure_per_asset=5, max_exposure_per_strategy=5, max_exposure_per_broker=5,
                      max_gross_leverage=5, max_correlated_exposure=5, max_margin_utilization=1, **kw)


def buy(inst: Instrument, qty: float, strategy: str = "s1", side: Side = Side.BUY) -> Order:
    return Order(broker_id="b1", instrument_id=inst.id, side=side, qty=qty, strategy=strategy)


def test_sic_codes_map_to_broad_sectors_and_unknown_codes_to_their_major_group():
    assert sector_from_sic("3674") == "Technology"         # semiconductors
    assert sector_from_sic(7372) == "Technology"           # software
    assert sector_from_sic("2834") == "Health Care"        # pharmaceuticals
    assert sector_from_sic("6798") == "Real Estate"        # REITs, before the wider financials range
    assert sector_from_sic("6022") == "Financials"
    assert sector_from_sic("1311") == "Energy"
    assert sector_from_sic("9995") == "SIC 99"             # outside every range: its major group, not a guess
    assert sector_from_sic(None) is None and sector_from_sic("") is None


def test_beta_is_the_regression_slope_on_common_days_and_needs_enough_of_them():
    rng = np.random.default_rng(3)
    days = pd.date_range("2025-01-01", periods=300, freq="B", tz="UTC")
    bench_r = rng.normal(0, 0.01, len(days))
    asset_r = 1.5 * bench_r + rng.normal(0, 0.002, len(days))
    bench, asset = pd.Series(100 * np.cumprod(1 + bench_r), days), pd.Series(50 * np.cumprod(1 + asset_r), days)
    assert beta(asset, bench, 250, 60) == pytest.approx(1.5, abs=0.05)
    assert beta(asset.iloc[:40], bench, 250, 60) is None              # too few common days
    assert beta(asset, pd.Series(100.0, days), 250, 60) is None       # a flat benchmark has no beta


def test_factor_limits_are_off_by_default_and_change_nothing():
    limits = wide()
    assert limits.max_sector_exposure is None and limits.max_beta_exposure is None and limits.max_risk_per_strategy is None
    eng = RiskEngine(lambda: limits)
    st = state([held("NVDA", 9_000.0), held("AMD", 9_000.0)], sectors={"STOCK:NVDA": "Technology", "STOCK:AMD": "Technology", "STOCK:AVGO": "Technology"})
    avgo = stock("AVGO")
    d = eng.evaluate(OrderIntent(buy(avgo, 50), avgo, 100.0, 1.0, 1.0), st)
    assert d.approved, d.reasons
    assert eng.strategy_risk_room("b1", "s1", st) is None


def test_sector_concentration_refuses_and_sizes_down_within_one_sector_only():
    eng = RiskEngine(lambda: wide(max_sector_exposure=0.4))
    sectors = {"STOCK:NVDA": "Technology", "STOCK:AVGO": "Technology", "STOCK:XOM": "Energy"}
    st = state([held("NVDA", 3_000.0)], sectors=sectors)
    avgo, xom, unknown = stock("AVGO"), stock("XOM"), stock("ZZZZ")
    d = eng.evaluate(OrderIntent(buy(avgo, 20), avgo, 100.0, 1.0, 1.0), st)          # 3,000 + 2,000 > 40% of 10,000
    assert not d.approved and any("exposure in sector Technology" in r for r in d.reasons)
    assert eng.evaluate(OrderIntent(buy(avgo, 10), avgo, 100.0, 1.0, 1.0), st).approved   # 4,000: at the limit
    assert eng.evaluate(OrderIntent(buy(xom, 20), xom, 100.0, 1.0, 1.0), st).approved     # another sector
    assert eng.evaluate(OrderIntent(buy(unknown, 20), unknown, 100.0, 1.0, 1.0), st).approved  # no sector known: not counted
    assert eng.headroom("b1", avgo, "s1", st) == pytest.approx(1_000.0, rel=1e-5)


def test_beta_limit_bounds_net_market_exposure_and_lets_hedges_through():
    eng = RiskEngine(lambda: wide(max_beta_exposure=1.0, beta_benchmarks=["ETF:SPY"]))
    betas = {"STOCK:TSLA": {"ETF:SPY": 2.0}}
    st = state([held("TSLA", 4_000.0)], betas=betas)                   # 8,000 beta-weighted
    tsla, aapl, spy = stock("TSLA"), stock("AAPL"), stock("SPY", AssetClass.ETF)
    d = eng.evaluate(OrderIntent(buy(aapl, 30), aapl, 100.0, 1.0, 1.0), st)   # AAPL beta unknown: the default 1.0 -> 11,000
    assert not d.approved and any("beta-weighted exposure to ETF:SPY" in r for r in d.reasons)
    assert eng.evaluate(OrderIntent(buy(aapl, 20), aapl, 100.0, 1.0, 1.0), st).approved   # 10,000: at the limit
    hedge = buy(spy, 30, side=Side.SELL)                               # a short SPY reduces the net exposure
    assert eng.evaluate(OrderIntent(hedge, spy, 100.0, 1.0, 1.0), st).approved
    assert eng.headroom("b1", aapl, "s1", st, direction=1) == pytest.approx(2_000.0, rel=1e-5)
    assert eng.headroom("b1", tsla, "s1", st, direction=-1) == pytest.approx(9_000.0, rel=1e-5)
    crypto = Instrument(id="CRYPTO:BTC/USD", asset_class=AssetClass.CRYPTO, symbol="BTC/USD", quote_currency="USD", lot_size=0.0001)
    assert eng.evaluate(OrderIntent(buy(crypto, 0.1), crypto, 50_000.0, 1.0, 100.0), st).approved  # not an equity: no beta


def test_risk_budget_per_strategy_counts_the_risk_to_the_stops_of_its_positions():
    eng = RiskEngine(lambda: wide(max_risk_per_strategy=0.02))
    st = state([held("NVDA", 2_000.0, "s1", risk=100.0), held("AMD", 2_000.0, "s1", risk=None), held("XOM", 2_000.0, "s2", risk=150.0)])
    # s1: 100 + an unknown stop counted at risk_per_trade (1% of 10,000 = 100) = 200 = the whole budget of 2%
    assert eng.strategy_risk(st, "s1", 0.01) == pytest.approx(200.0)
    assert eng.strategy_risk_room("b1", "s1", st) == pytest.approx(0.0)
    assert eng.strategy_risk_room("b1", "s2", st) == pytest.approx(50.0)
    avgo = stock("AVGO")
    d = eng.evaluate(OrderIntent(buy(avgo, 10), avgo, 100.0, 1.0, 2.0), st)
    assert not d.approved and any("risk budget of strategy s1" in r for r in d.reasons)
    assert eng.evaluate(OrderIntent(buy(avgo, 10, "s2"), avgo, 100.0, 1.0, 2.0), st).approved   # 150 + 20 <= 200
