"""Persistence schema. Money is NUMERIC; timestamps are timezone-aware UTC."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


TS = DateTime(timezone=True)
MONEY = Numeric(28, 10)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))  # admin | trader | viewer
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0)  # bump to revoke all sessions
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)


class AppSetting(Base):
    """User-configurable settings document (single row per key)."""

    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(TS, default=_now, onupdate=_now)


class BrokerAccount(Base):
    __tablename__ = "broker_accounts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # e.g. paper-main, binance-live
    adapter: Mapped[str] = mapped_column(String(32))  # paper | ccxt | ibkr
    label: Mapped[str] = mapped_column(String(128))
    is_live: Mapped[bool] = mapped_column(Boolean, default=False)
    currency: Mapped[str] = mapped_column(String(8))
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # non-secret options only
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)


class EncryptedCredential(Base):
    """Broker API credentials, encrypted with Fernet. Plaintext is never stored or returned."""

    __tablename__ = "encrypted_credentials"
    id: Mapped[int] = mapped_column(primary_key=True)
    broker_account_id: Mapped[str] = mapped_column(ForeignKey("broker_accounts.id", ondelete="CASCADE"), unique=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    key_hint: Mapped[str] = mapped_column(String(8))  # last 4 chars of the API key, for display
    updated_at: Mapped[datetime] = mapped_column(TS, default=_now, onupdate=_now)


class InstrumentRow(Base):
    __tablename__ = "instruments"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    asset_class: Mapped[str] = mapped_column(String(16), index=True)
    spec: Mapped[dict] = mapped_column(JSON)  # serialized domain Instrument
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)  # delisted instruments stay, inactive


class BrokerSymbol(Base):
    __tablename__ = "broker_symbols"
    broker_account_id: Mapped[str] = mapped_column(ForeignKey("broker_accounts.id", ondelete="CASCADE"), primary_key=True)
    instrument_id: Mapped[str] = mapped_column(ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True)
    broker_symbol: Mapped[str] = mapped_column(String(64))


class FxRate(Base):
    __tablename__ = "fx_rates"
    id: Mapped[int] = mapped_column(primary_key=True)
    base: Mapped[str] = mapped_column(String(8))
    quote: Mapped[str] = mapped_column(String(8))
    ts: Mapped[datetime] = mapped_column(TS)
    rate: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    source: Mapped[str] = mapped_column(String(32))
    __table_args__ = (UniqueConstraint("base", "quote", "ts", "source"), Index("ix_fx_pair_ts", "base", "quote", "ts"))


class BarRow(Base):
    """OHLCV history. Timestamps are epoch milliseconds (bar open, UTC) to avoid any timezone ambiguity."""

    __tablename__ = "bars"
    instrument_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(8), primary_key=True)
    ts_ms: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(12))  # realtime | delayed | historical | simulated
    source: Mapped[str] = mapped_column(String(64))


class BarSeries(Base):
    """One row per stored (instrument, timeframe) series: lets the app list coverage for thousands of
    instruments without scanning the bars table. Maintained by BarStore on every write."""

    __tablename__ = "bar_series"
    instrument_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(8), primary_key=True)
    bars: Mapped[int] = mapped_column(Integer)
    first_ms: Mapped[int] = mapped_column(BigInteger)
    last_ms: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(12))
    source: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(TS, default=_now, onupdate=_now)


class StrategyDeployment(Base):
    __tablename__ = "strategy_deployments"
    id: Mapped[int] = mapped_column(primary_key=True)
    strategy: Mapped[str] = mapped_column(String(64))
    strategy_version: Mapped[str] = mapped_column(String(16))
    instrument_id: Mapped[str] = mapped_column(String(64))
    timeframe: Mapped[str] = mapped_column(String(8))
    broker_account_id: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)


class SignalRow(Base):
    __tablename__ = "signals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ts: Mapped[datetime] = mapped_column(TS, index=True)
    instrument_id: Mapped[str] = mapped_column(String(64), index=True)
    strategy: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(4))
    payload: Mapped[dict] = mapped_column(JSON)


class OrderRow(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)  # duplicate-order guard
    broker_account_id: Mapped[str] = mapped_column(String(64), index=True)
    is_simulated: Mapped[bool] = mapped_column(Boolean)  # paper vs real broker order
    instrument_id: Mapped[str] = mapped_column(String(64), index=True)
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[Decimal] = mapped_column(MONEY)
    status: Mapped[str] = mapped_column(String(20), index=True)
    broker_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)
    updated_at: Mapped[datetime] = mapped_column(TS, default=_now, onupdate=_now)


class FillRow(Base):
    __tablename__ = "fills"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    ts: Mapped[datetime] = mapped_column(TS)
    qty: Mapped[Decimal] = mapped_column(MONEY)
    price: Mapped[Decimal] = mapped_column(MONEY)
    commission: Mapped[Decimal] = mapped_column(MONEY, default=0)
    commission_currency: Mapped[str] = mapped_column(String(8))


class RiskEvent(Base):
    __tablename__ = "risk_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(TS, default=_now, index=True)
    kind: Mapped[str] = mapped_column(String(48))
    severity: Mapped[str] = mapped_column(String(12))
    detail: Mapped[dict] = mapped_column(JSON)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(TS, default=_now, index=True)
    category: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text, default="")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)
    config: Mapped[dict] = mapped_column(JSON)  # full inputs incl. data fingerprint => reproducible
    metrics: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16))


class Security(Base):
    """Global security master: one row per listing (a security on an exchange).

    `id` is the platform's stable identifier. Tickers change and are reused, so they are never
    used on their own to recognise a security: matching goes FIGI -> (ISIN, exchange) -> ticker.
    """

    __tablename__ = "securities"
    id: Mapped[int] = mapped_column(primary_key=True)
    figi: Mapped[str | None] = mapped_column(String(12), index=True, nullable=True)
    composite_figi: Mapped[str | None] = mapped_column(String(12), nullable=True)
    share_class_figi: Mapped[str | None] = mapped_column(String(12), index=True, nullable=True)
    isin: Mapped[str | None] = mapped_column(String(12), index=True, nullable=True)
    ticker: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(200), default="")
    exchange: Mapped[str] = mapped_column(String(8), index=True)  # platform exchange code
    mic: Mapped[str | None] = mapped_column(String(8), nullable=True)
    country: Mapped[str] = mapped_column(String(2), index=True)
    currency: Mapped[str] = mapped_column(String(8))
    security_type: Mapped[str] = mapped_column(String(24), index=True)
    raw_type: Mapped[str] = mapped_column(String(64), default="")
    sector: Mapped[str | None] = mapped_column(String(64), nullable=True)
    industry: Mapped[str | None] = mapped_column(String(128), nullable=True)
    market_cap: Mapped[Decimal | None] = mapped_column(Numeric(24, 2), nullable=True)
    listing_status: Mapped[str] = mapped_column(String(12), index=True, default="active")  # active | delisted
    trading_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    sources: Mapped[dict] = mapped_column(JSON, default=dict)  # provider -> {symbol, synced_at, missing_since}
    instrument_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # linked tradable instrument, if any
    figi_checked_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    first_seen: Mapped[datetime] = mapped_column(TS, default=_now)
    last_seen: Mapped[datetime] = mapped_column(TS, default=_now)
    last_synced: Mapped[datetime] = mapped_column(TS, default=_now)
    __table_args__ = (Index("ix_securities_exchange_ticker", "exchange", "ticker"), Index("ix_securities_name", "name"))


class SecurityEvent(Base):
    """Append-only history of what changed for a security and which source reported it."""

    __tablename__ = "security_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"), index=True)
    ts: Mapped[datetime] = mapped_column(TS, default=_now, index=True)
    kind: Mapped[str] = mapped_column(String(24))  # listed | delisted | relisted | ticker_changed | name_changed | type_changed | identifier_added
    old: Mapped[str | None] = mapped_column(String(200), nullable=True)
    new: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source: Mapped[str] = mapped_column(String(24))


class SyncRun(Base):
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(24), index=True)
    exchange: Mapped[str] = mapped_column(String(8), index=True)
    started_at: Mapped[datetime] = mapped_column(TS, default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    status: Mapped[str] = mapped_column(String(12))  # ok | failed
    counts: Mapped[dict] = mapped_column(JSON, default=dict)
    message: Mapped[str] = mapped_column(Text, default="")


class InstrumentMetrics(Base):
    """Latest daily metrics per instrument (one row each), recomputed after price updates. Feeds the scanner and rankings."""

    __tablename__ = "instrument_metrics"
    instrument_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    as_of: Mapped[str] = mapped_column(String(10), index=True)  # date of the last bar used (YYYY-MM-DD)
    computed_at: Mapped[datetime] = mapped_column(TS, default=_now)
    data_kind: Mapped[str] = mapped_column(String(12))
    values: Mapped[dict] = mapped_column(JSON)
    previous_regime: Mapped[str | None] = mapped_column(String(32), nullable=True)  # regime at the previous computation


class SavedScan(Base):
    __tablename__ = "saved_scans"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    definition: Mapped[dict] = mapped_column(JSON)
    run_after_update: Mapped[bool] = mapped_column(Boolean, default=False)  # event-triggered: runs whenever metrics are recomputed
    notify: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    last_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)


class Watchlist(Base):
    __tablename__ = "watchlists"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    instrument_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)


class ResearchItem(Base):
    """AI research artefacts: reports, proposed strategy configurations, trained model records."""

    __tablename__ = "research_items"
    __table_args__ = (Index("ix_research_kind_title_created", "kind", "title", "created_at"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # report | proposal | model
    status: Mapped[str] = mapped_column(String(16), default="new")
    created_at: Mapped[datetime] = mapped_column(TS, default=_now, index=True)
    title: Mapped[str] = mapped_column(String(200))
    payload: Mapped[dict] = mapped_column(JSON)


class Experiment(Base):
    """A strategy's life: from a research hypothesis to an approved (or rejected / retired) strategy. One row per
    hypothesis; every change of status is kept in `history` (who, when, why, on what evidence)."""

    __tablename__ = "experiments"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    strategy: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # registered strategy that implements it
    family: Mapped[str | None] = mapped_column(String(32), nullable=True)
    hypothesis: Mapped[str] = mapped_column(Text, default="")
    sources: Mapped[list] = mapped_column(JSON, default=list)  # papers, links, observations
    spec: Mapped[dict] = mapped_column(JSON, default=dict)     # instruments, timeframes, params, features, data requirements
    status: Mapped[str] = mapped_column(String(16), index=True, default="research")
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)
    updated_at: Mapped[datetime] = mapped_column(TS, default=_now, onupdate=_now)
    review_due: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    history: Mapped[list] = mapped_column(JSON, default=list)
    notes: Mapped[str] = mapped_column(Text, default="")


class ResearchSource(Base):
    """A source of research hypotheses: a paper (PDF) or a text uploaded by a person, or a link kept as a reference (never
    fetched). `analyses` keeps every AI reading of it (model, tokens, cost, hypotheses), newest last; `hypotheses` is the
    latest one, each with the experiment it was registered as, if any."""

    __tablename__ = "research_sources"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(8))  # pdf | text | link
    url: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    filename: Mapped[str | None] = mapped_column(String(300), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # the PDF
    text: Mapped[str] = mapped_column(Text, default="")                        # a pasted text, or notes on a link
    status: Mapped[str] = mapped_column(String(16), default="new")              # new | analyzing | analyzed | error
    error: Mapped[str] = mapped_column(Text, default="")
    analyses: Mapped[list] = mapped_column(JSON, default=list)
    hypotheses: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(TS, default=_now)
    updated_at: Mapped[datetime] = mapped_column(TS, default=_now, onupdate=_now)


class AuditEntry(Base):
    """Append-only audit trail. Never updated or deleted by application code."""

    __tablename__ = "audit_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(TS, default=_now, index=True)
    actor: Mapped[str] = mapped_column(String(320))  # user email, "system" or "ai"
    action: Mapped[str] = mapped_column(String(64), index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class DataSeries(Base):
    """Catalog of the data platform: one row per series stored in the Parquet lake (app.datahub), kept up to date on
    every write so coverage and freshness can be listed without opening a file. `timeframe` is empty where it does not apply."""

    __tablename__ = "data_series"
    dataset: Mapped[str] = mapped_column(String(32), primary_key=True)
    provider: Mapped[str] = mapped_column(String(24), primary_key=True)
    key: Mapped[str] = mapped_column(String(96), primary_key=True)  # venue symbol, series id, CIK, coin id
    timeframe: Mapped[str] = mapped_column(String(8), primary_key=True, default="")
    rows: Mapped[int] = mapped_column(BigInteger, default=0)
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    first_ts: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    last_ts: Mapped[datetime | None] = mapped_column(TS, nullable=True)  # newest event stored
    cadence_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)  # expected spacing of events, for freshness
    last_ingested_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    last_status: Mapped[str] = mapped_column(String(12), default="ok")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class DataIngestionRun(Base):
    """Append-only log of what was fetched from which provider: request counts, latency, rows written and the
    data-quality report of the batch. Provider availability and ingestion speed are read from here."""

    __tablename__ = "data_ingestion_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(24), index=True)
    dataset: Mapped[str] = mapped_column(String(32), index=True)
    key: Mapped[str] = mapped_column(String(96))
    timeframe: Mapped[str] = mapped_column(String(8), default="")
    started_at: Mapped[datetime] = mapped_column(TS, default=_now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(TS, nullable=True)
    status: Mapped[str] = mapped_column(String(12))  # ok | empty | failed | limited | disabled
    requests: Mapped[int] = mapped_column(Integer, default=0)
    rate_limited: Mapped[int] = mapped_column(Integer, default=0)
    fetch_ms: Mapped[int] = mapped_column(Integer, default=0)
    write_ms: Mapped[int] = mapped_column(Integer, default=0)
    rows_in: Mapped[int] = mapped_column(Integer, default=0)
    rows_new: Mapped[int] = mapped_column(Integer, default=0)
    rows_revised: Mapped[int] = mapped_column(Integer, default=0)
    quality: Mapped[dict] = mapped_column(JSON, default=dict)
    message: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(320), default="system")
