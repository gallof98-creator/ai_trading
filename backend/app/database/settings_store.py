"""User-configurable platform settings, validated and persisted as one document."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from .models import AppSetting

_KEY = "user_settings"


class RiskLimits(BaseModel):
    """All fractions are of account equity in base currency."""

    risk_per_trade: float = Field(0.01, gt=0, le=0.05)
    max_daily_loss: float = Field(0.03, gt=0, le=0.5)
    max_drawdown: float = Field(0.15, gt=0, le=0.9)
    max_exposure_per_asset: float = Field(0.25, gt=0, le=10)
    max_exposure_per_strategy: float = Field(0.5, gt=0, le=10)
    max_exposure_per_broker: float = Field(1.0, gt=0, le=10)
    max_gross_leverage: float = Field(1.0, gt=0, le=20)
    max_concurrent_positions: int = Field(10, gt=0, le=500)
    max_margin_utilization: float = Field(0.8, gt=0, le=1)
    max_correlated_exposure: float = Field(0.5, gt=0, le=10)
    correlation_threshold: float = Field(0.8, gt=0, le=1)
    # Volatility-adjusted sizing: scale positions down when an instrument's realised annual volatility
    # exceeds this target. null disables the adjustment.
    target_volatility: float | None = Field(None, gt=0, le=5)
    # Costs assumed when sizing a position, so that the loss at the stop INCLUDING costs stays within risk_per_trade.
    # A live bid/ask spread replaces est_spread_bps when one is known.
    est_spread_bps: float = Field(5.0, ge=0, le=500)
    est_slippage_bps: float = Field(5.0, ge=0, le=500)  # per side
    est_commission_bps: float = Field(10.0, ge=0, le=500)  # per side
    max_spread_bps: float = Field(50.0, gt=0, le=2000)  # new risk is refused on a wider live spread
    max_data_age_seconds: float = Field(60.0, gt=0, le=3600)  # new risk is refused on an older live price
    # Crypto as ONE risk factor (they mostly move with bitcoin). Off by default. When on, for each account: at most
    # `crypto_max_same_direction` crypto positions in the same direction, and the risk to their stops together at most
    # `crypto_max_total_risk` of the account's equity (new positions are sized down to fit, or refused).
    crypto_factor_cap: bool = False
    crypto_max_same_direction: int = Field(3, ge=1, le=100)
    crypto_max_total_risk: float = Field(0.02, gt=0, le=0.5)
    # A close the platform sends by itself (stop, target, strategy exit) that the broker refuses this many times in a row
    # raises a critical alert, and is then retried only every `close_retry_backoff_minutes` instead of at every price:
    # a refusal that repeats is a defect to look at, not noise. Closes asked for by a person are always sent.
    close_retry_limit: int = Field(3, ge=1, le=100)
    close_retry_backoff_minutes: float = Field(30.0, ge=1, le=1440)
    # A remainder too small for any order ("dust") leaves the books without an order only while it is worth at most this
    # much (base currency). Anything larger is a real position: it is kept, and a critical alert says it cannot be closed
    # (a wrongly read venue minimum must never make a real position disappear from the books).
    dust_max_value: float = Field(5.0, ge=0, le=1000)
    # A price more than this fraction away from the instrument's last market price is suspect (0.5 = 50%): a fill raises a
    # critical alert (either the market data or the fill is wrong), and a broker price is not used to book a close made
    # outside the platform (the last market price is used instead, and said so).
    max_price_deviation: float = Field(0.5, gt=0, le=10)
    # Portfolio factors (integration plan 3.5), each off while null. Fractions of the equity of the account that trades.
    # Sector: gross exposure of the positions in one sector (US stocks, from the SEC industry code) at most this much.
    max_sector_exposure: float | None = Field(None, gt=0, le=10)
    # Beta: net exposure to each benchmark (sum of notional x beta of the US stocks and ETFs held) at most this much in
    # either direction. A stock or ETF whose beta cannot be estimated yet counts with `beta_default`.
    max_beta_exposure: float | None = Field(None, gt=0, le=10)
    beta_benchmarks: list[str] = Field(default_factory=lambda: ["ETF:SPY", "ETF:QQQ"], max_length=5)
    beta_lookback_days: int = Field(250, ge=20, le=2000)
    beta_min_days: int = Field(60, ge=10, le=2000)
    beta_default: float = Field(1.0, ge=0, le=5)
    # Risk budget per strategy: the risk to the stops of all the strategy's positions together at most this much (a
    # position whose stop is unknown counts for risk_per_trade). New positions are sized down to fit, or refused.
    max_risk_per_strategy: float | None = Field(None, gt=0, le=1)
    # block_new_risk: reject risk-increasing orders only (default, never liquidates)
    # cancel_open_orders: additionally cancel working orders
    # flatten_positions: additionally close positions - must be chosen explicitly by an admin
    emergency_policy: Literal["block_new_risk", "cancel_open_orders", "flatten_positions"] = "block_new_risk"


class NotificationSettings(BaseModel):
    # In-app notifications are always recorded. External channels (email, Telegram) receive
    # notifications at or above this severity, except for muted categories.
    external_min_severity: Literal["info", "warning", "critical"] = "warning"
    muted_categories: list[str] = Field(default_factory=list, max_length=50)


class FilterSettings(BaseModel):
    earnings: bool = True
    earnings_days_before: int = Field(2, ge=0, le=20)    # before the expected release (unknown date: an estimate)
    earnings_hours_after: int = Field(24, ge=0, le=240)  # after an actual release
    fundamentals: bool = True                            # long entries in US stocks, daily and weekly strategies
    min_revenue_growth: float = Field(-0.10, ge=-1, le=1)
    max_liabilities_to_equity: float = Field(10.0, gt=0, le=100)  # lenient: banks and insurers carry high liabilities by design
    news: bool = True                                    # live only
    news_pause_minutes: int = Field(60, ge=0, le=1440)
    news_max_symbols: int = Field(3, ge=1, le=50)        # an item tagged with more instruments is market news, not about this one
    # (Filter rules: see quant_ai/filters.py. Defined here so that settings never import trading or AI code.)


class AutopilotSettings(BaseModel):
    """What the platform does by itself. It never sends an order on its own in semi-automatic mode: it prepares
    data, validates strategies and creates proposals; a person still approves each order."""

    enabled: bool = False
    broker_id: str = Field("", max_length=64)  # empty = the first account that can trade
    cycle_minutes: int = Field(15, ge=5, le=1440)
    # The most US stocks and ETFs followed. The universe grows towards it step by step (see `universe_step`), so the
    # machine and the data provider are never asked for everything at once.
    max_instruments: int = Field(200, ge=1, le=200)
    universe_step: int = Field(40, ge=1, le=200)  # instruments added per day, and only while validation keeps up
    strategies: list[str] = Field(default_factory=lambda: ["ema_crossover", "macd", "donchian_breakout", "momentum_breakout", "rsi_reversion",
                                                           "volatility_expansion"], max_length=20)
    timeframes: list[Literal["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]] = Field(default_factory=lambda: ["1d"], max_length=4)
    seed_most_active: bool = True     # add the most traded US stocks to the universe when it is too small
    daily_price_update: bool = True
    live_subscribe: bool = True       # request live prices for instruments with a validated strategy
    # Crypto pairs (quoted in USD, as Alpaca trades them) followed alongside the stocks. Their history and prices come
    # from Alpaca's crypto data, which needs no key. An empty list switches crypto off.
    crypto_pairs: list[str] = Field(default_factory=lambda: ["BTC/USD", "ETH/USD", "SOL/USD", "LTC/USD", "LINK/USD", "AVAX/USD", "DOGE/USD",
                                                             "UNI/USD", "AAVE/USD", "BCH/USD"], max_length=50)
    # Exchange-traded funds always kept in the universe (the "most traded stocks" screen does not reliably include them).
    etfs: list[str] = Field(default_factory=lambda: ["SPY", "QQQ", "IWM", "DIA", "VTI", "EFA", "EEM", "GLD", "TLT", "XLK", "XLF", "XLE"], max_length=100)
    # Live prices for every followed instrument, not only those with a validated strategy. Open positions and working
    # orders always come first.
    live_all_candidates: bool = True
    # How many US stock symbols Alpaca streams over its WebSocket on your plan (30 on the free plan, unlimited on a paid
    # one). The most important instruments stream; the others get their prices by REST requests every few seconds.
    stream_symbol_limit: int = Field(30, ge=1, le=10_000)
    min_price: float = Field(5.0, ge=0)
    min_traded_value: float = Field(20_000_000.0, ge=0)  # 20-day average traded value, quote currency
    # The most validations started in one cycle. The cycle's validation time is the real limit: within it, the cores are
    # kept busy until this many have been started.
    validations_per_cycle: int = Field(500, ge=1, le=2000)
    validation_bars: int = Field(1500, ge=450, le=10_000)  # validate on the most recent bars (about six years of daily data)
    # Intraday timeframes are validated on this many recent bars (20,000 five-minute bars are about a year of sessions).
    intraday_validation_bars: int = Field(20_000, ge=2_000, le=30_000)
    validation_workers: int = Field(0, ge=0, le=32)  # validations run side by side on this many processor cores; 0 = all but one
    # Official intraday bars from Alpaca. The minute refresh keeps every followed instrument current; the history
    # download fetches this many months for the intraday timeframes listed in `timeframes` (0 = never automatically).
    minute_update: bool = True
    intraday_history_months: int = Field(6, ge=0, le=24)
    # Which stock history to validate on: "iex" is the same single-exchange feed the live prices come from (what is
    # tested is what is traded); "sip" is the consolidated tape, 15 minutes delayed, with complete volume.
    intraday_feed: Literal["iex", "sip"] = "iex"
    allow_short: bool = False          # strategies are validated and traded long-only unless this is on
    # Also propose "candidate" setups: profitable on most unseen periods but on too few trades to be validated.
    # Paper accounts only; each proposal says which level of evidence it rests on.
    paper_candidates: bool = True
    require_regime_fit: bool = False   # only propose when the current market regime is one the strategy family is meant for
    # Exploration: also trade setups that FAILED validation but did not lose on unseen data, to measure them in real time.
    # Paper accounts only (the internal one or a broker's paper environment), never real money; off unless switched on.
    exploration: bool = False
    # The validation may choose "no take profit" (exit on the strategy's own signal or the stop). On: every strategy is
    # validated, and traded, with a take profit.
    always_take_profit: bool = False
    # Extra slippage (basis points, adverse) on stop fills in the validation backtests. 0 = off. The measured value is
    # shown in Analytics ("exit slippage", bps per exit reason) for the user to copy here; it is never set by itself.
    validation_stop_slippage_bps: float = Field(0.0, ge=0, le=500)
    # Entry filters from company events and fundamentals (see quant_ai/filters.py). The earnings and fundamentals filters
    # are part of the validation; the news pause applies in live trading only.
    filters: FilterSettings = Field(default_factory=FilterSettings)
    # Who the SEC is told is asking (it requires a name and a contact e-mail). QAT_SEC_USER_AGENT, if set, takes precedence.
    sec_contact: str = Field("QUANT AI TRADER admin@example.com", max_length=200)


class CryptoProfile(BaseModel):
    """Rules applied on top of the strategies' signals for crypto only (see strategies/profile.py). Other instruments are
    never affected. Everything is off unless `enabled` and the rule are on; changing it sends crypto validations back for
    a retest, so the rule traded is the rule tested."""

    enabled: bool = False
    # Regime of the reference instrument on daily bars: close vs EMA, and ADX at least `regime_adx_min` (None: EMA only).
    regime_filter: Literal["off", "trend_only", "disable"] = "off"  # in a strong trend, mean reversion trades with it only, or not at all
    regime_reference: str = Field("CRYPTO:BTC/USD", max_length=64)
    regime_ema: int = Field(200, ge=5, le=400)
    regime_adx_period: int = Field(14, ge=2, le=100)
    regime_adx_min: float | None = Field(25.0, ge=0, le=100)
    # Mean reversion: enter only when the close is at least this many ATR from its mean; exit at the mean and/or after N bars.
    vol_entry: bool = False
    vol_entry_atr: float = Field(1.0, gt=0, le=10)
    mean_period: int = Field(20, ge=2, le=400)
    reversion_exit_at_mean: bool = False
    time_stop_bars: int = Field(0, ge=0, le=10_000)  # 0 = no time stop
    # Trend, momentum, breakout, volatility: a part closed at +x R, an ATR trailing stop on the rest.
    trend_partial: bool = False
    partial_fraction: float = Field(0.5, gt=0, lt=1)
    partial_at_r: float = Field(1.0, gt=0, le=20)
    trailing_atr: float | None = Field(2.0, gt=0, le=20)
    # Breakouts: the signal bar's volume at least `breakout_volume_mult` x its average over `breakout_lookback` bars.
    breakout_confirm: bool = False
    breakout_volume_mult: float = Field(1.5, gt=0, le=20)
    breakout_lookback: int = Field(20, ge=2, le=400)
    # Limit (maker) entries at `maker_offset_bps` better than the signal price; at market after `maker_fallback_bars` bars.
    maker_entries: bool = False
    maker_offset_bps: float = Field(5.0, ge=0, le=500)
    maker_fallback_bars: int = Field(1, ge=1, le=100)

    def signature(self) -> dict | None:
        return self.model_dump() if self.enabled else None


class ResearchAISettings(BaseModel):
    """AI research engine (integration plan 3.1): reads a paper or a text and proposes testable hypotheses. It never
    trades, never promotes a strategy and never runs code it writes: a hypothesis becomes a research experiment, and only
    the platform's validation can move it on. Off by default; every call is counted against the monthly budget."""

    enabled: bool = False
    model: str = Field("claude-opus-5-5", min_length=3, max_length=64)
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    max_tokens: int = Field(16_000, ge=1_000, le=64_000)
    monthly_budget_usd: float = Field(20.0, ge=0, le=10_000)  # no new analysis once this month's calls cost this much
    price_input_per_mtok: float = Field(4.0, ge=0, le=1_000)   # USD per million tokens, for the budget
    price_output_per_mtok: float = Field(20.0, ge=0, le=1_000)
    max_source_mb: float = Field(20.0, gt=0, le=32)             # the API takes PDFs up to 32 MB per request
    max_hypotheses: int = Field(8, ge=1, le=30)
    auto_register: bool = False                               # register every hypothesis as a research experiment at once
    max_validations_per_hypothesis: int = Field(6, ge=1, le=50)


class LifecycleSettings(BaseModel):
    """Strategy lifecycle (research -> experimental -> validated -> paper -> approved; rejected / retired)."""

    min_paper_trades: int = Field(30, ge=1, le=10_000)  # live trades on paper before a strategy can be approved
    review_days: int = Field(90, ge=7, le=730)            # a paper or approved strategy is reviewed again after this
    # When on, real-money accounts take entries only from strategies whose experiment is APPROVED. Off by default:
    # today real-money entries already need validated evidence and a person's approval of every order.
    enforce_for_live: bool = False


class AnalyticsSettings(BaseModel):
    """Measurement of closed trades (see app/analytics). Changes nothing in trading."""

    min_sample: int = Field(30, ge=1, le=10_000)  # below this many trades a group shows "insufficient sample", not a win rate
    # Exits made by hand: the platform keeps following a virtual position until the exit the system would have made.
    shadow_exit_reasons: list[str] = Field(default_factory=lambda: ["closed_at_broker", "closed_by_user"], max_length=10)
    shadow_max_days: int = Field(60, ge=1, le=365)  # a shadow still open after this long is closed at the last price ("expired")
    shadow_same_bar_rule: Literal["stop_first", "target_first"] = "stop_first"  # both levels inside one bar: which one counts
    # Currencies with no exchange rate at the FX source, priced through another one at par. An assumption, shown on each trade.
    fx_aliases: dict[str, str] = Field(default_factory=lambda: {"USDT": "USD", "USDC": "USD"})
    # "The next morning" for the exit comparisons: crypto at this local time; stocks and ETFs at the market open.
    morning_time: str = Field("09:00", pattern=r"^\d{2}:\d{2}$")
    morning_timezone: str = Field("Europe/Rome", max_length=64)
    # Live against validation (analytics drift; information only, it changes nothing in trading): a setup is flagged
    # once it has `drift_min_trades` live trades and their average R is below the validation's out-of-sample average by
    # more than `drift_z` standard errors.
    drift_min_trades: int = Field(10, ge=3, le=1000)
    drift_z: float = Field(1.645, gt=0, le=5)


class UserSettings(BaseModel):
    base_currency: str = Field("EUR", pattern=r"^[A-Z]{3,5}$")
    # No default on purpose: paper accounts cannot start until the user sets this.
    initial_paper_capital: float | None = Field(None, gt=0)
    trading_mode: Literal["manual", "semi_auto", "auto"] = "manual"
    # A proposed order waits this long for a decision, then lapses.
    proposal_ttl_minutes: int = Field(15, ge=1, le=1440)
    # A proposal is void if, when approved, the price has moved by more than this fraction of its stop distance.
    max_entry_drift: float = Field(0.25, gt=0, le=2)
    # When a strategy signals the exit of a position it holds, close it without asking. Closing orders only, and only on
    # paper accounts (the internal one and broker paper accounts); entries keep following the trading mode.
    auto_close_on_exit_signal: bool = False
    # Fractional share quantities for US stocks and ETFs (Alpaca supports them). Without this, a small account cannot
    # hold even one share of an expensive stock, so most instruments would never be traded.
    fractional_shares: bool = False
    # Automatic mode is refused until the user has reviewed the risk limits and ticked this.
    safety_limits_confirmed: bool = False
    fx_conversion_cost_bps: float = Field(5.0, ge=0, le=500)
    # Orders for real-money accounts wait for a human approval even in automatic mode, unless this is switched off.
    live_orders_require_approval: bool = True
    risk: RiskLimits = RiskLimits()
    notifications: NotificationSettings = NotificationSettings()
    autopilot: AutopilotSettings = AutopilotSettings()
    analytics: AnalyticsSettings = AnalyticsSettings()
    lifecycle: LifecycleSettings = LifecycleSettings()
    research_ai: ResearchAISettings = ResearchAISettings()
    crypto_profile: CryptoProfile = CryptoProfile()

    @model_validator(mode="after")
    def _automatic_needs_confirmed_limits(self) -> "UserSettings":
        if self.trading_mode == "auto" and not self.safety_limits_confirmed:
            raise ValueError("Automatic mode needs the safety limits to be reviewed and confirmed first (safety_limits_confirmed)")
        return self


def initial_settings() -> UserSettings:
    """The configuration a new installation starts with. It is ordinary, editable settings (Settings page), not a
    constant in the trading code: 1,000 EUR of virtual capital, semi-automatic mode, 2% risk per trade."""
    return UserSettings(base_currency="EUR", initial_paper_capital=1000.0, trading_mode="semi_auto", risk=RiskLimits(risk_per_trade=0.02),
                        fractional_shares=True)


def load_settings(session: Session) -> UserSettings:
    row = session.get(AppSetting, _KEY)
    if not row:
        return initial_settings()
    value = dict(row.value)
    # Settings saved before the confirmation existed may say "auto" without it. The platform must still start:
    # it falls back to semi-automatic (the safer mode) until the limits are confirmed on the Settings page.
    if value.get("trading_mode") == "auto" and not value.get("safety_limits_confirmed"):
        value["trading_mode"] = "semi_auto"
    # Installations saved before fractional shares existed get them switched on: it only widens what can be traded.
    value.setdefault("fractional_shares", True)
    return UserSettings.model_validate(value)


def save_settings(session: Session, settings: UserSettings) -> UserSettings:
    row = session.get(AppSetting, _KEY)
    if row:
        row.value = settings.model_dump()
    else:
        session.add(AppSetting(key=_KEY, value=settings.model_dump()))
    return settings
