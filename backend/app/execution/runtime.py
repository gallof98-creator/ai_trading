"""Application runtime: wires market data, strategies, risk, portfolio and brokers into one
long-lived trading process with database persistence. Paper and live trading run through the
same TradingEngine; only the registered broker adapters differ."""
from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pandas as pd
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..brokers.base import BrokerAdapter, BrokerError, BrokerManager, is_paper_account
from ..core.config import Settings
from ..core.logging import get_logger
from ..database.base import Database
from ..database.models import (AppSetting, BrokerAccount, FillRow, FxRate, InstrumentRow, OrderRow, RiskEvent, SignalRow,
                               StrategyDeployment)
from ..database.settings_store import UserSettings, load_settings
from ..domain.models import Fill, Order, Side, Signal, TradingMode
from ..domain.models import AssetClass, Instrument
from ..instruments.registry import InstrumentRegistry, default_instruments, make_equity, market_of
from ..market_data.calendars import get_calendar
from ..market_data.fx import STATIC_SOURCE, FxRateProvider, FxRateUnavailable
from ..market_data.quality import DataKind, validate_bars
from ..market_data.sources import Dataset, synthetic_bars
from ..market_data.store import BarStore
from ..market_data.timeframes import TIMEFRAMES, resample, tf_delta
from ..monitoring import audit
from ..monitoring.health import BrokerMonitor, StrategyPerformanceMonitor
from ..notifications.service import Channel, Notifier
from ..paper_trading.broker import SimulatedBroker
from ..portfolio.engine import PortfolioEngine
from ..risk.engine import RiskEngine
from ..risk.models import OrderIntent, RiskEventRecord
from ..signals.engine import SignalEngine
from ..strategies.registry import create_strategy
from .engine import Deployment, Journal, TradingEngine

log = get_logger(__name__)
MANUAL_STRATEGY = "manual:chart"
CACHE_BARS = 5000
REPLAY_WARMUP = 400
REPLAY_MAX = 3000


class RuntimeError_(Exception):
    """A request the runtime refuses, with a message suitable for the user."""


class DbJournal(Journal):
    """Persists the trading record. If the record cannot be written, `failed` is set and the
    runtime halts new risk: trading without an audit trail is not acceptable."""

    def __init__(self, db: Database, notifier: Notifier) -> None:
        super().__init__()
        self.db, self.notifier = db, notifier
        self.failed: str | None = None

    def _write(self, fn: Callable[[Session], None]) -> None:
        try:
            with self.db.session() as session:
                fn(session)
        except Exception as exc:
            self.failed = str(exc)
            log.error("journal_write_failed", error=str(exc))

    def signal(self, signal: Signal) -> None:
        if signal.action.value == "HOLD":
            return
        self._write(lambda s: s.merge(SignalRow(id=signal.id, ts=signal.ts, instrument_id=signal.instrument_id, strategy=signal.strategy,
                                                action=signal.action.value, payload=signal.model_dump(mode="json"))))
        self.notifier.notify(signal.ts, "signal", "info", f"{signal.action.value} signal: {signal.instrument_id} ({signal.strategy}, {signal.timeframe})",
                             f"Price {signal.price:g}; stop distance {signal.stop_distance or 0:g}.")

    def order(self, order: Order) -> None:
        self._write(lambda s: s.merge(OrderRow(
            id=order.id, idempotency_key=order.client_order_id, broker_account_id=order.broker_id, is_simulated=order.is_simulated,
            instrument_id=order.instrument_id, side=order.side.value, qty=order.qty, status=order.status.value,
            broker_order_id=order.broker_order_id, payload=order.model_dump(mode="json"), created_at=order.created_at, updated_at=order.updated_at)))

    def fill(self, fill: Fill, reason: str | None) -> None:
        self._write(lambda s: s.add(FillRow(order_id=fill.order_id, ts=fill.ts, qty=fill.qty, price=fill.price, commission=fill.commission,
                                            commission_currency="quote")))
        self.notifier.notify(fill.ts, "execution", "info", f"Filled: {fill.side.value} {fill.qty:g} {fill.instrument_id} @ {fill.price:g}",
                             f"{reason or 'order'} ({fill.strategy or 'manual'}) at {fill.broker_id}")

    def risk_event(self, event: RiskEventRecord) -> None:
        self._write(lambda s: s.add(RiskEvent(ts=event.ts, kind=event.kind, severity=event.severity, detail=event.detail)))
        if event.kind != "order_rejected":  # rejections are announced by the engine with full order context
            self.notifier.notify(event.ts, "risk", event.severity, f"Risk event: {event.kind.replace('_', ' ')}",
                                 ", ".join(f"{k}={v}" for k, v in event.detail.items()))

    def alert(self, ts: datetime, category: str, severity: str, title: str, body: str = "") -> None:
        self.notifier.notify(ts, category, severity, title, body)


class TradingRuntime:
    def __init__(self, db: Database, settings: Settings, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 channels: list[Channel] | None = None, data_adapter: BrokerAdapter | None = None) -> None:
        self.db, self.settings, self.clock = db, settings, clock
        self.lock = threading.RLock()
        self.process_started = datetime.now(timezone.utc)  # this copy's start (heartbeats tell a restart from two copies)
        self.broker_http_clients: dict[str, object] = {}  # injected HTTP clients (tests), reused on reconnection
        self._broker_outage: dict[str, dict] = {}
        self.registry = InstrumentRegistry()
        for inst in default_instruments():
            self.registry.register(inst)
        self.user_settings = UserSettings()
        self.fx = FxRateProvider(pegs=settings.fx_pegs, max_age=timedelta(days=settings.fx_max_age_days))
        self.brokers = BrokerManager()
        self.notifier = Notifier(db, lambda: self.user_settings.notifications, channels)
        self.journal = DbJournal(db, self.notifier)
        self.portfolio = PortfolioEngine(self.registry, self.brokers, self.fx, self.user_settings.base_currency)
        self.risk = RiskEngine(lambda: self.user_settings.risk, self.journal.risk_event)
        self.engine = TradingEngine(self.registry, self.brokers, self.portfolio, self.risk, self.fx, lambda: self.user_settings.risk,
                                    lambda: TradingMode(self.user_settings.trading_mode), self.journal, self.user_settings.base_currency,
                                    realized_vol=self._realized_vol, approval_required=self._needs_approval, cost_per_unit=self.cost_per_unit,
                                    proposal_ttl=lambda: timedelta(minutes=self.user_settings.proposal_ttl_minutes), wall_clock=clock)
        self.signals = SignalEngine()
        self.store = BarStore()
        self.broker_monitor = BrokerMonitor(self.brokers, self.journal.alert)
        self.performance_monitor = StrategyPerformanceMonitor(self.journal.alert)
        self.data_adapter = data_adapter
        self.deployments: dict[int, Deployment] = {}
        self.bars: dict[tuple[str, str], pd.DataFrame] = {}
        self.kinds: dict[str, str] = {}  # instrument -> data kind currently in use
        self.feed_status: dict[str, str] = {}
        self.replays: dict[str, dict] = {}
        from ..market_data.live import LiveFeed, LiveHub

        self.live_hub = LiveHub(clock, on_bar=self._on_live_bar)
        self.live_hub.describe = self._describe_instrument
        from ..analytics.service import TradeAnalytics

        self.analytics = TradeAnalytics(self)
        self.engine.on_trade_closed = self.analytics.on_trade_closed
        self._wire_measurement()
        self.live = LiveFeed(self.live_hub)
        from ..market_data.intraday import IntradayData
        from ..quant_ai.autopilot import Autopilot

        self.intraday = IntradayData(self)  # official intraday bars: refreshed every minute, history on request
        self.autopilot = Autopilot(self)
        from ..quant_ai.company_data import CompanyData

        self.company = CompanyData(self)
        self._streamed: set[str] = set()  # stocks that use the streaming connection (within the plan's symbol limit)
        self.live_source_factory = None  # test hook: callable(runtime) -> list[(LiveSource, route)]
        self.driven: dict[str, str] = {}  # instrument -> last stored daily bar fed to the engine for global (portfolio) strategies
        # "broker|instrument|strategy" -> the evidence an entry rested on (validated, candidate, exploration), so results
        # are reported per level and exploratory trades never mix with the others.
        self.evidence: dict[str, str] = {}
        self._last_order_poll: datetime | None = None
        self.order_poll_seconds = 10.0
        from ..global_markets.service import GlobalMarkets

        self.engine._auto_exit = self._auto_exit
        self.engine._entry_block = self.entry_block
        self.global_markets = GlobalMarkets(self)
        self.provider_factory = None  # test hook: callable(name, api_key) -> PriceProvider
        self.download = None
        self.download_options: dict = {}
        self.auto_metrics = True  # recompute scanner metrics after each price download
        self.started = False

    def cost_per_unit(self, inst: Instrument, price: float, spread: float | None = None) -> float:
        """Estimated round-trip cost of one unit, in quote currency: spread (the live one when known), slippage and
        commission on both sides, plus currency conversion both ways when the instrument is not in the base currency."""
        r = self.user_settings.risk
        bps = 2 * r.est_slippage_bps + 2 * r.est_commission_bps + (0.0 if spread is not None else r.est_spread_bps)
        if inst.quote_currency != self.portfolio.base:
            bps += 2 * self.user_settings.fx_conversion_cost_bps
        return price * bps / 10_000 + (spread or 0.0)

    # ------------------------------------------------------------------ asset-class profiles (crypto)
    def profile_context(self, instrument_id: str, strategy) -> tuple | None:
        """(profile, strategy family, reference regime on daily bars) when the crypto profile applies to this instrument."""
        prof = self.user_settings.crypto_profile
        if not prof.enabled:
            return None
        try:
            if self.registry.get(instrument_id).asset_class is not AssetClass.CRYPTO:
                return None
        except KeyError:
            return None
        from ..quant_ai.opportunities import family_of

        return prof, family_of(strategy.category), self.reference_regime(prof) if prof.regime_filter != "off" else None

    def profile_signature(self, instrument_id: str) -> dict | None:
        try:
            crypto = self.registry.get(instrument_id).asset_class is AssetClass.CRYPTO
        except KeyError:
            return None
        return self.user_settings.crypto_profile.signature() if crypto else None

    def execution_model_for(self, instrument_id: str):
        """The costs a validation of this instrument is run with: those of the account the Autopilot trades (its fee
        schedule: Alpaca charges no stock commission and 0.25% on crypto), the spread and slippage of the risk settings
        (the same figures position sizing assumes), and the optional extra stop slippage. Before, every validation used
        the built-in defaults whatever the account: 0.1% on crypto (too low for Alpaca) and $1 minimum per stock order
        (too high for small positions at Alpaca)."""
        from ..domain.fees import DEFAULT_COMMISSIONS
        from ..paper_trading.broker import ExecutionModel

        risk = self.user_settings.risk
        commissions = dict(DEFAULT_COMMISSIONS)
        broker = self.autopilot._broker() if getattr(self, "autopilot", None) else None
        if broker:
            try:
                commissions.update(self.brokers.get(broker).fee_schedule() or {})
            except BrokerError as exc:
                log.warning("fee_schedule_unavailable", broker_id=broker, error=str(exc))
        return ExecutionModel(spread_bps=risk.est_spread_bps, slippage_bps=risk.est_slippage_bps, commissions=commissions,
                              stop_slippage_bps=self.user_settings.autopilot.validation_stop_slippage_bps)

    def cost_signature(self, instrument_id: str) -> dict | None:
        """What a validation's costs depend on, for this instrument: a validation run with other costs is redone."""
        from dataclasses import asdict

        try:
            cls = self.registry.get(instrument_id).asset_class.value
        except KeyError:
            return None
        model = self.execution_model_for(instrument_id)
        commission = model.commissions.get(cls)
        return {"spread_bps": model.spread_bps, "slippage_bps": model.slippage_bps, "stop_slippage_bps": model.stop_slippage_bps,
                "commission": asdict(commission) if commission else None}

    def reference_regime(self, prof) -> pd.Series | None:
        """Regime of the reference instrument (bitcoin) on its stored daily bars; recomputed when a new daily bar arrives."""
        from ..strategies.profile import regime_daily

        with self.db.session() as session:
            data = self.store.load(session, prof.regime_reference, "1d")
        if data is None or data.bars.empty:
            return None
        key = (prof.regime_reference, data.bars.index[-1], prof.regime_ema, prof.regime_adx_period, prof.regime_adx_min)
        if getattr(self, "_regime_cache", (None,))[0] != key:
            self._regime_cache = (key, regime_daily(data.bars, prof.regime_ema, prof.regime_adx_period, prof.regime_adx_min))
        return self._regime_cache[1]

    def profile_transform(self, instrument_id: str, strategy, timeframe: str, bars: pd.DataFrame):
        ctx = self.profile_context(instrument_id, strategy)
        if ctx is None:
            return None
        from ..strategies.profile import align_regime, apply_profile

        prof, family, regime = ctx
        return lambda f: apply_profile(f, bars, family, prof, align_regime(regime, f.index, tf_delta(timeframe)), strategy.params.atr_period)

    def _describe_instrument(self, instrument_id: str) -> dict:
        try:
            inst = self.registry.get(instrument_id)
        except KeyError:
            return {}
        return {"currency": inst.quote_currency, "market": market_of(inst)}

    def _auto_exit(self, order: Order) -> bool:
        """Strategy exits close by themselves only if the user switched it on, and only on paper accounts."""
        if not self.user_settings.auto_close_on_exit_signal or self.user_settings.trading_mode == "manual":
            return False
        try:
            adapter = self.brokers.get(order.broker_id)
        except BrokerError:
            return False
        return is_paper_account(adapter)

    @staticmethod
    def evidence_key(broker_id: str, instrument_id: str, strategy: str | None) -> str:
        return f"{broker_id}|{instrument_id}|{strategy or ''}"

    def evidence_of(self, broker_id: str, instrument_id: str, strategy: str | None) -> str:
        """The evidence the strategy trading this slice rests on; "validated" for anything not started by the opportunity scan."""
        return self.evidence.get(self.evidence_key(broker_id, instrument_id, strategy), "validated")

    def lifecycle_refresh(self) -> dict:
        """Every registered strategy has an experiment; experimental ones with a validated setup become validated."""
        from ..quant_ai import lifecycle
        from ..quant_ai import opportunities as opp

        now = self.clock()
        with self.db.session() as session:
            added = lifecycle.ensure_builtin(session, now)
            session.flush()
            promoted = lifecycle.promote_on_evidence(session, opp.validations(session, now), now)
        return {"experiments_registered": len(added), "experiments_validated": len(promoted)}

    def factors_refresh(self, instrument_ids: list[str]) -> dict:
        """Sectors (SEC industry code) and betas to the benchmarks (stored daily bars) of the US stocks and ETFs among
        `instrument_ids` and the open positions, for the risk engine's portfolio-factor limits. Read-only on market data;
        an instrument without enough history keeps no beta (the limit then counts it with beta_default)."""
        from ..domain.models import AssetClass
        from ..market_data.quality import DataKind
        from ..market_data.store import BarStore
        from ..risk.factors import beta, sector_from_sic

        limits = self.user_settings.risk
        held = [k[1] for k, s in self.portfolio.slices.items() if s.qty]
        ids = []
        for iid in dict.fromkeys([*held, *instrument_ids]):
            try:
                inst = self.registry.get(iid)
            except KeyError:
                continue
            if inst.asset_class in (AssetClass.STOCK, AssetClass.ETF):
                ids.append(inst)
        sectors = dict(self.portfolio.sectors)
        for inst in ids:
            if inst.asset_class is AssetClass.STOCK and (name := sector_from_sic(self.company.sic(inst.symbol))):
                sectors[inst.id] = name
        store, closes = BarStore(), {}

        def close_of(iid: str):
            if iid not in closes:
                with self.db.session() as session:
                    ds = store.load(session, iid, "1d", last=limits.beta_lookback_days + 1)
                closes[iid] = ds.bars["close"] if ds is not None and ds.kind is not DataKind.SIMULATED else None
            return closes[iid]

        betas, missing = dict(self.portfolio.betas), []
        if limits.max_beta_exposure is None:  # reading daily bars every cycle only when the limit is on
            self.portfolio.sectors = sectors
            return {"factor_sectors": len(sectors), "factor_betas": "beta limit off"}
        for bench in limits.beta_benchmarks:
            if close_of(bench) is None:
                missing.append(bench)
        for inst in ids:
            mine = close_of(inst.id)
            row = {}
            for bench in limits.beta_benchmarks:
                if inst.id == bench or mine is None or closes.get(bench) is None:
                    continue
                b = beta(mine, closes[bench], limits.beta_lookback_days, limits.beta_min_days)
                if b is not None:
                    row[bench] = b
            if row:
                betas[inst.id] = row
        self.portfolio.sectors, self.portfolio.betas = sectors, betas
        return {"factor_sectors": len(sectors), "factor_betas": len(betas),
                **({"factor_benchmarks_without_daily_bars": missing} if missing else {})}

    def experiment_status(self, strategy: str) -> str | None:
        """The lifecycle status of the experiment a strategy implements (the most advanced one, if several)."""
        from ..database.models import Experiment
        from ..quant_ai.lifecycle import STATES

        with self.db.session() as session:
            statuses = [s for (s,) in session.execute(select(Experiment.status).where(Experiment.strategy == strategy))]
        order = {"approved": 0, "paper": 1, "validated": 2, "experimental": 3, "research": 4, "retired": 5, "rejected": 6}
        return min(statuses, key=lambda s: order.get(s, len(STATES))) if statuses else None

    def entry_block(self, order: Order) -> str | None:
        """Candidate and exploratory setups trade on paper accounts only. Checked when the order is created and again when
        it is approved, so an account switched to real money in between can never receive one."""
        level = self.evidence_of(order.broker_id, order.instrument_id, order.strategy)
        if level in ("candidate", "exploration"):
            try:
                paper = is_paper_account(self.brokers.get(order.broker_id))
            except BrokerError:
                paper = False
            if not paper:
                return f"{level} setups are traded on paper accounts only, never with real money"
        if self.user_settings.lifecycle.enforce_for_live and order.strategy and not order.strategy.startswith("manual"):
            try:
                paper = is_paper_account(self.brokers.get(order.broker_id))
            except BrokerError:
                paper = False
            if not paper and self.experiment_status(order.strategy) != "approved":
                return f"strategy {order.strategy} is not approved (lifecycle): real-money accounts take entries only from approved strategies"
        # Entries of strategies (not the user's own orders) pass the event and fundamentals filters: no new position around
        # quarterly results, right after news about the instrument, or (long, daily strategies) in a company failing the
        # fundamentals checks.
        dep = next((d for d in self.deployments.values() if d.broker_id == order.broker_id and d.instrument_id == order.instrument_id
                    and d.strategy.name == order.strategy), None)
        if dep is None:
            return None
        if order.side is Side.SELL and not self.user_settings.autopilot.allow_short:
            return "short selling is switched off (Autopilot settings): a sell signal only closes long positions"
        try:
            return self.company.live_block(order.instrument_id, self.clock(), order.side is Side.BUY, dep.timeframe)
        except Exception as exc:  # a filter that cannot be evaluated never blocks trading, and says so
            log.error("entry_filter_failed", instrument_id=order.instrument_id, error=str(exc))
            return None

    def _needs_approval(self, order: Order) -> bool:
        """Real-money orders wait for a human unless the user explicitly switched that off. Paper accounts, the internal one
        and a broker's paper environment, follow the trading mode."""
        if not self.user_settings.live_orders_require_approval:
            return False
        try:
            return not is_paper_account(self.brokers.get(order.broker_id))
        except BrokerError:
            return True

    def _realized_vol(self, instrument_id: str) -> float | None:
        """Annualised volatility of the instrument's recent bars, for volatility-adjusted sizing."""
        tf = self._exec_tf(instrument_id)
        frame = self.bars.get((instrument_id, tf)) if tf else None
        if frame is None or len(frame) < 60:
            return None
        import numpy as np

        rets = np.log(frame["close"]).diff().iloc[-250:].dropna()
        return float(rets.std(ddof=1) * np.sqrt(pd.Timedelta(days=365) / tf_delta(tf)))

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        with self.lock, self.db.session() as session:
            self.reload_settings(session)
            for row in session.scalars(select(FxRate)):
                ts = row.ts if row.ts.tzinfo else row.ts.replace(tzinfo=timezone.utc)
                self.fx.add_rate(row.base, row.quote, ts, float(row.rate), row.source)
            for row in session.scalars(select(InstrumentRow).where(InstrumentRow.is_active.is_(True))):
                self.registry.register(Instrument.model_validate(row.spec))
            self._apply_share_lots()
            for account in session.scalars(select(BrokerAccount).where(BrokerAccount.adapter == "paper")):
                state = session.get(AppSetting, f"paper:{account.id}")
                if state is not None:
                    self._attach_paper(account.id, account.currency, state.value)
            for key, target in (("runtime:portfolio", self.portfolio), ("runtime:risk", self.risk), ("runtime:engine", self.engine)):
                saved = session.get(AppSetting, key)
                if saved is not None:
                    target.load_state(saved.value)
            meta = session.get(AppSetting, "runtime:meta")
            if meta is not None:
                self.kinds, self.replays = dict(meta.value.get("kinds", {})), dict(meta.value.get("replays", {}))
                self.driven = dict(meta.value.get("driven", {}))
                self.evidence = dict(meta.value.get("evidence", {}))
            for row in session.scalars(select(StrategyDeployment).where(StrategyDeployment.is_active.is_(True))):
                self._activate(row)
            for iid, tf in {(d.instrument_id, self._exec_tf(d.instrument_id)) for d in self.deployments.values()}:
                ds = self.store.load(session, iid, tf)
                if ds is not None:
                    self.bars[(iid, tf)] = ds.bars.iloc[-CACHE_BARS:]
            saved = session.get(AppSetting, "live:subscriptions")
            live_ids = [i for i in (saved.value.get("instrument_ids", []) if saved else []) if self._known(i)]
            self._streamed = set(saved.value.get("streamed", []) if saved else []) & set(live_ids)
            self.started = True
        try:
            self.ensure_brokers()  # after a restart: positions at external paper accounts get their connection back at once
        except Exception as exc:  # never blocks the start; retried every minute by the Autopilot's housekeeping
            log.error("broker_reconnect_at_start_failed", error=str(exc))
        try:
            self.company.load()
        except Exception as exc:  # stored company data is a convenience: trading starts without it
            log.error("company_data_load_failed", error=str(exc))
        if live_ids and self.settings.live_feed_autostart:
            self.configure_live()
            self.live.subscribe([self.registry.get(i) for i in live_ids])

    def reload_settings(self, session: Session) -> None:
        self.user_settings = load_settings(session)
        self._apply_share_lots()
        self.fx.conversion_cost_bps = self.user_settings.fx_conversion_cost_bps
        self.portfolio.base = self.engine.base = self.user_settings.base_currency
        self._wire_measurement()

    def _wire_measurement(self) -> None:
        """What closed trades are measured with: the cost model of the risk settings (spread / 2 + slippage per side), the
        timeframe of the strategy behind a position, and the currency aliases of the analytics settings."""
        risk = self.user_settings.risk
        self.portfolio.cost_bps = lambda inst: risk.est_spread_bps / 2 + risk.est_slippage_bps
        self.portfolio.dust_max_value = risk.dust_max_value
        self.portfolio.fx_aliases = dict(self.user_settings.analytics.fx_aliases)

        def timeframe_of(key) -> str | None:
            return next((d.timeframe for d in self.deployments.values() if (d.broker_id, d.instrument_id, d.strategy.name) == key), None)

        self.portfolio.timeframe_of = timeframe_of

        def evidence_of(key) -> str:
            if str(key[2]).startswith("manual"):
                return "manual"  # opened by a person (chart, broker app): no validation behind it
            # Only the opportunity scan records a level. A strategy a person deployed is "deployment": not assumed validated
            # here (entry_block keeps treating it as validated, which is the cautious rule for gating, not for statistics).
            return self.evidence.get(self.evidence_key(*key)) or "deployment"

        self.portfolio.evidence_of = evidence_of

    FRACTION = 0.0001  # smallest share quantity when fractional shares are on

    def _apply_share_lots(self) -> None:
        """US stocks and ETFs trade in fractions of a share when the user allows it, otherwise in whole shares."""
        lot = self.FRACTION if self.user_settings.fractional_shares else 1.0
        for inst in self.registry.all():
            if inst.asset_class in (AssetClass.STOCK, AssetClass.ETF) and market_of(inst) == "US" and inst.lot_size in (1.0, self.FRACTION) and inst.lot_size != lot:
                self.registry.register(inst.model_copy(update={"lot_size": lot, "min_qty": lot}))

    def instance_key(self) -> str:
        """This running copy of the platform: host (the container) and process."""
        import os
        import socket

        return f"instance:{socket.gethostname()[:40]}:{os.getpid()}"

    def persist(self) -> None:
        def write(session: Session) -> None:
            # Heartbeat of this copy of the platform. Two copies writing to one database (or trading one account) corrupt
            # each other's books; the health report lists every copy seen recently (see /api/system/instances).
            heartbeat = {self.instance_key(): {"seen": datetime.now(timezone.utc).isoformat(), "started": self.process_started.isoformat()}}
            values = {**heartbeat, "runtime:portfolio": self.portfolio.to_state(), "runtime:risk": self.risk.to_state(), "runtime:engine": self.engine.to_state(),
                      "runtime:meta": {"kinds": self.kinds, "replays": self.replays, "driven": self.driven, "evidence": self.evidence}}
            for adapter in self.brokers.all():
                if isinstance(adapter, SimulatedBroker):
                    values[f"paper:{adapter.broker_id}"] = adapter.to_state()
                elif hasattr(adapter, "to_state") and adapter.to_state():
                    values[f"broker_state:{adapter.broker_id}"] = adapter.to_state()
            for key, value in values.items():
                row = session.get(AppSetting, key)
                if row is None:
                    session.add(AppSetting(key=key, value=value))
                else:
                    row.value = value

        self.journal._write(write)
        self._check_journal()

    def _check_journal(self) -> None:
        if self.journal.failed and not self.risk.kill_switch_on:
            reason = "trading record could not be saved to the database"
            self.journal.failed = None
            self.engine.engage_kill_switch(reason, "system", self.clock())
            self.notifier.notify(self.clock(), "system", "critical", "Trading halted: database unavailable", reason)

    # ------------------------------------------------------------------ FX
    def add_fx_rate(self, base: str, quote: str, rate: float, source: str, actor: str, ts: datetime | None = None) -> None:
        ts = ts or self.clock()
        with self.lock, self.db.session() as session:
            existing = session.scalar(select(FxRate).where(FxRate.base == base, FxRate.quote == quote, FxRate.source == source, FxRate.ts == ts))
            if existing is not None:
                if abs(float(existing.rate) - rate) > 1e-12:
                    raise RuntimeError_(f"A different {base}/{quote} rate from '{source}' is already recorded for {ts.isoformat()}")
                return  # identical observation already stored
            session.add(FxRate(base=base, quote=quote, ts=ts, rate=rate, source=source))
            audit.record(session, actor, "fx.rate_added", base=base, quote=quote, rate=rate, source=source, ts=ts.isoformat())
            session.flush()  # the database accepts it before the in-memory provider learns it
            self.fx.add_rate(base, quote, ts, rate, source)

    def fx_rates(self) -> list[dict]:
        now, out = self.clock(), []
        currencies = {i.quote_currency for i in self.registry.all()} | {a.get_account_balance().currency for a in self.brokers.all()}
        for ccy in sorted(currencies - {self.portfolio.base}):
            try:
                q = self.fx.quote(ccy, self.portfolio.base, now)
                out.append({"currency": ccy, "rate": q.rate, "ts": q.ts.isoformat(), "source": q.source, "available": True})
            except FxRateUnavailable as exc:
                out.append({"currency": ccy, "available": False, "error": str(exc)})
        return out

    # ------------------------------------------------------------------ paper accounts
    def _attach_paper(self, account_id: str, currency: str, state: dict | None, capital: float | None = None) -> SimulatedBroker:
        broker = SimulatedBroker(account_id, self.registry, self.fx, capital or state["initial_cash"], currency)
        if state is not None:
            broker.load_state(state)
        broker.connect()
        broker.map_all_instruments()
        self.brokers.register(broker)
        return broker

    def create_paper_account(self, account_id: str, label: str, actor: str) -> dict:
        with self.lock, self.db.session() as session:
            capital = self.user_settings.initial_paper_capital
            if capital is None:
                raise RuntimeError_("Set the initial paper capital in Settings before creating a paper account")
            if session.get(BrokerAccount, account_id) is not None:
                raise RuntimeError_(f"Broker account {account_id} already exists")
            currency = self.user_settings.base_currency
            session.add(BrokerAccount(id=account_id, adapter="paper", label=label, is_live=False, currency=currency, config={}))
            broker = self._attach_paper(account_id, currency, None, capital)
            session.add(AppSetting(key=f"paper:{account_id}", value=broker.to_state()))
            audit.record(session, actor, "paper.account_created", account_id=account_id, capital=capital, currency=currency)
            return {"id": account_id, "currency": currency, "initial_capital": capital}

    def reset_paper_account(self, account_id: str, confirmation: str, actor: str) -> None:
        """Wipes a paper account back to the configured starting capital. Requires typing the account id."""
        with self.lock:
            broker = self.brokers.get(account_id)
            if not isinstance(broker, SimulatedBroker):
                raise RuntimeError_("Only paper accounts can be reset")
            if confirmation != account_id:
                raise RuntimeError_("Confirmation does not match the account id; nothing was reset")
            capital = self.user_settings.initial_paper_capital
            if capital is None:
                raise RuntimeError_("Set the initial paper capital in Settings first")
            now = self.clock()
            broker.reset(capital)
            for key in [k for k in self.portfolio.slices if k[0] == account_id]:
                del self.portfolio.slices[key]
                self.engine.protections.pop(key, None)
            self.portfolio.trades = [t for t in self.portfolio.trades if t.broker_id != account_id]
            self.portfolio.equity_curve, self.portfolio.exposure_curve = [], []
            self.portfolio.peak_equity = self.portfolio.day_start_equity = None
            self.portfolio._day = None
            self.portfolio._contrib = None
            for approval_id in [a.id for a in self.engine.approvals.values() if a.order.broker_id == account_id]:
                self.engine.resolve_approval(approval_id, False, f"{actor}:reset", now)
            for o in [o for o in self.engine.orders.values() if o.broker_id == account_id and o.is_open]:
                self.engine._record(o.model_copy(update={"status": "cancelled", "reason": f"{o.reason or ''} | account reset".strip(" |"), "updated_at": now}))
            self.portfolio.reconcile()
            with self.db.session() as session:
                audit.record(session, actor, "paper.account_reset", account_id=account_id, capital=capital)
            self.persist()

    def connect_broker(self, account_id: str, actor: str, exchange_factory: Callable | None = None, ib=None, http_client=None) -> dict:
        """Connect a CCXT or IBKR account. Without live authorization: testnet / paper gateway only."""
        from ..brokers.ccxt_adapter import CcxtAdapter
        from ..brokers.ibkr_adapter import IbkrAdapter
        from ..database.models import BrokerSymbol
        from ..live_trading.gate import authorize_live_trading
        from ..security.credentials import load_credentials
        from ..security.vault import CredentialVault, VaultError

        with self.lock, self.db.session() as session:
            row = session.get(BrokerAccount, account_id)
            if row is None or row.adapter == "paper":
                raise RuntimeError_("Unknown external broker account")
            if any(a.broker_id == account_id for a in self.brokers.all()):
                raise RuntimeError_(f"{account_id} is already connected")
            try:
                authorization = authorize_live_trading(self.settings) if row.is_live else None
            except PermissionError as exc:
                raise RuntimeError_(str(exc)) from None
            try:
                creds = load_credentials(session, CredentialVault(self.settings.credential_key), account_id)
            except LookupError:
                creds = {}
            except VaultError as exc:
                raise RuntimeError_(str(exc)) from None
            for sym in session.scalars(select(BrokerSymbol).where(BrokerSymbol.broker_account_id == account_id)):
                self.registry.map_symbol(account_id, sym.instrument_id, sym.broker_symbol)
            if row.adapter == "ccxt":
                import ccxt

                exchange_id = row.config.get("exchange", "")
                if exchange_factory is None and not hasattr(ccxt, exchange_id):
                    raise RuntimeError_(f"Unknown CCXT exchange {exchange_id!r}; set config.exchange (e.g. binance, bybit)")
                options = {"apiKey": creds.get("api_key"), "secret": creds.get("api_secret"), "password": creds.get("passphrase"),
                           "options": {"defaultType": row.config.get("market_type", "spot")}}
                exchange = (exchange_factory or getattr(ccxt, exchange_id))({k: v for k, v in options.items() if v})
                adapter: BrokerAdapter = CcxtAdapter(account_id, self.registry, exchange, row.currency, authorization)
            elif row.adapter == "alpaca":
                from ..brokers.alpaca_adapter import AlpacaAdapter

                saved = session.get(AppSetting, f"broker_state:{account_id}")
                capital = row.config.get("virtual_capital", self.user_settings.initial_paper_capital)
                capital_fx = None
                if capital and not saved:
                    try:  # the rate at which the virtual capital is converted into the account currency, recorded once
                        capital_fx = self.fx.quote(self.portfolio.base, row.currency, self.clock()).rate
                    except FxRateUnavailable as exc:
                        raise RuntimeError_(f"An exchange rate {self.portfolio.base}->{row.currency} is needed to set up the virtual capital: {exc}") from None
                adapter = AlpacaAdapter(account_id, self.registry, creds.get("api_key", ""), creds.get("api_secret", ""), virtual_capital=capital,
                                        capital_fx=capital_fx, authorization=authorization, client=http_client, state=saved.value if saved else None)
            else:
                adapter = IbkrAdapter(account_id, self.registry, ib=ib, host=row.config.get("host", "127.0.0.1"), port=int(row.config.get("port", 7497)),
                                      client_id=int(row.config.get("client_id", 1)), account_currency=row.currency, authorization=authorization)
            try:
                adapter.connect()
            except Exception as exc:  # network, credentials, gateway not running
                raise RuntimeError_(f"Could not connect {account_id}: {exc}") from None
            self.brokers.register(adapter)
            self.one_instrument_per_symbol(account_id)
            if http_client is not None:
                self.broker_http_clients[account_id] = http_client  # reused when the account has to be connected again
            audit.record(session, actor, "broker.connected", broker_account_id=account_id, is_live=row.is_live,
                         trading_enabled=adapter.capabilities.trading_enabled)
            return {"id": account_id, "connected": True, "capabilities": adapter.capabilities.to_dict()}

    def connect_data_exchange(self, exchange_id: str) -> None:
        """Public (keyless) CCXT connection used only for market data; it can never place orders."""
        import ccxt

        from ..brokers.ccxt_adapter import CcxtAdapter

        if not hasattr(ccxt, exchange_id):
            log.error("unknown_market_data_exchange", exchange=exchange_id)
            return
        adapter = CcxtAdapter(f"data-{exchange_id}", self.registry, getattr(ccxt, exchange_id)())
        try:
            adapter.exchange.enableRateLimit = True
            adapter.exchange.load_markets()
            adapter.connect_data_only()
            self.data_adapter = adapter
        except Exception as exc:
            log.error("market_data_exchange_unavailable", exchange=exchange_id, error=str(exc))

    def one_instrument_per_symbol(self, broker_id: str) -> list[str]:
        """At an external account, one broker symbol must belong to one instrument: two (STOCK:TQQQ and ETF:TQQQ, both
        "TQQQ" at Alpaca) share the broker's single position, and each sees the other's trades as changes made outside the
        platform. The instrument holding positions there keeps the symbol (else the ETF, else the first); if both hold
        positions, a critical alert asks a person to sort them out. Returns the instruments unmapped."""
        groups: dict[str, list[str]] = {}
        for inst in self.registry.all():
            if self.registry.is_mapped(broker_id, inst.id):
                groups.setdefault(self.registry.to_broker(broker_id, inst.id), []).append(inst.id)
        dropped: list[str] = []
        for symbol, ids in groups.items():
            if len(ids) < 2:
                continue
            held = [i for i in ids if any(k[0] == broker_id and k[1] == i for k in self.portfolio.slices)]
            if len(held) > 1:
                self.notifier.notify(self.clock(), "reconciliation", "critical", f"{symbol} at {broker_id} is held under {len(held)} instruments",
                                     f"{', '.join(held)} share one position at the broker. Close all but one of them, then remove the duplicate instrument.")
                continue
            keep = held[0] if held else next((i for i in ids if i.startswith("ETF:")), ids[0])
            for other in ids:
                if other != keep:
                    self.registry.unmap(broker_id, other)
                    dropped.append(other)
            log.warning("duplicate_broker_symbol", broker_id=broker_id, symbol=symbol, kept=keep, unmapped=[i for i in ids if i != keep])
        return dropped

    def ensure_brokers(self) -> list[str]:
        """Connect again the external accounts the books still need (positions there, or a saved account state) that are
        not connected, typically after a restart: until then no stop, target or close can reach them. Paper accounts are
        reconnected (one attempt per minute while it fails, with one critical alert per outage); a live account never is,
        and raises a critical alert instead. Returns the accounts connected now."""
        if not self.settings.broker_autoconnect:
            return []
        connected_now: list[str] = []
        present = {a.broker_id for a in self.brokers.all()}
        with self.db.session() as session:
            rows = [(r.id, r.is_live) for r in session.scalars(select(BrokerAccount).where(BrokerAccount.adapter != "paper"))]
            saved = {account_id for account_id, _ in rows if session.get(AppSetting, f"broker_state:{account_id}") is not None}
        now = self.clock()
        for account_id, is_live in rows:
            if account_id in present:
                self._broker_outage.pop(account_id, None)
                continue
            if not (account_id in saved or any(k[0] == account_id for k in self.portfolio.slices)):
                continue  # never used: nothing depends on it
            outage = self._broker_outage.setdefault(account_id, {"since": now, "alerted": False, "last_try": None})
            if is_live:
                if not outage["alerted"]:
                    outage["alerted"] = True
                    self.notifier.notify(now, "broker", "critical", f"Live account {account_id} is not connected",
                                         "Real-money accounts are never reconnected automatically. Until a person connects it (Brokers page), no "
                                         "stop, target or close can reach its positions.")
                continue
            if outage["last_try"] is not None and (now - outage["last_try"]).total_seconds() < 60:
                continue
            outage["last_try"] = now
            try:
                self.connect_broker(account_id, "system:reconnect", http_client=self.broker_http_clients.get(account_id))
            except RuntimeError_ as exc:
                log.warning("broker_reconnect_failed", broker_id=account_id, error=str(exc))
                if not outage["alerted"]:
                    outage["alerted"] = True
                    self.notifier.notify(now, "broker", "critical", f"Broker {account_id} is not connected",
                                         f"Reconnecting failed ({exc}); tried again every minute. Until it succeeds no stop, target or close can "
                                         f"reach the positions held there.")
                continue
            self._broker_outage.pop(account_id, None)
            connected_now.append(account_id)
            self.notifier.notify(now, "broker", "info", f"Broker {account_id} connected again", "after a restart or an outage")
        return connected_now

    def disconnect_broker(self, account_id: str, actor: str) -> None:
        with self.lock:
            adapter = self.brokers.get(account_id)
            if isinstance(adapter, SimulatedBroker):
                raise RuntimeError_("Paper accounts are always available")
            if any(k[0] == account_id for k in self.portfolio.slices):
                raise RuntimeError_("This account holds open positions tracked by the platform; close them before disconnecting")
            adapter.disconnect()
            self.brokers.remove(account_id)
            with self.db.session() as session:
                audit.record(session, actor, "broker.disconnected", broker_account_id=account_id)

    def broker_status(self) -> list[dict]:
        with self.lock:
            connected = self.broker_monitor.check(self.clock())
            out = []
            for adapter in self.brokers.all():
                caps = adapter.capabilities
                entry = {"id": adapter.broker_id, "connected": connected[adapter.broker_id], "is_simulated": caps.is_simulated,
                         "capabilities": caps.to_dict(), "environment": getattr(adapter, "environment", "paper" if caps.is_simulated else "external")}
                if hasattr(adapter, "broker_account") and connected[adapter.broker_id]:
                    try:  # the broker's own figures, kept apart from the virtual capital the platform trades
                        entry["broker_account"] = adapter.broker_account()
                        entry["virtual"] = {k: adapter.state.get(k) for k in ("virtual_capital_base", "capital_fx", "virtual_start", "linked_at")} if adapter.state else None
                    except BrokerError as exc:
                        entry["broker_account_error"] = str(exc)
                out.append(entry)
            if self.data_adapter is not None:
                out.append({"id": self.data_adapter.broker_id, "connected": self.data_adapter.is_connected(), "is_simulated": False,
                            "capabilities": self.data_adapter.capabilities.to_dict() if self.data_adapter.is_connected() else None, "data_only": True})
            return out

    # ------------------------------------------------------------------ instruments
    def add_instruments(self, tickers: list[str], market: str, asset_class: str, actor: str) -> dict:
        """Add stocks or ETFs to the universe. Returns which ids were created, already known or invalid."""
        out: dict[str, list] = {"created": [], "existing": [], "invalid": []}
        with self.lock, self.db.session() as session:
            for ticker in dict.fromkeys(t for t in tickers if t.strip()):
                try:
                    if asset_class == "crypto":
                        pair = ticker.strip().upper()
                        base, _, quote = pair.partition("/")
                        if not (base.isalnum() and quote.isalnum() and 2 <= len(base) <= 10 and 3 <= len(quote) <= 5):
                            raise ValueError("a crypto pair looks like BTC/USD")
                        inst = Instrument(id=f"CRYPTO:{pair}", asset_class=AssetClass.CRYPTO, symbol=pair, base_currency=base, quote_currency=quote,
                                          calendar="24x7", tick_size=0.01, lot_size=0.00001, min_qty=0.00001)
                    else:
                        inst = make_equity(ticker, market, AssetClass(asset_class))
                except ValueError as exc:
                    out["invalid"].append({"ticker": ticker, "reason": str(exc)})
                    continue
                try:
                    self.registry.get(inst.id)
                    out["existing"].append(inst.id)
                    continue
                except KeyError:
                    pass
                if inst.asset_class in (AssetClass.STOCK, AssetClass.ETF):
                    # The same listing under the other class (a fund listed as a stock by a most-active list): one instrument only.
                    twin = make_equity(ticker, market, AssetClass.ETF if inst.asset_class is AssetClass.STOCK else AssetClass.STOCK)
                    try:
                        self.registry.get(twin.id)
                        out["existing"].append(twin.id)
                        continue
                    except KeyError:
                        pass
                self.registry.register(inst)
                session.add(InstrumentRow(id=inst.id, asset_class=inst.asset_class.value, spec=inst.model_dump(mode="json"), is_active=True))
                out["created"].append(inst.id)
            for adapter in self.brokers.all():
                if isinstance(adapter, SimulatedBroker):
                    adapter.map_all_instruments()
                elif hasattr(adapter, "map_instruments"):  # external accounts that list their tradable symbols (Alpaca)
                    adapter.map_instruments()
            self._apply_share_lots()
            if out["created"]:
                audit.record(session, actor, "instruments.added", market=market, count=len(out["created"]), ids=out["created"][:200])
        return out

    def remove_instrument(self, instrument_id: str, actor: str) -> None:
        """Remove a user-added instrument together with its stored bars. Built-in instruments stay."""
        with self.lock, self.db.session() as session:
            row = session.get(InstrumentRow, instrument_id)
            if row is None:
                raise RuntimeError_("Only instruments you added can be removed")
            if session.scalar(select(StrategyDeployment).where(StrategyDeployment.instrument_id == instrument_id)) is not None:
                raise RuntimeError_("A strategy is deployed on this instrument; delete the deployment first")
            if any(k[1] == instrument_id for k in self.portfolio.slices):
                raise RuntimeError_("There is an open position in this instrument")
            self.store.delete_series(session, instrument_id)
            session.delete(row)
            self.registry.unregister(instrument_id)
            self.kinds.pop(instrument_id, None)
            for key in [k for k in self.bars if k[0] == instrument_id]:
                del self.bars[key]
            audit.record(session, actor, "instruments.removed", instrument_id=instrument_id)

    # ------------------------------------------------------------------ data providers
    PROVIDERS = ("alpaca", "tiingo", "alphavantage", "eodhd")
    # Keys stored here but used elsewhere: the global catalog (finnhub, openfigi) and the data platform
    # (fred, fmp, coingecko; for "sec" the stored value is the User-Agent the SEC asks for).
    EXTRA_KEYS = ("finnhub", "openfigi", "fred", "fmp", "coingecko", "sec")

    def _provider_credentials(self, name: str) -> tuple[dict, str] | None:
        """({api_key, api_secret?}, where it comes from) for a provider, or None. A stored key takes precedence over the environment."""
        from ..security.vault import CredentialVault

        with self.db.session() as session:
            row = session.get(AppSetting, f"provider:{name}")
            if row is not None:
                return CredentialVault(self.settings.credential_key).decrypt(row.value["ciphertext"]), "stored"
            if name == "alpaca":  # one key for everything: the credentials of a linked Alpaca account also serve market data
                from ..security.credentials import load_credentials

                for account in session.scalars(select(BrokerAccount).where(BrokerAccount.adapter == "alpaca").order_by(BrokerAccount.is_live)):
                    try:
                        creds = load_credentials(session, CredentialVault(self.settings.credential_key), account.id)
                    except LookupError:
                        continue
                    if creds.get("api_key") and creds.get("api_secret"):
                        return {"api_key": creds["api_key"], "api_secret": creds["api_secret"]}, f"broker account {account.id}"
        env_key = getattr(self.settings, f"{name}_api_key", "")
        if not env_key:
            return None
        return {"api_key": env_key, "api_secret": getattr(self.settings, f"{name}_api_secret", "")}, "environment"

    def alpaca_credentials(self) -> list[tuple[dict, str]]:
        """Every Alpaca key stored on this installation, with where it is stored: the data-provider key first, then the keys
        of linked Alpaca accounts (paper before live)."""
        from ..security.credentials import load_credentials
        from ..security.vault import CredentialVault

        out: list[tuple[dict, str]] = []
        vault = CredentialVault(self.settings.credential_key)
        with self.db.session() as session:
            row = session.get(AppSetting, "provider:alpaca")
            if row is not None:
                out.append((vault.decrypt(row.value["ciphertext"]), "Markets data-provider key"))
            for account in session.scalars(select(BrokerAccount).where(BrokerAccount.adapter == "alpaca").order_by(BrokerAccount.is_live)):
                try:
                    creds = load_credentials(session, vault, account.id)
                except LookupError:
                    continue
                if creds.get("api_key") and creds.get("api_secret"):
                    out.append(({"api_key": creds["api_key"], "api_secret": creds["api_secret"]}, f"broker account {account.id}"))
        seen, unique = set(), []
        for creds, src in out:
            if creds["api_key"] not in seen:
                seen.add(creds["api_key"])
                unique.append((creds, src))
        return unique

    def _provider_key(self, name: str) -> tuple[str, str] | None:
        found = self._provider_credentials(name)
        return (found[0]["api_key"], found[1]) if found else None

    def provider_usage(self, name: str) -> dict:
        """Requests and distinct symbols sent to a provider today and this month (kept so free-plan quotas are visible)."""
        now = self.clock()
        with self.db.session() as session:
            row = session.get(AppSetting, f"provider_usage:{name}")
            usage = dict(row.value) if row else {}
        day, month = now.date().isoformat(), now.strftime("%Y-%m")
        return {"requests_today": usage.get("requests", 0) if usage.get("day") == day else 0,
                "requests_this_month": usage.get("month_requests", 0) if usage.get("month") == month else 0,
                "symbols_this_month": len(usage.get("symbols", [])) if usage.get("month") == month else 0}

    def _record_usage(self, name: str, requests: int, instrument_ids: list[str]) -> None:
        now = self.clock()
        day, month = now.date().isoformat(), now.strftime("%Y-%m")

        def write(session: Session) -> None:
            row = session.get(AppSetting, f"provider_usage:{name}")
            usage = dict(row.value) if row else {}
            if usage.get("month") != month:
                usage.update(month=month, month_requests=0, symbols=[])
            if usage.get("day") != day:
                usage.update(day=day, requests=0)
            usage["requests"] += requests
            usage["month_requests"] += requests
            usage["symbols"] = sorted(set(usage["symbols"]) | set(instrument_ids))
            if row is None:
                session.add(AppSetting(key=f"provider_usage:{name}", value=usage))
            else:
                row.value = usage

        self.journal._write(write)

    def provider_status(self) -> list[dict]:
        from ..market_data.providers import PROVIDER_CLASSES
        from ..security.vault import VaultError

        out = []
        for name in self.PROVIDERS:
            if not self.settings.provider_enabled(name):
                continue
            cls = PROVIDER_CLASSES[name]
            info = {"name": name, "label": cls.label, "markets": sorted(cls.markets), "listing_markets": sorted(cls.listing_markets),
                    "pricing": cls.pricing, "signup_url": cls.signup_url, "seconds_per_request": cls.min_interval,
                    "needs_secret": cls.needs_secret, "symbols_per_request": cls.bulk_size, "usage": self.provider_usage(name),
                    "configured": False, "key_hint": None, "source": None}
            try:
                found = self._provider_key(name)
                if found:
                    info.update(configured=True, key_hint=f"…{found[0][-4:]}", source=found[1])
            except VaultError as exc:
                info["error"] = str(exc)
            out.append(info)
        return out

    def set_provider_key(self, name: str, api_key: str | None, actor: str, api_secret: str = "") -> None:
        """Store (encrypted) or remove a data-provider API key."""
        from ..security.vault import CredentialVault, VaultError

        if name not in self.PROVIDERS + self.EXTRA_KEYS:
            raise RuntimeError_(f"Unknown data provider {name}")
        with self.lock, self.db.session() as session:
            row = session.get(AppSetting, f"provider:{name}")
            if api_key is None:
                if row is not None:
                    session.delete(row)
                audit.record(session, actor, "provider.key_removed", provider=name)
                return
            try:
                value = {"ciphertext": CredentialVault(self.settings.credential_key).encrypt({"api_key": api_key, "api_secret": api_secret})}
            except VaultError as exc:
                raise RuntimeError_(str(exc)) from None
            if row is None:
                session.add(AppSetting(key=f"provider:{name}", value=value))
            else:
                row.value = value
            audit.record(session, actor, "provider.key_stored", provider=name, key_hint=api_key[-4:])

    def _provider(self, name: str):
        from ..market_data.providers import PROVIDER_CLASSES
        from ..security.vault import VaultError

        if name not in self.PROVIDERS:
            raise RuntimeError_(f"Unknown data provider {name}")
        if not self.settings.provider_enabled(name):
            raise RuntimeError_(f"The {name} data source is switched off on this installation. Alpaca is the active source (QAT_ENABLED_PROVIDERS).")
        try:
            found = self._provider_credentials(name)
        except VaultError as exc:
            raise RuntimeError_(str(exc)) from None
        if found is None:
            raise RuntimeError_(f"No API key is configured for {PROVIDER_CLASSES[name].label}. Add it under Markets → Data providers.")
        creds = found[0]
        if self.provider_factory is not None:
            return self.provider_factory(name, creds["api_key"])
        cls = PROVIDER_CLASSES[name]
        try:
            if name == "alpaca":
                others = [(c["api_key"], c["api_secret"], src) for c, src in self.alpaca_credentials() if c["api_key"] != creds["api_key"]]
                return cls(creds["api_key"], creds.get("api_secret", ""), base_url=self.settings.alpaca_base_url, trading_url=self.settings.alpaca_trading_url,
                           source="Markets data-provider key" if found[1] == "stored" else found[1], alternatives=others)
            if cls.needs_secret:
                return cls(creds["api_key"], creds.get("api_secret", ""), base_url=getattr(self.settings, f"{name}_base_url"))
            return cls(creds["api_key"], base_url=getattr(self.settings, f"{name}_base_url"))
        except Exception as exc:
            raise RuntimeError_(str(exc)) from None

    def test_provider(self, name: str) -> dict:
        """One real request for a well-known symbol, so the user can confirm key, plan and data format."""
        from datetime import date, timedelta

        from ..market_data.providers import ProviderError

        provider = self._provider(name)
        try:
            ds = provider.daily_bars(self.registry.get("STOCK:AAPL"), date.today() - timedelta(days=30), date.today())
        except ProviderError as exc:
            return {"ok": False, "message": str(exc)}
        clean, report = validate_bars(ds.bars, "1d", get_calendar("XNYS"))
        last = clean.iloc[-1]
        message = f"Stocks: {len(clean)} daily bars for AAPL, latest {clean.index[-1].date()} close {last.close:.2f}."
        if "CRYPTO" in provider.markets:
            from ..domain.models import AssetClass

            btc = Instrument(id="CRYPTO:BTC/USD", asset_class=AssetClass.CRYPTO, symbol="BTC/USD", base_currency="BTC", quote_currency="USD",
                             calendar="24x7", tick_size=0.01, lot_size=0.00001, min_qty=0.00001)
            try:
                c = provider.daily_bars(btc, date.today() - timedelta(days=10), date.today()).bars
                message += f" Crypto: {len(c)} daily bars for BTC/USD, latest {c.index[-1].date()} close {c['close'].iloc[-1]:.2f}."
            except ProviderError as exc:
                message += f" Crypto: {exc}"
        notes = list(getattr(provider, "notes", []))
        return {"ok": True, "message": " ".join([message, *notes]), "notes": notes,
                "bars": len(clean), "last_date": clean.index[-1].date().isoformat(), "last_close": float(last.close)}

    def import_symbols(self, name: str, market: str, kinds: list[str], actor: str, limit: int | None = None) -> dict:
        """Add every listed stock/ETF of a market from the provider's symbol list."""
        from ..market_data.providers import ProviderError

        provider = self._provider(name)
        if market not in provider.listing_markets:
            raise RuntimeError_(f"{provider.label} cannot list the symbols of this market")
        try:
            listed = provider.list_symbols(market)
        except ProviderError as exc:
            raise RuntimeError_(str(exc)) from None
        out = {"listed": len(listed), "created": 0, "existing": 0, "invalid": 0}
        for kind in ("stock", "etf", "crypto"):
            if kind not in kinds and not (kind == "crypto" and market == "CRYPTO"):
                continue
            tickers = [r["ticker"] for r in listed if r["type"] == kind]
            if limit:
                tickers = tickers[:limit]
            if not tickers:
                continue
            result = self.add_instruments(tickers, "" if kind == "crypto" else market, kind, actor)
            for key in ("created", "existing", "invalid"):
                out[key] += len(result[key])
        return out

    def _store_download(self, inst: Instrument, dataset: Dataset, mode: str = "full") -> int:
        from ..market_data.providers import NeedsFullHistory

        clean, _ = validate_bars(dataset.bars, "1d", get_calendar(inst.calendar))
        if clean.empty:
            raise ValueError("no valid bars")
        if self.kinds.get(inst.id) == DataKind.SIMULATED.value:
            raise ValueError("a simulated replay is using this instrument")
        with self.db.session() as session:
            existing = {c["timeframe"]: c for c in self.store.coverage_for(session, inst.id)}.get("1d")
            if existing is not None and existing["kind"] == DataKind.SIMULATED.value:
                raise ValueError("holds simulated data; remove it first")
            if mode == "update" and existing is not None:
                stored = self.store.load(session, inst.id, "1d", start=clean.index[0])
                overlap = clean.index.intersection(stored.bars.index) if stored is not None else []
                if len(overlap) == 0:
                    raise NeedsFullHistory()  # a gap between stored and new bars
                drift = (clean.loc[overlap, "close"] / stored.bars.loc[overlap, "close"] - 1).abs().max()
                if drift > 1e-4:
                    raise NeedsFullHistory()  # the vendor re-adjusted past prices (split or dividend)
                fresh = clean[clean.index > stored.bars.index[-1]]
                if fresh.empty:
                    return 0
                return self.store.save(session, inst.id, "1d", Dataset(fresh, DataKind.HISTORICAL, dataset.source))
            # Adjusted histories are replaced as a whole: mixing an old and a new adjustment basis would create jumps.
            self.store.delete_series(session, inst.id, "1d")
            return self.store.save(session, inst.id, "1d", Dataset(clean, DataKind.HISTORICAL, dataset.source))

    def start_download(self, name: str, actor: str, instrument_ids: list[str] | None = None, market: str | None = None,
                       only_missing: bool = True, years: int = 10, mode: str = "full") -> dict:
        """mode "full": download whole histories (only for instruments without data when only_missing).
        mode "update": bring instruments that already have data up to date, appending recent bars."""
        from datetime import date

        from ..market_data.providers import DownloadJob
        from ..market_data.providers import provider_market as market_of  # stock market code, or "CRYPTO" for pairs in USD

        if mode not in ("full", "update"):
            raise RuntimeError_("mode must be 'full' or 'update'")
        with self.lock:
            if self.download is not None and self.download.snapshot()["status"] in ("pending", "running"):
                raise RuntimeError_("A download is already running")
            provider = self._provider(name)
            if instrument_ids:
                try:
                    selected = [self.registry.get(i) for i in instrument_ids]
                except KeyError as exc:
                    raise RuntimeError_(f"Unknown instrument {exc}") from None
            else:
                selected = [i for i in self.registry.all() if market_of(i) is not None and (market is None or market_of(i) == market)]
            selected = [i for i in selected if market_of(i) in provider.markets]
            if not selected:
                raise RuntimeError_(f"{provider.label} does not cover the selected instruments (it covers: {', '.join(sorted(provider.markets))})")
            with self.db.session() as session:
                have = {c["instrument_id"]: c for c in self.store.coverage(session) if c["timeframe"] == "1d" and c["kind"] != "simulated"}
            last_dates: dict[str, date] = {}
            if mode == "update":
                selected = [i for i in selected if i.id in have]
                last_dates = {i.id: pd.Timestamp(have[i.id]["last"]).date() for i in selected}
                if not selected:
                    raise RuntimeError_("Nothing to update: none of the selected instruments has stored daily data yet")
            elif only_missing:
                selected = [i for i in selected if i.id not in have]
                if not selected:
                    raise RuntimeError_("Nothing to download: every selected instrument already has daily data")
            job = DownloadJob(provider, sorted(selected, key=lambda i: i.id), self._store_download, years=years, mode=mode, last_dates=last_dates,
                              **self.download_options)
            self.download = job
            with self.db.session() as session:
                audit.record(session, actor, "market.download_started", provider=name, instruments=len(selected), years=years, market=market, mode=mode)

            job.completed = threading.Event()  # set once the job AND its bookkeeping are done

            def run() -> None:
                try:
                    job.run()
                finally:
                    try:
                        self._record_usage(name, job.requests, [i.id for i in job.instruments[: job.snapshot()["done"]]])
                        if job.snapshot()["stored"]:
                            try:
                                self.drive_stored()
                            except Exception as exc:  # a settlement problem must not hide the download result
                                self.notifier.notify(self.clock(), "system", "warning", "Paper orders of global strategies were not advanced", str(exc))
                        if job.snapshot()["stored"] and self.auto_metrics:
                            try:
                                self.global_markets.start_metrics("system:after_download")
                            except ValueError:
                                pass  # already running; the next download or a manual run picks the rest up
                    finally:
                        job.completed.set()

            threading.Thread(target=run, name="price-download", daemon=True).start()
            return job.snapshot()

    # ------------------------------------------------------------------ deployments
    def _exec_tf(self, instrument_id: str) -> str | None:
        tfs = [d.timeframe for d in self.deployments.values() if d.instrument_id == instrument_id]
        return min(tfs, key=tf_delta) if tfs else None

    def _activate(self, row: StrategyDeployment) -> None:
        strategy = create_strategy(row.strategy, row.params, row.strategy_version)
        self.deployments[row.id] = Deployment(f"dep{row.id}", strategy, row.instrument_id, row.timeframe, row.broker_account_id)

    def add_deployment(self, strategy: str, params: dict, instrument_id: str, timeframe: str, broker_id: str, actor: str) -> int:
        with self.lock, self.db.session() as session:
            instance = create_strategy(strategy, params)  # raises ValueError on invalid parameters
            try:
                self.registry.get(instrument_id)
            except KeyError:
                raise RuntimeError_(f"Unknown instrument {instrument_id}") from None
            if timeframe not in TIMEFRAMES:
                raise RuntimeError_(f"Unsupported timeframe {timeframe}")
            try:
                adapter = self.brokers.get(broker_id)
            except BrokerError as exc:
                raise RuntimeError_(str(exc)) from None
            if not self.registry.is_mapped(broker_id, instrument_id) or self.registry.get(instrument_id).asset_class not in adapter.capabilities.asset_classes:
                raise RuntimeError_(f"{instrument_id} cannot be traded at {broker_id}")
            clash = session.scalar(select(StrategyDeployment).where(
                StrategyDeployment.strategy == strategy, StrategyDeployment.instrument_id == instrument_id,
                StrategyDeployment.broker_account_id == broker_id))
            if clash is not None:
                raise RuntimeError_("This strategy is already deployed on this instrument and account")
            row = StrategyDeployment(strategy=strategy, strategy_version=instance.version, instrument_id=instrument_id, timeframe=timeframe,
                                     broker_account_id=broker_id, params=instance.params.model_dump(), is_active=False)
            session.add(row)
            session.flush()
            audit.record(session, actor, "deployment.created", deployment_id=row.id, strategy=strategy, version=instance.version,
                         instrument_id=instrument_id, timeframe=timeframe, broker_id=broker_id, params=row.params)
            return row.id

    def update_deployment(self, deployment_id: int, actor: str, active: bool | None = None, params: dict | None = None) -> None:
        with self.lock, self.db.session() as session:
            row = session.get(StrategyDeployment, deployment_id)
            if row is None:
                raise RuntimeError_(f"Unknown deployment {deployment_id}")
            if params is not None:
                instance = create_strategy(row.strategy, params, row.strategy_version)
                before, row.params = row.params, instance.params.model_dump()
                audit.record(session, actor, "deployment.params_changed", deployment_id=row.id, before=before, after=row.params)
            if active is not None and active != row.is_active:
                row.is_active = active
                audit.record(session, actor, "deployment.activated" if active else "deployment.deactivated", deployment_id=row.id)
            self.deployments.pop(row.id, None)
            if row.is_active:
                self._activate(row)

    def delete_deployment(self, deployment_id: int, actor: str) -> None:
        with self.lock, self.db.session() as session:
            row = session.get(StrategyDeployment, deployment_id)
            if row is None:
                raise RuntimeError_(f"Unknown deployment {deployment_id}")
            dep = self.deployments.get(deployment_id)
            key = (row.broker_account_id, row.instrument_id, row.strategy)
            if self.portfolio.qty(key) != 0:
                raise RuntimeError_("This deployment still has an open position; close it or deactivate the deployment instead")
            self.deployments.pop(deployment_id, None)
            session.execute(delete(StrategyDeployment).where(StrategyDeployment.id == deployment_id))
            audit.record(session, actor, "deployment.deleted", deployment_id=deployment_id, strategy=row.strategy, was_active=dep is not None)

    # ------------------------------------------------------------------ market data -> engine
    def _require_fx(self, instrument_id: str, ts: datetime) -> None:
        inst = self.registry.get(instrument_id)
        currencies = {a.get_account_balance().currency for a in self.brokers.all()} | {self.portfolio.base}
        for ccy in currencies:
            try:
                self.fx.quote(inst.quote_currency, ccy, ts)
            except FxRateUnavailable as exc:
                raise RuntimeError_(f"No usable FX rate to value {instrument_id}: {exc}. Add a rate under Settings.") from None

    def ingest(self, instrument_id: str, timeframe: str, dataset: Dataset, trade: bool = True, drive_without_deployment: bool = False,
               market: bool = True, signals: bool = True) -> int:
        """Feed completed bars into the engine in time order. Returns the number of new bars processed.

        Two jobs, kept apart. MARKET: bars fill paper orders, trigger stops and targets and value positions. SIGNALS: bars
        reach the strategies deployed on this timeframe. Normally one timeframe does both. For an instrument with live
        prices, the live minutes do the market job (`drive_without_deployment`) whatever the strategy's timeframe, and
        the strategy's own bars (aggregated or downloaded) arrive with `market=False`, so nothing is filled twice."""
        with self.lock:
            inst = self.registry.get(instrument_id)
            clean, report = validate_bars(dataset.bars, timeframe, get_calendar(inst.calendar))
            simulated = dataset.kind is DataKind.SIMULATED
            known = self.kinds.get(instrument_id)
            if known is not None and (known == DataKind.SIMULATED.value) != simulated:
                raise RuntimeError_(f"{instrument_id} already uses {known} data; simulated and market data are never mixed")
            key = (instrument_id, timeframe)
            cache = self.bars.get(key)
            new = clean if cache is None else clean[clean.index > cache.index[-1]]
            if new.empty:
                return 0
            exec_tf = self._exec_tf(instrument_id)
            delta = tf_delta(timeframe)
            drive = trade and market and (timeframe == exec_tf or drive_without_deployment)
            think = trade and signals and timeframe == exec_tf
            if drive or think:
                self._require_fx(instrument_id, new.index[0].to_pydatetime())
            self.kinds[instrument_id] = dataset.kind.value
            deps = [d for d in self.deployments.values() if d.instrument_id == instrument_id] if think else []
            for i in range(len(new)):
                row = new.iloc[i]
                t_open = new.index[i].to_pydatetime()
                t_close = t_open + delta
                if drive:
                    self.engine.on_bar_open(instrument_id, t_open, float(row.open), float(row.volume), delta)
                cache = new.iloc[: i + 1] if cache is None else pd.concat([cache, new.iloc[i: i + 1]])
                if drive:
                    self.engine.on_bar_close(instrument_id, t_open, float(row.high), float(row.low), float(row.close), delta)
                elif market:
                    self.portfolio.mark(instrument_id, float(row.close), t_close)
                if not think:
                    if drive:
                        self.engine.end_of_timestamp(t_close, reconcile=True)
                    continue
                for dep in deps:
                    frame = cache
                    if dep.timeframe != timeframe:
                        frame = resample(cache, timeframe, dep.timeframe)
                        if frame.empty or frame.index[-1] + tf_delta(dep.timeframe) != new.index[i] + delta:
                            continue  # no higher-timeframe bar completed at this moment
                    signal = self.signals.latest(frame, dep.strategy, instrument_id, dep.timeframe,
                                                 transform=self.profile_transform(instrument_id, dep.strategy, dep.timeframe, frame))
                    if signal is not None:
                        self.engine.on_signal(signal, dep)
                if drive:  # signal-only bars (e.g. yesterday's daily bar on a live instrument) are not a valuation moment
                    self.engine.end_of_timestamp(t_close, reconcile=True)
            self.bars[key] = cache.iloc[-CACHE_BARS:]
            self.journal._write(lambda session: self.store.save(session, instrument_id, timeframe, Dataset(new, dataset.kind, dataset.source)))
            if not report.ok:
                self.notifier.notify(self.clock(), "system", "warning", f"Data quality issue: {instrument_id} {timeframe}",
                                     f"{report.duplicates_removed} duplicates, {report.invalid_rows_removed} invalid, {report.missing_bars} missing bars")
            if drive or think:
                self.performance_monitor.check(self.portfolio.trades, self.clock())
            self.persist()
            return len(new)

    def chart_order(self, broker_id: str, instrument_id: str, action: str, qty: float | None, stop_pct: float | None, actor: str) -> dict:
        """An order placed by a person from the chart. Paper accounts only. It takes the same route as every
        other order: the risk engine decides, then the broker adapter; a purchase must carry a protective stop."""
        with self.lock:
            try:
                adapter = self.brokers.get(broker_id)
            except BrokerError:
                raise RuntimeError_(f"Unknown account {broker_id}") from None
            if not isinstance(adapter, SimulatedBroker):
                raise RuntimeError_("Orders from the chart go to paper accounts only. Live trading is disabled here.")
            try:
                inst = self.registry.get(instrument_id)
            except KeyError:
                raise RuntimeError_(f"{instrument_id} is not in the trading universe") from None
            ts = self.clock()
            key = (broker_id, instrument_id, MANUAL_STRATEGY)
            held = self.portfolio.qty(key)
            ref = self.reference_price(instrument_id)
            price = ref["price"]
            cost = self.cost_per_unit(inst, price, ref["spread"])
            live = instrument_id in self.live.subscribed
            extra = {"cost_per_unit": cost, "data_age_seconds": ref["age_seconds"] if live else None,
                     "spread_bps": ref["spread"] / price * 10_000 if ref["spread"] else None}
            try:
                fx = self.engine._fx(inst.quote_currency, ts)
            except FxRateUnavailable as exc:
                raise RuntimeError_(f"No usable FX rate for {inst.quote_currency}: {exc}") from None
            oid = self.engine._new_id()
            if action == "close":
                if held <= 0:
                    raise RuntimeError_("There is no position opened from the chart to close")
                order = Order(id=oid, client_order_id=f"chart:{oid}", broker_id=broker_id, instrument_id=instrument_id, side=Side.SELL, qty=abs(held),
                              reduce_only=True, strategy=MANUAL_STRATEGY, reason="manual", created_at=ts, updated_at=ts)
                intent, protection = OrderIntent(order, inst, price, fx, None), None
            elif action == "buy":
                if not stop_pct or not 0.005 <= stop_pct <= 0.9:
                    raise RuntimeError_("A purchase needs a protective stop between 0.5% and 90% below the price")
                size = inst.round_qty(qty or 0)
                if size <= 0 or size < inst.min_qty:
                    raise RuntimeError_("Quantity is below the minimum tradable size")
                order = Order(id=oid, client_order_id=f"chart:{oid}", broker_id=broker_id, instrument_id=instrument_id, side=Side.BUY, qty=size,
                              strategy=MANUAL_STRATEGY, reason="manual", created_at=ts, updated_at=ts)
                intent, protection = OrderIntent(order, inst, price, fx, price * stop_pct, **extra), (price * stop_pct, None, None)
            else:
                raise RuntimeError_("action must be buy or close")
            sent = self.engine._route(order, intent, protection, TradingMode.AUTO, ts)
            with self.db.session() as session:
                audit.record(session, actor, "chart.order", broker=broker_id, instrument_id=instrument_id, order_action=action, qty=order.qty, status=sent.status.value)
            self.persist()
            return {"order_id": sent.id, "status": sent.status.value, "reason": sent.reason, "side": order.side.value, "qty": order.qty, "reference_price": price,
                    "stop_price": inst.round_price(price * (1 - stop_pct)) if action == "buy" else None,
                    "note": "Fills at the open of the next bar received or downloaded for this instrument." if sent.status.value == "submitted" else ""}

    # ------------------------------------------------------------------ live market data
    def configure_live(self) -> list[str]:
        """(Re)build the live sources from the credentials available now. Crypto needs no key; US stocks need
        an Alpaca key (IEX feed) or a Finnhub key."""
        from ..market_data.live import AlpacaLive, FinnhubLive

        def crypto(inst) -> str | None:
            return inst.symbol if inst.asset_class is AssetClass.CRYPTO and inst.quote_currency == "USD" else None

        def us_equity(inst) -> str | None:
            return inst.symbol if inst.asset_class in (AssetClass.STOCK, AssetClass.ETF) and market_of(inst) == "US" else None

        def us_streamed(inst) -> str | None:  # within the plan's WebSocket symbol limit
            return us_equity(inst) if inst.id in self._streamed else None

        if self.live_source_factory is not None:
            pairs = self.live_source_factory(self)
        else:
            alpaca = self._provider_credentials("alpaca")
            key, secret = (alpaca[0].get("api_key", ""), alpaca[0].get("api_secret", "")) if alpaca else ("", "")
            pairs = [(AlpacaLive(self.live_hub, "crypto", key, secret), crypto)]
            if key:
                # Alpaca's free plan streams at most 30 stock symbols: those stream, every other followed stock is polled.
                pairs.append((AlpacaLive(self.live_hub, "stocks", key, secret), us_streamed))
                pairs.append((AlpacaLive(self.live_hub, "stocks", key, secret, allow_stream=False, poll_seconds=4.0, name="alpaca-stocks-rest"), us_equity))
            finnhub = self._provider_key("finnhub") if self.settings.provider_enabled("finnhub") else None
            if finnhub and not key:
                pairs.append((FinnhubLive(self.live_hub, finnhub[0]), us_equity))
        wanted = list(self.live.subscribed)
        for name in list(self.live.sources):
            self.live.remove_source(name)
        for source, route in pairs:
            self.live.add_source(source, route)
        if wanted:
            self.live.subscribe([self.registry.get(i) for i in wanted if self._known(i)])
        return [s.name for s, _ in pairs]

    def _known(self, instrument_id: str) -> bool:
        try:
            self.registry.get(instrument_id)
            return True
        except KeyError:
            return False

    def live_subscribe(self, instrument_ids: list[str], actor: str) -> dict:
        unknown = [i for i in instrument_ids if not self._known(i)]
        if unknown:
            raise RuntimeError_(f"Unknown instruments: {', '.join(unknown[:5])}")
        blocked = [i for i in instrument_ids if self.kinds.get(i) == DataKind.SIMULATED.value]
        if blocked:
            raise RuntimeError_(f"{', '.join(blocked[:5])} use simulated data; live and simulated prices are never mixed")
        if not self.live.sources:
            self.configure_live()
        limit = self.user_settings.autopilot.stream_symbol_limit
        for iid in instrument_ids:  # a stock asked for by hand streams if the plan has room
            inst = self.registry.get(iid)
            if inst.asset_class in (AssetClass.STOCK, AssetClass.ETF) and len(self._streamed) < limit:
                self._streamed.add(iid)
        # Recent minutes from the same provider first (so the chart has context and indicators are warm), then the live feed.
        # Not needed when the official minute bars are refreshed every minute: they bring the same history.
        backfilled = {}
        for iid in ([] if self.user_settings.autopilot.minute_update else instrument_ids):
            inst = self.registry.get(iid)
            name = next((n for n, route in self.live.routes.items() if route(inst)), None)
            source = self.live.sources.get(name) if name else None
            if source is None or not hasattr(source, "recent_bars") or iid in self.live.subscribed:
                continue
            try:
                frame = source.recent_bars(self.live.routes[name](inst))
                frame = frame[frame.index < pd.Timestamp(self.clock()).floor("min")]  # the forming minute is left to the live feed
                if len(frame):
                    backfilled[iid] = self.ingest(iid, "1m", Dataset(frame, DataKind.REALTIME, f"live:{name}"), trade=False)
            except Exception as exc:
                self.live_hub.record_error(name, f"backfill of {iid}: {type(exc).__name__}: {str(exc)[:150]}")
        out = self.live.subscribe([self.registry.get(i) for i in instrument_ids])
        self._save_live(actor)
        out["backfilled"] = backfilled
        return out

    def live_unsubscribe(self, instrument_ids: list[str], actor: str) -> None:
        self.live.unsubscribe(instrument_ids)
        self._streamed -= set(instrument_ids)
        self._save_live(actor)

    def live_follow(self, ordered_ids: list[str], actor: str) -> dict:
        """Follow these instruments live, most important first. The first stocks within the plan's WebSocket limit
        stream; the rest are polled. Instruments moved between the two are re-routed."""
        def is_stock(iid: str) -> bool:
            return self.registry.get(iid).asset_class in (AssetClass.STOCK, AssetClass.ETF)

        ids = [i for i in dict.fromkeys(ordered_ids) if self._known(i) and self.kinds.get(i) != DataKind.SIMULATED.value]
        stocks = [i for i in ids if is_stock(i)]
        streamed = set(stocks[: self.user_settings.autopilot.stream_symbol_limit])
        moved = [i for i, src in self.live.subscribed.items() if is_stock(i) and ((src == "alpaca-stocks") != (i in streamed))]
        if moved:
            self.live.unsubscribe(moved)
        self._streamed = streamed
        todo = [i for i in ids if i not in self.live.subscribed]
        out = self.live_subscribe(todo, actor) if todo else {"subscribed": {}, "unavailable": {}}
        sources = self.live.subscribed
        followed = sum(1 for i in ids if i in sources)
        polled = sum(1 for i in ids if sources.get(i) == "alpaca-stocks-rest")
        return {"followed": followed, "streamed": followed - polled, "polled": polled, "newly": len(out["subscribed"]), "unavailable": len(out["unavailable"])}

    def _save_live(self, actor: str) -> None:
        ids = sorted(self.live.subscribed)

        def write(session: Session) -> None:
            row = session.get(AppSetting, "live:subscriptions")
            value = {"instrument_ids": ids, "streamed": sorted(self._streamed & set(ids))}
            if row is None:
                session.add(AppSetting(key="live:subscriptions", value=value))
            else:
                row.value = value
            audit.record(session, actor, "live.subscriptions", count=len(ids))

        self.journal._write(write)

    def _live_minute_checks(self, instrument_id: str, price: float) -> None:
        with self.lock:
            # Exits the broker cannot hold for us are checked on every live minute, whatever timeframe the strategy runs on.
            closed = self.engine.check_soft_exits(instrument_id, price, self.clock())
            if closed:
                self.persist()
        # Orders working at an external broker are followed up with the live minutes, at most once every few seconds:
        # every followed instrument closes its minute at the same moment, and one request round per minute is enough.
        # Asking the broker once per instrument kept the engine locked, and every page waiting, for seconds each minute.
        # An exit just sent is followed up at once.
        now = self.clock()
        if not closed and self._last_order_poll is not None and (now - self._last_order_poll).total_seconds() < self.order_poll_seconds:
            return
        with self.lock:
            if any(o.is_open and not o.is_simulated_venue for o in self.engine.orders.values()):
                self.engine.poll_orders(self.clock())
            self._last_order_poll = now
            # Positions closed or opened directly at the broker by the user are taken into the books.
            if self.engine.sync_with_broker(self.clock(), fresh=True) or any(o.is_open and not o.is_simulated_venue for o in self.engine.orders.values()):
                self.persist()

    def ingest_official(self, instrument_id: str, timeframe: str, frame: pd.DataFrame, source: str) -> int:
        """Bars published by the data provider for a followed instrument (see market_data.intraday). They take the place of
        the bars rebuilt from live ticks: same path into the engine, same rules. Returns the number of new bars.

        A bar that arrives late (after an interruption) is stored and warms the indicators but does not trade: a strategy
        acts on the bar that has just closed, never on a backlog."""
        now, delta = pd.Timestamp(self.clock()), tf_delta(timeframe)
        cache = self.bars.get((instrument_id, timeframe))
        if cache is not None and len(cache):
            known = frame[frame.index <= cache.index[-1]]
            if len(known):  # a minute already stored from rebuilt ticks: the published bar replaces it in the store
                self.journal._write(lambda session: self.store.save(session, instrument_id, timeframe, Dataset(known, DataKind.REALTIME, source)))
            frame = frame[frame.index > cache.index[-1]]
        if frame.empty:
            return 0
        late = frame[frame.index + delta < now - pd.Timedelta(minutes=3)]
        fresh = frame[frame.index + delta >= now - pd.Timedelta(minutes=3)]
        exec_tf = self._exec_tf(instrument_id)
        done = 0
        if len(late):
            done += self.ingest(instrument_id, timeframe, Dataset(late, DataKind.REALTIME, source), trade=False)
        if len(fresh):
            if timeframe == "1m":
                # Minutes do the market job (fills, stops) whatever the strategy's timeframe; they reach one-minute strategies only.
                done += self.ingest(instrument_id, "1m", Dataset(fresh, DataKind.REALTIME, source), drive_without_deployment=True, signals=exec_tf == "1m")
                self._live_minute_checks(instrument_id, float(fresh["close"].iloc[-1]))
            else:
                # The official minutes of the same instrument already filled orders and checked stops: this bar brings signals only.
                done += self.ingest(instrument_id, timeframe, Dataset(fresh, DataKind.REALTIME, source), trade=timeframe == exec_tf, market=False)
        return done

    def _on_live_bar(self, instrument_id: str, frame: pd.DataFrame, provider: str) -> None:
        """A one-minute bar built from live ticks has completed. Where the provider's own bars are arriving for the
        instrument, this one is only a price check (stops, working orders); otherwise it is stored, and the engine is
        handed every bar of a deployed timeframe that this minute completes."""
        if self.intraday.official(instrument_id):
            self._live_minute_checks(instrument_id, float(frame["close"].iloc[-1]))
            return
        source = f"live:{provider}"
        exec_tf = self._exec_tf(instrument_id)
        self.ingest(instrument_id, "1m", Dataset(frame, DataKind.REALTIME, source), drive_without_deployment=True, signals=exec_tf == "1m")
        self._live_minute_checks(instrument_id, float(frame["close"].iloc[-1]))
        if exec_tf in (None, "1m") or tf_delta(exec_tf) >= pd.Timedelta(days=1):
            return
        delta = tf_delta(exec_tf)
        closes = frame.index[-1] + pd.Timedelta(minutes=1)
        if (closes - pd.Timestamp(0, tz="UTC")) % delta != pd.Timedelta(0):
            return
        with self.db.session() as session:
            ds = self.store.load(session, instrument_id, "1m", start=closes - delta, end=closes - pd.Timedelta(minutes=1))
        if ds is None or ds.kind is DataKind.SIMULATED:
            return
        bar = resample(ds.bars, "1m", exec_tf, drop_incomplete=False)
        # The minutes already filled orders and checked stops: this bar only reaches the strategy.
        self.ingest(instrument_id, exec_tf, Dataset(bar[bar.index == closes - delta], DataKind.REALTIME, source), market=False)

    def reference_price(self, instrument_id: str) -> dict:
        """The price an order may be sized on, with where it came from. A live-subscribed instrument must have a
        fresh tick; otherwise the newest stored bar is used, and refused when it is more than 30 days old."""
        ts = self.clock()
        if instrument_id in self.live.subscribed:
            q = self.live_hub.quote(instrument_id)
            if q is None or not q["fresh"]:
                raise RuntimeError_(f"The live price of {instrument_id} is stale or missing"
                                    + (f" (last update {q['age_seconds']:.0f}s ago)" if q else "") + "; nothing is sized on an outdated price")
            return {"price": q["price"], "source": f"live:{q['provider']}", "status": q["status"], "age_seconds": q["age_seconds"], "spread": q["spread"]}
        with self.db.session() as session:
            cov = self.store.coverage_for(session, instrument_id)
            if not cov:
                raise RuntimeError_("No recent stored price for this instrument: download prices first")
            newest = max(cov, key=lambda c: c["last_ms"])
            ds = self.store.load(session, instrument_id, newest["timeframe"], start=pd.Timestamp(ts) - pd.Timedelta(days=30))
        if ds is None or ds.bars.empty:
            raise RuntimeError_("No recent stored price for this instrument: download prices first")
        age = (pd.Timestamp(ts) - ds.bars.index[-1]).total_seconds()
        return {"price": float(ds.bars["close"].iloc[-1]), "source": ds.source, "status": "END_OF_DAY" if ds.kind is not DataKind.REALTIME else "LIVE",
                "age_seconds": age, "spread": None}

    def live_price(self, instrument_id: str) -> dict | None:
        return self.live_hub.quote(instrument_id)

    def drive_stored(self) -> dict:
        """Global (portfolio) strategies hold instruments that no live feed drives. Their paper orders and
        positions advance on the stored daily bars instead: each bar not seen yet is fed to the engine in
        time order, so orders fill at the next bar's open and stops are checked against its range.
        A bar is only used if it opened after the order was created."""
        from ..global_markets.cross_section import STRATEGY_PREFIX

        with self.lock:
            mine = lambda name: (name or "").startswith((STRATEGY_PREFIX, MANUAL_STRATEGY))  # noqa: E731
            open_orders = [o for o in self.engine.orders.values() if o.is_open and mine(o.strategy)]
            ids = {o.instrument_id for o in open_orders} | {k[1] for k, s in self.portfolio.slices.items() if mine(k[2]) and s.qty}
            # Instruments with a deployed strategy or a live subscription are driven by their feed, not by stored daily bars.
            ids = {i for i in ids if self._exec_tf(i) is None and i not in self.live.subscribed}
            self.driven = {i: ts for i, ts in self.driven.items() if i in ids}
            events: dict[pd.Timestamp, list[tuple[str, pd.Series]]] = {}
            with self.db.session() as session:
                for iid in sorted(ids):
                    since = pd.Timestamp(self.driven[iid]) if iid in self.driven else pd.Timestamp(min(o.created_at for o in open_orders if o.instrument_id == iid))
                    ds = self.store.load(session, iid, "1d", start=since)
                    if ds is None or ds.kind is DataKind.SIMULATED:
                        continue
                    for ts, row in ds.bars[ds.bars.index > since].iterrows():
                        events.setdefault(ts, []).append((iid, row))
            # Strategies deployed on daily bars of instruments without a live feed advance on downloaded bars too.
            daily = sorted({d.instrument_id for d in self.deployments.values()
                            if self._exec_tf(d.instrument_id) == "1d" and self.kinds.get(d.instrument_id) != DataKind.SIMULATED.value})
            fed = 0
            for iid in daily:
                with self.db.session() as session:
                    ds = self.store.load(session, iid, "1d")
                if ds is not None and ds.kind is not DataKind.SIMULATED:
                    try:
                        # The first pass only warms up indicators. With live prices, the minutes do the market job: daily bars bring signals only.
                        minutes = iid in self.live.subscribed or self.intraday.official(iid)
                        fed += self.ingest(iid, "1d", ds, trade=(iid, "1d") in self.bars, market=not minutes)
                    except (RuntimeError_, ValueError, LookupError) as exc:  # LookupError: no exchange rate for that day
                        self.notifier.notify(self.clock(), "system", "warning", f"Daily bars of {iid} were not applied", str(exc))
            delta, bars_used = pd.Timedelta(days=1), fed
            fills_before = len(self.portfolio.trades) + sum(1 for s in self.portfolio.slices.values() if s.qty)
            for ts in sorted(events):
                t_open = ts.to_pydatetime()
                try:
                    for iid, _ in events[ts]:
                        self._require_fx(iid, t_open)
                except RuntimeError_ as exc:
                    self.notifier.notify(self.clock(), "system", "warning", "Paper orders of global strategies are waiting for an exchange rate", str(exc))
                    break
                for iid, row in events[ts]:
                    self.engine.on_bar_open(iid, t_open, float(row.open), float(row.volume), delta)
                for iid, row in events[ts]:
                    self.engine.on_bar_close(iid, t_open, float(row.high), float(row.low), float(row.close), delta)
                    self.driven[iid] = ts.isoformat()
                    self.kinds.setdefault(iid, DataKind.HISTORICAL.value)
                    bars_used += 1
                self.engine.end_of_timestamp(t_open + delta, reconcile=True)
            if bars_used:
                self.persist()
            changed = len(self.portfolio.trades) + sum(1 for s in self.portfolio.slices.values() if s.qty) - fills_before
            return {"instruments": len(ids), "bars": bars_used, "days": len(events), "position_changes": changed}

    def _feed_for(self, instrument_id: str) -> BrokerAdapter | None:
        candidates = ([self.data_adapter] if self.data_adapter is not None else []) + self.brokers.all()
        for adapter in candidates:
            try:
                if adapter.is_connected() and adapter.capabilities.supports_historical_data and self.registry.is_mapped(adapter.broker_id, instrument_id):
                    return adapter
            except BrokerError:
                continue
        return None

    def tick(self) -> dict[str, str]:
        """One pass of the live loop: connectivity, broker order updates, then new completed bars."""
        with self.lock:
            now = self.clock()
            self.broker_monitor.check(now)
            self.engine.poll_orders(now)
            self.engine.sync_with_broker(now, fresh=True)
            for iid in sorted({d.instrument_id for d in self.deployments.values()}):
                if self.kinds.get(iid) == DataKind.SIMULATED.value:
                    self.feed_status[iid] = "simulated replay (no live feed)"
                    continue
                if iid in self.live.subscribed:
                    self.feed_status[iid] = f"live stream ({self.live.subscribed[iid]})"
                    continue
                feed = self._feed_for(iid)
                if feed is None:
                    self.feed_status[iid] = "no market data feed connected"
                    continue
                tf = self._exec_tf(iid)
                try:
                    ds = feed.get_historical_data(iid, tf, limit=500)
                    first = (iid, tf) not in self.bars
                    n = self.ingest(iid, tf, ds, trade=not first)  # the first batch only warms up indicators
                    self.feed_status[iid] = f"ok ({feed.broker_id}, {n} new bars)"
                except (BrokerError, RuntimeError_, ValueError) as exc:
                    if not self.feed_status.get(iid, "").startswith("error"):
                        self.notifier.notify(now, "system", "warning", f"Market data problem: {iid}", str(exc))
                    self.feed_status[iid] = f"error: {exc}"
            self.persist()
            return dict(self.feed_status)

    def replay_synthetic(self, instrument_id: str, timeframe: str, bars: int, seed: int, actor: str,
                         fx_assumptions: dict[str, float] | None = None) -> dict:
        """Drive the paper engine with SIMULATED bars (seeded random walk) so the whole pipeline can be
        exercised without a market-data connection. Never available for instruments holding market data."""
        with self.lock:
            if self._exec_tf(instrument_id) != timeframe:
                raise RuntimeError_("Activate a strategy on this instrument and timeframe first")
            if any(not a.capabilities.is_simulated for a in self.brokers.all()
                   if any(d.broker_id == a.broker_id and d.instrument_id == instrument_id for d in self.deployments.values())):
                raise RuntimeError_("Simulated data can only drive paper accounts")
            state = self.replays.get(instrument_id)
            if state is None or state["timeframe"] != timeframe or state["seed"] != seed:
                if self.kinds.get(instrument_id) not in (None, DataKind.SIMULATED.value):
                    raise RuntimeError_(f"{instrument_id} holds market data; simulated and market data are never mixed")
                # One series per instrument and timeframe: a replay never blends into previously stored bars.
                with self.db.session() as session:
                    stored = self.store.load(session, instrument_id, timeframe)
                    if stored is not None and stored.kind is not DataKind.SIMULATED:
                        raise RuntimeError_(f"{instrument_id} {timeframe} holds stored market data; simulated and market data are never mixed")
                    if stored is not None:
                        self.store.delete_series(session, instrument_id, timeframe)
                        audit.record(session, actor, "market.simulated_replaced", instrument_id=instrument_id, timeframe=timeframe,
                                     removed_bars=len(stored.bars), reason="new simulated replay")
                delta = tf_delta(timeframe)
                end = pd.Timestamp(self.clock()).floor(f"{int(delta.total_seconds())}s")
                start = end - (REPLAY_WARMUP + REPLAY_MAX) * delta
                state = {"timeframe": timeframe, "seed": seed, "start": start.isoformat(), "position": 0}
                self.bars.pop((instrument_id, timeframe), None)
            start = pd.Timestamp(state["start"])
            for ccy, rate in (fx_assumptions or {}).items():
                self.add_fx_rate(ccy, self.portfolio.base, rate, STATIC_SOURCE, actor, ts=(start - pd.Timedelta(days=1)).to_pydatetime())
            series = synthetic_bars(timeframe, REPLAY_WARMUP + REPLAY_MAX, seed, start=state["start"],
                                    start_price=self.portfolio.prices.get(instrument_id, 100.0) if state["position"] == 0 else state["start_price"])
            if state["position"] == 0:
                state["start_price"] = float(series.bars["open"].iloc[0])
                self.replays[instrument_id] = state
                self.ingest(instrument_id, timeframe, Dataset(series.bars.iloc[:REPLAY_WARMUP], DataKind.SIMULATED, series.source), trade=False)
            lo = REPLAY_WARMUP + state["position"]
            hi = min(lo + bars, REPLAY_WARMUP + REPLAY_MAX)
            if hi <= lo:
                raise RuntimeError_("The simulated replay has reached the present; reset the paper account to start again")
            n = self.ingest(instrument_id, timeframe, Dataset(series.bars.iloc[lo:hi], DataKind.SIMULATED, series.source), trade=True)
            state["position"] += n
            self.replays[instrument_id] = state
            with self.db.session() as session:
                audit.record(session, actor, "paper.simulated_replay", instrument_id=instrument_id, timeframe=timeframe, bars=n, seed=seed)
            self.persist()
            return {"bars_processed": n, "data_kind": "simulated", "remaining": REPLAY_MAX - state["position"]}

    # ------------------------------------------------------------------ operator actions
    def kill_switch(self, engage: bool, reason: str, actor: str) -> None:
        with self.lock:
            now = self.clock()
            if engage:
                self.engine.engage_kill_switch(reason, actor, now)
            else:
                self.risk.release_kill_switch(now, actor)
            with self.db.session() as session:
                audit.record(session, actor, "risk.kill_switch_on" if engage else "risk.kill_switch_off", reason=reason)
            self.persist()

    def close_position(self, broker_id: str, instrument_id: str, strategy: str | None, actor: str) -> list[Order]:
        """The user's own decision to close a position (all strategies' positions in the instrument when `strategy` is
        None): a market close, after freeing the shares its stop and target reserve at the broker. Allowed in every
        trading mode and on every account, since it only reduces risk."""
        with self.lock:
            ts = self.clock()
            keys = [k for k, sl in self.portfolio.slices.items() if k[0] == broker_id and k[1] == instrument_id and sl.qty
                    and (strategy is None or k[2] == strategy)]
            if not keys:
                raise RuntimeError_(f"No open position in {instrument_id} at {broker_id}")
            out = [o for o in (self.engine._close_slice(k, "closed_by_user", ts) for k in keys) if o is not None]
            with self.db.session() as session:
                audit.record(session, actor, "position.close_requested", broker_id=broker_id, instrument_id=instrument_id, strategy=strategy,
                             orders=[{"id": o.id, "status": o.status.value, "reason": o.reason} for o in out])
            self.persist()
            return out

    def reset_breaker(self, name: str, actor: str) -> None:
        with self.lock:
            if name not in self.risk.breakers:
                raise RuntimeError_(f"Circuit breaker {name} is not tripped")
            if name == "reconciliation":
                # What the user did directly at the broker is taken into the books first, on figures read now.
                for adapter in self.brokers.all():
                    if hasattr(adapter, "invalidate"):
                        adapter.invalidate()
                taken = self.engine.sync_with_broker(self.clock(), confirmed=True)
                if taken:
                    with self.db.session() as session:
                        audit.record(session, actor, "positions.synced_from_broker", changes=taken[:50])
            if name == "reconciliation" and self.portfolio.reconcile():
                raise RuntimeError_("Positions still do not reconcile: " + "; ".join(self.portfolio.discrepancies))
            self.risk.reset_breaker(name, self.clock(), actor)
            with self.db.session() as session:
                audit.record(session, actor, "risk.breaker_reset", breaker=name)
            self.persist()

    def resolve_approval(self, approval_id: str, approve: bool, actor: str) -> Order:
        with self.lock:
            ts = self.clock()
            approval = self.engine.approvals.get(approval_id)
            if approval is None:
                raise RuntimeError_(f"No pending approval {approval_id}")
            void = None
            if approve and not approval.order.reduce_only:
                void = self.entry_block(approval.order) or self._recheck(approval, ts)
            order = self.engine.resolve_approval(approval_id, approve and void is None, f"system: {void}" if void else actor, ts)
            if void:
                with self.db.session() as session:
                    audit.record(session, actor, "order.proposal_void", approval_id=approval_id, order_id=order.id, reason=void)
                self.persist()
                raise RuntimeError_(f"Proposal cancelled, nothing was sent: {void}. A new evaluation is needed.")
            with self.db.session() as session:
                audit.record(session, actor, "order.approved" if approve else "order.declined", approval_id=approval_id, order_id=order.id,
                             result=order.status.value)
            self.persist()
            return order

    def _recheck(self, approval, ts: datetime) -> str | None:
        """Conditions at the moment of approval. Returns why the proposal is void, or None when it still stands.
        On success the proposal's reference price is refreshed, so the risk engine judges the order on current numbers."""
        from dataclasses import replace

        if approval.expires_at is not None and ts > approval.expires_at:
            return "the proposal expired"
        iid, intent = approval.order.instrument_id, approval.intent
        live = iid in self.live.subscribed
        if live:
            try:
                ref = self.reference_price(iid)
            except RuntimeError_ as exc:
                return str(exc)
            price, age, spread = ref["price"], ref["age_seconds"], ref["spread"]
        else:
            price, age, spread = self.portfolio.prices.get(iid, intent.price), None, None
        if intent.stop_distance and abs(price - intent.price) > self.user_settings.max_entry_drift * intent.stop_distance:
            return (f"the price moved from {intent.price:g} to {price:g}, more than {self.user_settings.max_entry_drift:.0%} of the stop distance")
        order, inst = approval.order, intent.instrument
        cost = self.cost_per_unit(inst, price, spread)
        # The order was sized for the proposal's price. If the price has moved, the same quantity may no longer fit the
        # exposure room or the risk budget: it is reduced to what fits now (never increased).
        state = self.engine._risk_state(ts)
        unit = price * inst.contract_multiplier * intent.fx_rate
        fits = [order.qty, self.risk.headroom(order.broker_id, inst, order.strategy, state, order.side.sign) / unit]
        if intent.stop_distance:
            fits.append(self.user_settings.risk.risk_per_trade * state.scoped(order.broker_id).equity / ((intent.stop_distance + cost) * inst.contract_multiplier * intent.fx_rate))
        qty = self.engine.whole_if_short(order.broker_id, inst, -1 if order.side is Side.SELL else 1, inst.round_qty(min(fits)))
        if qty <= 0 or qty < inst.min_qty:
            return f"at the current price {price:g} no tradable quantity fits the risk and exposure limits any more"
        if qty != order.qty:
            order = order.model_copy(update={"qty": qty})
            approval.order = order
        approval.intent = replace(intent, order=order, price=price, data_age_seconds=age, spread_bps=(spread / price * 10_000) if spread and price else None,
                                  cost_per_unit=cost)
        return None

    def proposals(self) -> list[dict]:
        """Orders waiting for a human decision, with everything needed to judge them."""
        with self.lock:
            ts = self.clock()
            for o in self.engine.expire_approvals(ts):
                self.notifier.notify(ts, "approval", "info", f"Proposal expired: {o.side.value} {o.qty:g} {o.instrument_id}", "nothing was sent")
            out = []
            for a in self.engine.approvals.values():
                o, i, inst = a.order, a.intent, a.intent.instrument
                sign = o.side.sign
                stop, target, *_ = a.protection or (None, None, None)
                risk_base = i.loss_at_stop
                quote = self.live_hub.quote(inst.id)
                out.append({
                    "id": a.id, "created_at": a.created_at.isoformat(), "expires_at": a.expires_at.isoformat() if a.expires_at else None,
                    "seconds_left": max(0.0, (a.expires_at - ts).total_seconds()) if a.expires_at else None,
                    "instrument_id": inst.id, "symbol": inst.symbol, "exchange": inst.exchange or market_of(inst) or inst.asset_class.value,
                    "asset_class": inst.asset_class.value, "currency": inst.quote_currency, "side": o.side.value.upper(), "qty": o.qty, "reduce_only": o.reduce_only,
                    "broker_id": o.broker_id, "is_simulated": self.brokers.get(o.broker_id).capabilities.is_simulated,
                    "strategy": o.strategy, "timeframe": a.rationale.get("timeframe"), "entry_price": i.price,
                    "stop_price": inst.round_price(i.price - sign * stop) if stop else None,
                    "take_profit_price": inst.round_price(i.price + sign * target) if target else None,
                    "notional_base": abs(i.signed_notional), "base_currency": self.portfolio.base, "fx_rate": i.fx_rate,
                    "risk_base": risk_base, "risk_fraction": risk_base / self.portfolio.equity(ts) if risk_base and self.portfolio.equity(ts) > 0 else None,
                    "estimated_costs_base": o.qty * i.cost_per_unit * inst.contract_multiplier * i.fx_rate,
                    "reward_risk": (target / stop) if stop and target else None, "rationale": a.rationale,
                    "live": {"price": quote["price"], "fresh": quote["fresh"], "age_seconds": quote["age_seconds"], "status": quote["status"]} if quote else None,
                    "checks": ["Approved by the risk engine when proposed; it is judged again, on the current price, when you approve."],
                })
            return out

    # ------------------------------------------------------------------ views
    def overview(self) -> dict:
        # Broker figures are read before taking the engine lock (the adapters cache them): a slow broker then delays
        # this page only, not every page and every trading decision waiting for the lock.
        for adapter in self.brokers.all():
            refresh = getattr(adapter, "_refresh", None)
            if refresh is not None:
                try:
                    refresh()
                except Exception as exc:  # reported, with the last known figures, by the valuation below
                    log.info("broker_refresh_before_overview_failed", broker_id=adapter.broker_id, error=type(exc).__name__)
        with self.lock:
            now = self.clock()
            if not self.brokers.all():
                return {"configured": False, "base_currency": self.portfolio.base, "trading_mode": self.user_settings.trading_mode,
                        "risk": self.risk.status(), "active_strategies": len(self.deployments), "brokers": []}
            # A purely simulated replay lives on its own (historical) clock: value it at its latest bar.
            simulated_only = bool(self.kinds) and all(k == DataKind.SIMULATED.value for k in self.kinds.values())
            ts = self.portfolio.equity_curve[-1][0] if simulated_only and self.portfolio.equity_curve else now
            try:
                snap = self.portfolio.snapshot(ts)
            except FxRateUnavailable as exc:
                return {"configured": True, "error": f"Portfolio cannot be valued: {exc}", "base_currency": self.portfolio.base,
                        "trading_mode": self.user_settings.trading_mode, "risk": self.risk.status(), "active_strategies": len(self.deployments),
                        "brokers": []}
            trades = self.portfolio.trades
            wins = sum(1 for t in trades if t.pnl > 0)
            curve = pd.Series([e for _, e in self.portfolio.equity_curve], dtype=float)
            initial = sum(a.initial_cash * self.fx.quote(a.currency, self.portfolio.base, ts).rate for a in self.brokers.all() if isinstance(a, SimulatedBroker))
            snap.update({
                "configured": True, "trading_mode": self.user_settings.trading_mode, "risk": self.risk.status(),
                "active_strategies": len(self.deployments), "active_brokers": sum(1 for a in self.brokers.all() if a.is_connected()),
                "number_of_trades": len(trades), "win_rate": wins / len(trades) if trades else None,
                "total_pnl": snap["equity"] - initial if initial and all(b["is_simulated"] for b in snap["brokers"]) else snap["realized_pnl"] + snap["unrealized_pnl"],
                "max_drawdown": float((1 - curve / curve.cummax()).max()) if len(curve) else 0.0,
                "data_kinds": dict(self.kinds), "feed_status": dict(self.feed_status),
                "all_simulated": all(b["is_simulated"] for b in snap["brokers"]),
            })
            return snap

    def equity_history(self, limit: int = 1500) -> list[dict]:
        with self.lock:
            curve = self.portfolio.equity_curve
            step = max(1, len(curve) // limit)
            return [{"ts": t.isoformat(), "equity": e} for t, e in curve[::step]]
