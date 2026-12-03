"""Alpaca Markets adapter (official Trading API v2 over REST).

Paper and live are separate endpoints with separate credentials. Without a `LiveAuthorization` the adapter can
only ever talk to the paper endpoint; the live endpoint is reachable only through the platform's live gate.

Virtual capital: an Alpaca paper account starts with a large USD balance that has nothing to do with the capital
the user wants to trade. The adapter therefore reports a *virtual* balance: the configured capital, converted to
the account currency once (at the rate recorded when the account was linked), plus the profit and loss the broker
account has made since then. Position sizing and every risk limit work on that figure. The broker's real buying
power is checked separately before an order is sent and is never presented as the user's capital.

VERIFICATION STATUS: written from Alpaca's API documentation and tested against an emulated API. It has not been
exercised with real Alpaca credentials.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import httpx
import pandas as pd

from ..core.logging import get_logger
from ..domain.models import AccountBalance, AssetClass, Order, OrderStatus, OrderType, Position, Quote, Side
from ..instruments.registry import InstrumentRegistry, market_of
from ..live_trading.gate import LiveAuthorization, require_valid
from ..market_data.quality import DataKind
from ..market_data.sources import Dataset
from ..market_data.timeframes import OHLCV
from .base import BrokerAdapter, BrokerCapabilities, BrokerError, ConnectionLost, OrderRejected, RateLimited

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"

_STATUS = {
    "new": OrderStatus.SUBMITTED, "accepted": OrderStatus.SUBMITTED, "pending_new": OrderStatus.SUBMITTED, "accepted_for_bidding": OrderStatus.SUBMITTED,
    "pending_cancel": OrderStatus.SUBMITTED, "pending_replace": OrderStatus.SUBMITTED, "held": OrderStatus.SUBMITTED, "calculated": OrderStatus.SUBMITTED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED, "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED, "expired": OrderStatus.CANCELLED, "done_for_day": OrderStatus.CANCELLED, "replaced": OrderStatus.CANCELLED,
    "stopped": OrderStatus.CANCELLED, "rejected": OrderStatus.REJECTED, "suspended": OrderStatus.REJECTED,
}
_TYPE = {OrderType.MARKET: "market", OrderType.LIMIT: "limit", OrderType.STOP: "stop", OrderType.STOP_LIMIT: "stop_limit"}
_TIMEFRAME = {"1m": "1Min", "5m": "5Min", "15m": "15Min", "30m": "30Min", "1h": "1Hour", "4h": "4Hour", "1d": "1Day", "1w": "1Week"}

log = get_logger(__name__)


class AlpacaAdapter(BrokerAdapter):
    def __init__(self, broker_id: str, registry: InstrumentRegistry, key: str, secret: str, virtual_capital: float | None = None,
                 capital_fx: float | None = None, authorization: LiveAuthorization | None = None, feed: str = "iex",
                 client: httpx.Client | None = None, state: dict | None = None, trading_url: str | None = None, data_url: str | None = None) -> None:
        """`virtual_capital` is in the platform's base currency; `capital_fx` converts one unit of it into the account
        currency at linking time. `state` restores the baseline saved by an earlier connection."""
        super().__init__(broker_id, registry)
        self._authorization = authorization
        if authorization is not None:
            require_valid(authorization)
        # The endpoint follows from the authorization alone: no setting, parameter or AI output can pick the live one.
        self.trading_url = (trading_url or (LIVE_URL if authorization is not None else PAPER_URL)).rstrip("/")
        self.data_url = (data_url or DATA_URL).rstrip("/")
        self.feed = feed
        self._headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self._has_keys = bool(key and secret)
        self.client = client or httpx.Client(timeout=15)
        self.virtual_capital, self.capital_fx = virtual_capital, capital_fx
        self.state: dict = dict(state or {})
        self.assets: dict[str, dict] = {}
        self._caps: BrokerCapabilities | None = None
        # The account and its positions are read at most once per `snapshot_ttl` seconds: the platform values the
        # portfolio many times a minute, and Alpaca allows about 200 requests a minute in total.
        self.snapshot_ttl = 15.0
        self._snapshot: dict | None = None  # {"at": monotonic time, "account": {...}, "positions": [...]}
        self.last_error: str | None = None
        self.account_currency = "USD"

    @property
    def is_live(self) -> bool:
        return self._authorization is not None

    @property
    def environment(self) -> str:
        return "live" if self.is_live else "paper"

    # ---- transport
    def _call(self, method: str, url: str, **kw):
        try:
            r = self.client.request(method, url, headers=self._headers, **kw)
        except httpx.TimeoutException as exc:
            raise ConnectionLost(f"Alpaca did not answer in time ({type(exc).__name__})") from None
        except httpx.HTTPError as exc:
            raise ConnectionLost(f"Alpaca is unreachable ({type(exc).__name__})") from None
        if r.status_code == 429:
            retry = r.headers.get("Retry-After")
            raise RateLimited("Alpaca rate limit reached", float(retry) if retry and retry.replace(".", "", 1).isdigit() else None)
        if r.status_code >= 500:
            raise ConnectionLost(f"Alpaca server error {r.status_code}")
        if r.status_code in (401, 403) and "/v2/orders" not in url:
            raise BrokerError("Alpaca rejected the API key for this endpoint. Paper keys work only on the paper endpoint and live keys only on the live one.")
        if r.status_code in (400, 403, 422):
            try:
                message = r.json().get("message", r.text)
            except ValueError:
                message = r.text
            raise OrderRejected(f"Alpaca: {str(message)[:300]}")
        if r.status_code == 404:
            raise BrokerError("Alpaca: not found")
        if r.status_code == 204:
            return None
        try:
            return r.json()
        except ValueError:
            raise BrokerError("Alpaca returned an unreadable answer") from None

    def _trading(self, method: str, path: str, **kw):
        return self._call(method, self.trading_url + path, **kw)

    # ---- lifecycle
    def connect(self) -> None:
        if not self._has_keys:
            raise BrokerError("Alpaca needs an API key and secret")
        if self.is_live:
            require_valid(self._authorization)
        account = self._trading("GET", "/v2/account")
        if account.get("account_blocked") or account.get("trading_blocked"):
            raise BrokerError("This Alpaca account is blocked from trading")
        self.account_currency = account.get("currency", "USD")
        equity = float(account["equity"])
        if self.virtual_capital is not None and "baseline_equity" not in self.state:
            if not self.capital_fx or self.capital_fx <= 0:
                raise BrokerError("An exchange rate is needed to convert the virtual capital into the account currency")
            self.state = {"baseline_equity": equity, "virtual_capital_base": self.virtual_capital, "capital_fx": self.capital_fx,
                          "virtual_start": self.virtual_capital * self.capital_fx, "linked_at": datetime.now(timezone.utc).isoformat(),
                          "ledger": [{"ts": datetime.now(timezone.utc).isoformat(), "kind": "initial_capital", "amount_base": self.virtual_capital,
                                      "fx": self.capital_fx, "amount_account": self.virtual_capital * self.capital_fx}]}
        self.assets = {}
        for asset_class in ("us_equity", "crypto"):
            for a in self._trading("GET", "/v2/assets", params={"status": "active", "asset_class": asset_class}) or []:
                self.assets[a["symbol"]] = a
        self.map_instruments()
        self._caps = BrokerCapabilities(
            asset_classes=frozenset({AssetClass.STOCK, AssetClass.ETF, AssetClass.CRYPTO}),
            order_types=frozenset({OrderType.MARKET, OrderType.LIMIT, OrderType.STOP, OrderType.STOP_LIMIT}),
            supports_short=True, supports_reduce_only=False, supports_historical_data=True, supports_bid_ask=True,
            timeframes=frozenset(_TIMEFRAME), is_simulated=False, trading_enabled=True)

    @staticmethod
    def _native(inst) -> str | None:
        if inst.asset_class in (AssetClass.STOCK, AssetClass.ETF) and market_of(inst) == "US":
            return inst.symbol
        if inst.asset_class is AssetClass.CRYPTO and inst.quote_currency in ("USD", "USDT", "USDC"):
            return inst.symbol
        return None

    def disconnect(self) -> None:
        self._caps = None

    def is_connected(self) -> bool:
        return self._caps is not None

    @property
    def capabilities(self) -> BrokerCapabilities:
        if self._caps is None:
            raise BrokerError(f"{self.broker_id} is not connected")
        return self._caps

    def _symbol(self, instrument_id: str) -> str:
        return self.registry.to_broker(self.broker_id, instrument_id)

    def _asset(self, instrument_id: str) -> dict:
        return self.assets.get(self._symbol(instrument_id), {})

    # ---- account
    def _refresh(self, force: bool = False) -> dict:
        """Account and positions in one go, cached. If Alpaca cannot be read, the last good snapshot is served and the
        problem is recorded (callers that must not act on old figures check `stale`); with no snapshot at all, it raises."""
        import time

        now = time.monotonic()
        if not force and self._snapshot is not None and now - self._snapshot["at"] < self.snapshot_ttl:
            return self._snapshot
        try:
            account = self._trading("GET", "/v2/account")
            positions = self._trading("GET", "/v2/positions") or []
        except BrokerError as exc:
            self.last_error = str(exc)
            if self._snapshot is None:
                raise
            # Served as the last known figures, flagged stale; Alpaca is asked again only after the interval, not on every call.
            self._snapshot = {**self._snapshot, "at": now, "stale": True, "error": str(exc)}
            return self._snapshot
        self.last_error = None
        self._snapshot = {"at": now, "account": account, "positions": positions, "stale": False, "error": None}
        return self._snapshot

    def invalidate(self) -> None:
        """Forget the cached account and positions (after an order changed them)."""
        if self._snapshot is not None:
            self._snapshot = {**self._snapshot, "at": float("-inf")}

    # A resting order reserves the shares it covers ("held for orders"): nothing else may sell them meanwhile, and a
    # position cannot be turned the other way in one order.
    orders_reserve_position = True
    supports_oco = True  # stocks and ETFs, whole shares: take profit and stop held together by Alpaca
    whole_units_for_short = True  # stocks and ETFs: fractional quantities can be bought and sold, never sold short

    def map_instruments(self) -> int:
        """Link every platform instrument Alpaca lists to its Alpaca symbol. Called on connect and again whenever
        instruments are added (the Autopilot adds stocks, ETFs and crypto pairs over time): an instrument added after the
        account was connected must be tradable here too. Returns how many were newly linked."""
        added = 0
        taken = {self.registry.to_broker(self.broker_id, i.id) for i in self.registry.all() if self.registry.is_mapped(self.broker_id, i.id)}
        for inst in self.registry.all():
            symbol = self._native(inst)
            if symbol and symbol in taken and not self.registry.is_mapped(self.broker_id, inst.id):
                continue  # one Alpaca symbol, one instrument (e.g. STOCK:TQQQ next to ETF:TQQQ): positions must not be shared
            if symbol and symbol in self.assets and not self.registry.is_mapped(self.broker_id, inst.id):
                taken.add(symbol)
                self.registry.map_symbol(self.broker_id, inst.id, symbol)
                added += 1
            if symbol and symbol in self.assets:
                self._apply_order_size_rules(inst, self.assets[symbol])
        return added

    def _apply_order_size_rules(self, inst, asset: dict) -> None:
        """Alpaca publishes, per crypto pair, the smallest order (`min_order_size`) and the step of quantities
        (`min_trade_increment`). An order off them is refused at Alpaca. The instrument takes them where they are
        STRICTER than its own: the lot is never made finer (very fine lots on large quantities lose float precision in
        the lot check), and the minimum is never lowered."""
        if inst.asset_class.value != "crypto":
            return
        try:
            step = float(asset.get("min_trade_increment") or 0)
            minimum = float(asset.get("min_order_size") or 0)
        except (TypeError, ValueError):
            log.warning("alpaca_order_size_rules_unreadable", symbol=asset.get("symbol"))
            return
        lot = inst.lot_size
        if step > lot:
            lot = step
        min_qty = max(inst.min_qty or 0.0, minimum, lot)
        if minimum > 0:  # the minimum must be a whole number of lots, rounded UP so that Alpaca's minimum is met
            min_qty = max(min_qty, math.ceil(minimum / lot - 1e-9) * lot)
        if lot != inst.lot_size or abs(min_qty - (inst.min_qty or 0.0)) > 1e-15:
            self.registry.register(inst.model_copy(update={"lot_size": lot, "min_qty": round(min_qty, 12)}))
            log.info("alpaca_order_size_rules", instrument_id=inst.id, lot_size=lot, min_qty=min_qty)

    @property
    def stale(self) -> bool:
        return bool(self._snapshot and self._snapshot.get("stale"))

    def broker_account(self) -> dict:
        """The broker's own figures, in the account currency. Not the user's capital when a virtual capital is set."""
        snap = self._refresh()
        a = snap["account"]
        return {"currency": a.get("currency", "USD"), "equity": float(a["equity"]), "cash": float(a["cash"]), "buying_power": float(a.get("buying_power", 0)),
                "status": a.get("status"), "pattern_day_trader": a.get("pattern_day_trader"), "environment": self.environment,
                "stale": snap.get("stale", False), "error": snap.get("error")}

    @property
    def capital_basis(self) -> str:
        """What the reported equity stands for. When it changes (virtual capital set up, a deposit or a withdrawal), the
        jump in equity is capital moving, not a gain or a loss."""
        if "baseline_equity" not in self.state:
            return "account"
        return f"virtual:{self.state.get('linked_at')}:{self.state.get('virtual_start'):.6f}"

    def get_account_balance(self) -> AccountBalance:
        a = self.broker_account()
        if "baseline_equity" not in self.state:
            return AccountBalance(broker_id=self.broker_id, currency=a["currency"], cash=a["cash"], equity=a["equity"])
        equity = self.state["virtual_start"] + (a["equity"] - self.state["baseline_equity"])
        held = sum(abs(p.qty) * (p.last_price or p.avg_price or 0.0) for p in self.get_positions())
        return AccountBalance(broker_id=self.broker_id, currency=a["currency"], cash=equity - held, equity=equity)

    def adjust_virtual_capital(self, amount_base: float, fx: float, kind: str) -> dict:
        """A virtual deposit (positive) or withdrawal (negative), in base currency, converted at the given rate and recorded."""
        if "virtual_start" not in self.state:
            raise BrokerError("This account has no virtual capital")
        if fx <= 0:
            raise BrokerError("A positive exchange rate is required")
        entry = {"ts": datetime.now(timezone.utc).isoformat(), "kind": kind, "amount_base": amount_base, "fx": fx, "amount_account": amount_base * fx}
        if self.state["virtual_start"] + entry["amount_account"] <= 0:
            raise BrokerError("A withdrawal cannot exceed the virtual capital")
        self.state = {**self.state, "virtual_start": self.state["virtual_start"] + entry["amount_account"], "ledger": [*self.state["ledger"], entry]}
        return entry

    def to_state(self) -> dict:
        return dict(self.state)

    def get_positions(self) -> list[Position]:
        reverse = {self.registry.to_broker(self.broker_id, i.id): i.id for i in self.registry.all() if self.registry.is_mapped(self.broker_id, i.id)}
        out = []
        for p in self._refresh()["positions"]:
            iid = reverse.get(p["symbol"]) or reverse.get(p["symbol"].replace("USD", "/USD") if "/" not in p["symbol"] else p["symbol"])
            if iid is None:
                continue  # held at the broker but not an instrument the platform trades
            qty = float(p["qty"]) * (-1 if p.get("side") == "short" and float(p["qty"]) > 0 else 1)
            out.append(Position(broker_id=self.broker_id, instrument_id=iid, qty=qty, avg_price=float(p["avg_entry_price"]),
                                last_price=float(p["current_price"]) if p.get("current_price") else None))
        return out

    # ---- market data
    def get_market_data(self, instrument_id: str) -> Quote:
        symbol, inst = self._symbol(instrument_id), self.registry.get(instrument_id)
        if inst.asset_class is AssetClass.CRYPTO:
            q = self._call("GET", f"{self.data_url}/v1beta3/crypto/us/latest/quotes", params={"symbols": symbol})["quotes"][symbol]
        else:
            q = self._call("GET", f"{self.data_url}/v2/stocks/{symbol}/quotes/latest", params={"feed": self.feed})["quote"]
        return Quote(instrument_id=instrument_id, ts=pd.Timestamp(q["t"]).to_pydatetime(), bid=float(q["bp"]) or None, ask=float(q["ap"]) or None,
                     kind="realtime")

    def get_historical_data(self, instrument_id: str, timeframe: str, limit: int = 500) -> Dataset:
        symbol, inst = self._symbol(instrument_id), self.registry.get(instrument_id)
        crypto = inst.asset_class is AssetClass.CRYPTO
        url = f"{self.data_url}/v1beta3/crypto/us/bars" if crypto else f"{self.data_url}/v2/stocks/bars"
        params = {"symbols": symbol, "timeframe": _TIMEFRAME[timeframe], "limit": min(limit, 10_000), "sort": "desc",
                  "start": (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=3650)).strftime("%Y-%m-%dT%H:%M:%SZ")} | ({} if crypto else {"feed": self.feed, "adjustment": "all"})
        rows = (self._call("GET", url, params=params).get("bars") or {}).get(symbol) or []
        frame = pd.DataFrame([[b["o"], b["h"], b["l"], b["c"], b["v"]] for b in rows], columns=OHLCV,
                             index=pd.DatetimeIndex([pd.Timestamp(b["t"]) for b in rows], name="ts")).sort_index()
        return Dataset(frame, DataKind.REALTIME, f"alpaca:{self.feed if not crypto else 'crypto'}")

    # Alpaca's published fees, lowest volume tier: US stocks and ETFs commission-free; crypto 0.25% taker, 0.15% maker
    # (the same figures as docs/report-crypto-exits.md). Regulatory fees on stock sales (fractions of a basis point) are
    # left out.
    CRYPTO_TAKER, CRYPTO_MAKER = 0.0025, 0.0015

    def fee_schedule(self) -> dict | None:
        from ..domain.fees import CommissionModel

        return {"stock": CommissionModel(), "etf": CommissionModel(),
                "crypto": CommissionModel(rate=self.CRYPTO_TAKER, maker_rate=self.CRYPTO_MAKER)}

    # ---- orders
    flips_in_one_order = False  # Alpaca refuses an order that would turn a position the other way

    def can_short(self, inst) -> bool:
        """Alpaca: no short sales of crypto; stocks only when Alpaca lists them as shortable and easy to borrow."""
        if inst.asset_class is AssetClass.CRYPTO or not super().can_short(inst):
            return False
        asset = self.assets.get(self._native(inst) or "", {})
        return bool(asset.get("shortable", False)) and self._easy_to_borrow(asset)

    @staticmethod
    def _easy_to_borrow(asset: dict) -> bool:
        """Alpaca's `borrow_status` ("easy_to_borrow" / "hard_to_borrow") when present; the older `easy_to_borrow`
        flag is deprecated (alpaca-py 0.45) and read only when `borrow_status` is missing."""
        if asset.get("borrow_status"):
            return asset["borrow_status"] == "easy_to_borrow"
        return asset.get("easy_to_borrow") is not False

    def instrument_reasons(self, order: Order) -> list[str]:
        inst, asset, reasons = self.registry.get(order.instrument_id), self._asset(order.instrument_id), []
        if not asset or not asset.get("tradable", False):
            return [f"{inst.symbol} is not tradable at Alpaca"]
        crypto = inst.asset_class is AssetClass.CRYPTO
        if order.side is Side.SELL and not order.reduce_only and (crypto or not asset.get("shortable", False)):
            reasons.append(f"{inst.symbol} cannot be sold short at Alpaca")
        if order.side is Side.SELL and not order.reduce_only and not crypto and asset.get("shortable", False) and not self._easy_to_borrow(asset):
            reasons.append(f"{inst.symbol} is not easy to borrow: Alpaca opens short sales only in easy-to-borrow stocks")
        if crypto and order.type is OrderType.STOP:
            reasons.append("Alpaca does not accept plain stop orders for crypto")
        if order.oco:
            if crypto:
                reasons.append("Alpaca does not hold one-cancels-other exits for crypto")
            if abs(order.qty - round(order.qty)) > 1e-9:
                reasons.append("Alpaca holds one-cancels-other exits for whole shares only")
            return reasons
        if order.reduce_only and order.type is OrderType.LIMIT:
            # Alpaca reserves the shares for the first resting sell order, so a target cannot rest next to the stop.
            reasons.append("a take-profit cannot rest at Alpaca next to the stop on the same shares; the platform watches the target itself")
        if not crypto and order.side is Side.SELL and not order.reduce_only and abs(order.qty - round(order.qty)) > 1e-9:
            reasons.append("Alpaca does not sell fractions of a share short: a short sale must be whole shares")
        if not crypto and abs(order.qty - round(order.qty)) > 1e-9 and (order.type is not OrderType.MARKET or not asset.get("fractionable", False)):
            reasons.append("fractional share quantities are accepted only for market orders in fractionable stocks")
        price = order.limit_price or order.stop_price
        if not crypto and price and order.qty * price < 1.0:
            reasons.append("Alpaca does not accept orders worth less than 1 USD")
        if not order.reduce_only and order.side is Side.BUY:
            try:
                power = self.broker_account()["buying_power"]
                price = order.limit_price or order.stop_price
                if price and order.qty * price > power:
                    reasons.append(f"the order needs {order.qty * price:.2f} but the broker's buying power is {power:.2f}")
            except BrokerError:
                pass  # the order itself will fail loudly if the broker cannot be reached
        return reasons

    def market_open(self) -> dict:
        c = self._trading("GET", "/v2/clock")
        return {"is_open": bool(c.get("is_open")), "next_open": c.get("next_open"), "next_close": c.get("next_close")}

    def _to_order(self, raw: dict, base: Order) -> Order:
        legs = raw.get("legs") or []
        if legs:
            # A one-cancels-other exit: the take-profit limit (the order itself) and its stop leg. Whichever executed gives
            # the fill, its price and the exit's reason.
            parts = [raw, *legs]
            filled_parts = [(float(p.get("filled_qty") or 0), float(p["filled_avg_price"]) if p.get("filled_avg_price") else None, p) for p in parts]
            filled = sum(q for q, _, _ in filled_parts)
            price = (sum(q * (px or 0) for q, px, _ in filled_parts) / filled) if filled else None
            if any(p.get("status") == "filled" for p in parts):
                status = OrderStatus.FILLED
            elif all(p.get("status") in ("canceled", "expired", "rejected", "replaced") for p in parts):
                status = OrderStatus.CANCELLED
            else:
                status = OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.SUBMITTED
            which = next((("stop_loss" if p is not raw else "take_profit") for q, _, p in filled_parts if q > 0), None)
            return base.model_copy(update={"status": status, "filled_qty": filled, "avg_fill_price": price, "broker_order_id": raw.get("id"),
                                           "is_simulated": False, "updated_at": datetime.now(timezone.utc), "reason": which or base.reason})
        filled = float(raw.get("filled_qty") or 0)
        status = _STATUS.get(raw.get("status", ""), OrderStatus.SUBMITTED)
        if status is OrderStatus.SUBMITTED and filled > 0:
            status = OrderStatus.PARTIALLY_FILLED
        return base.model_copy(update={
            "status": status, "filled_qty": filled, "avg_fill_price": float(raw["filled_avg_price"]) if raw.get("filled_avg_price") else None,
            "broker_order_id": raw.get("id"), "is_simulated": False, "updated_at": datetime.now(timezone.utc),
            "reason": base.reason if status is not OrderStatus.REJECTED else f"{base.reason or ''} | rejected by Alpaca".strip(" |")})

    def submit_order(self, order: Order) -> Order:
        self.invalidate()
        inst = self.registry.get(order.instrument_id)
        crypto = inst.asset_class is AssetClass.CRYPTO
        body: dict = {"symbol": self._symbol(order.instrument_id), "qty": f"{order.qty:.9f}".rstrip("0").rstrip("."), "side": order.side.value.lower(),
                      "type": _TYPE[order.type], "client_order_id": order.client_order_id,
                      # Stocks: market orders are for today's session; resting stops and limits stay until cancelled.
                      "time_in_force": "gtc" if crypto or order.type is not OrderType.MARKET else "day"}
        if order.oco:
            # One exit order with two triggers; Alpaca cancels the other when one executes.
            body.update(type="limit", time_in_force="gtc", order_class="oco", take_profit={"limit_price": str(order.limit_price)},
                        stop_loss={"stop_price": str(order.stop_price)})
            return self._to_order(self._trading("POST", "/v2/orders", json=body), order)
        if order.limit_price is not None:
            body["limit_price"] = str(order.limit_price)
        if order.stop_price is not None:
            body["stop_price"] = str(order.stop_price)
        return self._to_order(self._trading("POST", "/v2/orders", json=body), order)

    def cancel_order(self, order: Order) -> Order:
        self.invalidate()
        if order.broker_order_id is None:
            raise BrokerError(f"Order {order.id} was never accepted by Alpaca")
        try:
            self._trading("DELETE", f"/v2/orders/{order.broker_order_id}")
        except OrderRejected:
            pass  # already filled or cancelled: the status read below tells which
        return self.get_order_status(order)

    def replace_order(self, order: Order, qty: float | None = None, limit_price: float | None = None, stop_price: float | None = None) -> Order:
        """Modify a working order. Alpaca replaces it with a new one; the platform's order keeps its identity."""
        self.invalidate()
        if order.broker_order_id is None:
            raise BrokerError(f"Order {order.id} was never accepted by Alpaca")
        body = {k: str(v) for k, v in (("qty", qty), ("limit_price", limit_price), ("stop_price", stop_price)) if v is not None}
        raw = self._trading("PATCH", f"/v2/orders/{order.broker_order_id}", json=body)
        updated = order.model_copy(update={k: v for k, v in (("qty", qty), ("limit_price", limit_price), ("stop_price", stop_price)) if v is not None})
        return self._to_order(raw, updated)

    def get_order_status(self, order: Order) -> Order:
        self.invalidate()
        if order.broker_order_id is None:
            found = self.find_order(order.client_order_id, order.instrument_id)
            if found is None:
                raise BrokerError(f"Order {order.id} is unknown to Alpaca")
            return found.model_copy(update={"id": order.id, "strategy": order.strategy, "signal_id": order.signal_id, "reason": order.reason,
                                            "reduce_only": order.reduce_only, "created_at": order.created_at})
        return self._to_order(self._trading("GET", f"/v2/orders/{order.broker_order_id}", params={"nested": "true"}), order)

    def find_order(self, client_order_id: str, instrument_id: str) -> Order | None:
        try:
            raw = self._trading("GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_order_id})
        except BrokerError as exc:
            if "not found" in str(exc):
                return None
            raise
        base = Order(client_order_id=client_order_id, broker_id=self.broker_id, instrument_id=instrument_id, side=Side(raw["side"].lower()),
                     qty=float(raw["qty"]), type={v: k for k, v in _TYPE.items()}[raw["type"]],
                     limit_price=float(raw["limit_price"]) if raw.get("limit_price") else None, stop_price=float(raw["stop_price"]) if raw.get("stop_price") else None)
        return self._to_order(raw, base)

    def closed_outside(self, instrument_id: str, side: str, known_client_ids: set[str], since: datetime | None = None) -> float | None:
        """Average fill price of the most recent filled order on this instrument and side that the platform did not send
        (the user's own close in Alpaca's app or website), or None when there is none. Only orders filled at or after
        `since` (the opening of the position) count: an older fill belongs to another position and its price says nothing
        about this close."""
        rows = self._trading("GET", "/v2/orders", params={"status": "closed", "symbols": self._symbol(instrument_id), "limit": 50,
                                                          "direction": "desc"}) or []
        for raw in rows:
            if not (raw.get("side", "").lower() == side and raw.get("status") == "filled" and raw.get("client_order_id") not in known_client_ids
                    and raw.get("filled_avg_price")):
                continue
            if since is not None:
                filled = pd.Timestamp(raw["filled_at"]) if raw.get("filled_at") else None
                if filled is None or filled < pd.Timestamp(since):
                    continue  # no time, or before this position existed
            return float(raw["filled_avg_price"])
        return None

    def foreign_platform_orders(self, known_client_ids: set[str], since: datetime) -> list[dict]:
        """Recent orders on this account whose client id has THIS platform's format but that this instance never sent:
        the mark of a second copy of the platform trading the same account (e.g. an older installation still running)."""
        from ..execution.engine import looks_like_platform_order

        rows = self._trading("GET", "/v2/orders", params={"status": "all", "limit": 200, "direction": "desc",
                                                          "after": pd.Timestamp(since).strftime("%Y-%m-%dT%H:%M:%SZ")}) or []
        return [{"client_order_id": r.get("client_order_id"), "symbol": r.get("symbol"), "side": r.get("side"), "qty": r.get("qty"),
                 "status": r.get("status"), "submitted_at": r.get("submitted_at")}
                for r in rows if looks_like_platform_order(r.get("client_order_id") or "") and r.get("client_order_id") not in known_client_ids]

    def get_open_orders(self) -> list[Order]:
        reverse = {self.registry.to_broker(self.broker_id, i.id): i.id for i in self.registry.all() if self.registry.is_mapped(self.broker_id, i.id)}
        out = []
        for raw in self._trading("GET", "/v2/orders", params={"status": "open", "limit": 500}) or []:
            iid = reverse.get(raw["symbol"])
            if iid is None:
                continue
            base = Order(client_order_id=raw.get("client_order_id") or raw["id"], broker_id=self.broker_id, instrument_id=iid, side=Side(raw["side"].lower()),
                         qty=float(raw["qty"]), type={v: k for k, v in _TYPE.items()}.get(raw["type"], OrderType.MARKET),
                         limit_price=float(raw["limit_price"]) if raw.get("limit_price") else None, stop_price=float(raw["stop_price"]) if raw.get("stop_price") else None)
            out.append(self._to_order(raw, base))
        return out
