"""Risk sizing with costs, stale-data and spread guards, semi-automatic proposals, and the Alpaca adapter."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.brokers.alpaca_adapter import LIVE_URL, PAPER_URL, AlpacaAdapter
from app.brokers.base import BrokerError, ConnectionLost, OrderRejected, RateLimited
from app.core.config import Settings
from app.database.base import Database
from app.database.models import AuditEntry, BrokerAccount, Notification
from app.database.settings_store import RiskLimits, UserSettings, initial_settings, save_settings
from app.domain.models import AssetClass, Instrument, Order, OrderStatus, OrderType, Side
from app.execution.runtime import RuntimeError_, TradingRuntime
from app.instruments.registry import InstrumentRegistry, default_instruments
from app.live_trading.gate import LiveTradingNotAuthorized, authorize_live_trading
from app.risk.engine import RiskEngine
from app.risk.models import OrderIntent, PortfolioState
from app.risk.sizing import position_size
from tests.integration.test_live import Feeder

T0 = datetime(2026, 11, 13, 15, 0, 0, tzinfo=timezone.utc)  # a Friday, inside the US session
STOCK = Instrument(id="STOCK:X", asset_class=AssetClass.STOCK, symbol="X", quote_currency="USD", calendar="XNYS", lot_size=1, min_qty=1)


def test_position_size_keeps_the_loss_including_costs_within_the_risk_budget():
    # 1,000 EUR at 2% = 20 EUR. Stop 2.00 USD away, 0.50 USD of estimated costs per share, 1 USD = 0.90 EUR.
    plain = position_size(1000, 0.02, 2.0, 100.0, STOCK, 0.9)
    with_costs = position_size(1000, 0.02, 2.0, 100.0, STOCK, 0.9, cost_per_unit=0.5)
    assert (plain, with_costs) == (11, 8)                 # 20 / (2.0 * 0.9) = 11.1 ; 20 / (2.5 * 0.9) = 8.9, rounded down
    assert with_costs * 2.5 * 0.9 <= 20 < plain * 2.5 * 0.9   # the uncorrected size would lose 24.75 EUR at the stop
    assert position_size(1000, 0.02, 2.0, 100.0, STOCK, 0.9, cost_per_unit=0.5, max_notional=300) == 3  # capital limit: 300 EUR / 90 EUR a share
    assert position_size(1000, 0.02, 50.0, 100.0, STOCK, 0.9) == 0  # below one share: no position, never rounded up

    limits = RiskLimits(risk_per_trade=0.02)
    risk = RiskEngine(lambda: limits)
    state = PortfolioState(ts=T0, equity=1000, day_start_equity=1000, peak_equity=1000)

    def intent(qty, **kw):
        return OrderIntent(Order(broker_id="b", instrument_id="STOCK:X", side=Side.BUY, qty=qty), STOCK, 20.0, 0.9, 2.0, **kw)

    assert risk.evaluate(intent(11), state).approved                      # 19.8 EUR at the stop when costs are ignored
    refused = risk.evaluate(intent(11, cost_per_unit=0.5), state)         # 24.75 EUR once costs are counted
    assert not refused.approved and "exceeds risk per trade 2.0000%" in refused.reasons[0]
    assert risk.evaluate(intent(8, cost_per_unit=0.5), state).approved
    stale = risk.evaluate(intent(8, data_age_seconds=61), state)
    assert not stale.approved and "price data is 61s old" in stale.reasons[0]
    assert risk.evaluate(intent(8, data_age_seconds=5, spread_bps=10), state).approved
    wide = risk.evaluate(intent(8, spread_bps=80), state)
    assert not wide.approved and "spread 80 bps exceeds limit 50 bps" in wide.reasons[0]
    closing = OrderIntent(Order(broker_id="b", instrument_id="STOCK:X", side=Side.SELL, qty=1, reduce_only=True), STOCK, 20.0, 0.9, None, data_age_seconds=999)
    assert risk.evaluate(closing, state).approved  # reducing risk is never blocked by stale data


def test_initial_profile_and_automatic_mode_guard():
    s = initial_settings()
    assert (s.initial_paper_capital, s.base_currency, s.trading_mode, s.risk.risk_per_trade) == (1000.0, "EUR", "semi_auto", 0.02)
    with pytest.raises(ValueError, match="safety limits"):
        UserSettings(trading_mode="auto")
    assert UserSettings(trading_mode="auto", safety_limits_confirmed=True).trading_mode == "auto"
    with pytest.raises(ValueError):
        RiskLimits(risk_per_trade=0.06)  # the platform never allows more than 5% per trade


# ---------------------------------------------------------------- semi-automatic proposals on a live feed
def make_rt(tmp_path, name="t"):
    db = Database(f"sqlite:///{tmp_path}/{name}.db")
    db.create_all()  # no settings saved: the installation starts from the initial profile
    now = [T0]
    rt = TradingRuntime(db, Settings(_env_file=None), clock=lambda: now[0])
    rt.start()
    rt.create_paper_account("paper-main", "Main", "admin")
    rt.add_fx_rate("USD", "EUR", 0.9, "manual", "admin", T0 - timedelta(hours=1))
    rt.add_instruments(["BTC/USD"], "", "crypto", "admin")
    feeder = Feeder(rt.live_hub)
    rt.live_source_factory = lambda _rt: [(feeder, lambda inst: inst.symbol if inst.asset_class in (AssetClass.CRYPTO, AssetClass.STOCK) else None)]
    rt.now, rt.feeder = now, feeder
    return rt


def tick(rt, symbol, price, minute, second=10):
    ts = T0 + timedelta(minutes=minute, seconds=second)
    rt.now[0] = ts + timedelta(milliseconds=200)
    rt.feeder.trade(symbol, price, ts, 1000.0)  # ample volume: paper fills take at most 10% of a bar


def proposal_on_live_feed(tmp_path, name="t", symbol="BTC/USD", iid="CRYPTO:BTC/USD", broker="paper-main", base=68000.0):
    """A falling then rising price makes the fast average cross above the slow one on one-minute bars."""
    rt = make_rt(tmp_path, name)
    dep = rt.add_deployment("ema_crossover", {"fast": 2, "slow": 5, "allow_short": False}, iid, "1m", broker, "admin")
    rt.update_deployment(dep, "admin", active=True)
    rt.live_subscribe([iid], "admin")
    minute = 0
    path = [base * (1 - 0.0005 * k) for k in range(60)] + [base * (0.97 + 0.002 * k) for k in range(1, 30)]
    for price in path:
        tick(rt, symbol, price, minute)
        minute += 1
        if rt.engine.approvals:
            break
    assert rt.engine.approvals, "no proposal was produced"
    return rt, minute, next(iter(rt.engine.approvals.values())).intent.price  # the proposal's own entry price


def test_semi_automatic_proposal_shows_everything_and_sends_nothing_until_approved(tmp_path):
    rt, minute, price = proposal_on_live_feed(tmp_path)
    assert rt.user_settings.trading_mode == "semi_auto" and not rt.portfolio.slices
    assert not [o for o in rt.engine.orders.values() if o.status is OrderStatus.SUBMITTED]  # nothing went to the broker
    [p] = rt.proposals()
    assert (p["symbol"], p["side"], p["strategy"], p["timeframe"], p["broker_id"], p["currency"]) == ("BTC/USD", "BUY", "ema_crossover", "1m", "paper-main", "USD")
    assert p["stop_price"] < p["entry_price"] < p["take_profit_price"] and p["reward_risk"] == pytest.approx(2.0)   # stop 2 ATR, target 4 ATR
    assert 0 < p["risk_base"] <= 20.0 and p["risk_fraction"] <= 0.02 and p["base_currency"] == "EUR" and p["fx_rate"] == 0.9   # 2% of 1,000 EUR
    stop_distance = p["entry_price"] - p["stop_price"]
    cost = rt.cost_per_unit(rt.registry.get("CRYPTO:BTC/USD"), p["entry_price"])
    by_risk = 20.0 / ((stop_distance + cost) * 0.9)          # Risk Amount / Loss per Unit, costs and FX included
    by_capital = 0.25 * 1000 / (p["entry_price"] * 0.9)      # at most 25% of equity in one instrument
    assert p["qty"] == pytest.approx(min(by_risk, by_capital), abs=2e-5) and by_capital < by_risk  # here the capital limit is the tighter one
    assert p["notional_base"] <= 250.0
    assert p["estimated_costs_base"] > 0 and p["notional_base"] == pytest.approx(p["qty"] * p["entry_price"] * 0.9)
    r = p["rationale"]
    assert r["strategy"] == "ema_crossover" and r["category"] == "trend" and r["params"]["fast"] == 2 and r["signal_price"] == p["entry_price"]
    assert p["live"]["fresh"] and p["live"]["status"] == "LIVE" and 0 < p["seconds_left"] <= 15 * 60

    # Approval on a fresh price: the risk engine judges again, then the order goes to the broker and fills on the next live minute.
    tick(rt, "BTC/USD", price * 1.0001, minute, 30)
    order = rt.resolve_approval(p["id"], True, "trader@example.com")
    assert order.status is OrderStatus.SUBMITTED and rt.proposals() == []
    with pytest.raises(RuntimeError_, match="No pending approval"):
        rt.resolve_approval(p["id"], True, "trader@example.com")  # one approval sends one order
    tick(rt, "BTC/USD", price * 1.0002, minute + 1)
    tick(rt, "BTC/USD", price * 1.0003, minute + 2)
    key = ("paper-main", "CRYPTO:BTC/USD", "ema_crossover")
    # The price was a hair higher at approval, so the quantity was trimmed to stay inside the 25% limit: never more than proposed.
    assert order.qty <= p["qty"] and rt.portfolio.qty(key) == pytest.approx(order.qty) and order.qty == pytest.approx(p["qty"], rel=0.01)
    stops = [o for o in rt.engine.orders.values() if o.is_open and o.type is OrderType.STOP]
    assert len(stops) == 1 and stops[0].reduce_only
    with rt.db.session() as s:
        assert "order.approved" in [a.action for a in s.query(AuditEntry)]


@pytest.mark.parametrize("scenario", ["rejected", "expired", "stale", "moved", "kill_switch", "expired_at_click"])
def test_a_proposal_is_never_sent_when_conditions_changed(tmp_path, scenario):
    rt, minute, price = proposal_on_live_feed(tmp_path, scenario)
    [p] = rt.proposals()
    sent = lambda: [o for o in rt.engine.orders.values() if o.status in (OrderStatus.SUBMITTED, OrderStatus.FILLED) and not o.reduce_only]  # noqa: E731
    if scenario == "rejected":
        assert rt.resolve_approval(p["id"], False, "trader@example.com").status is OrderStatus.CANCELLED
    elif scenario == "expired":
        rt.now[0] += timedelta(minutes=16)
        assert rt.proposals() == []  # lapsed on its own
        with rt.db.session() as s:
            assert any("Proposal expired" in n.title for n in s.query(Notification))
        with pytest.raises(RuntimeError_, match="No pending approval"):
            rt.resolve_approval(p["id"], True, "trader@example.com")
    elif scenario == "expired_at_click":
        rt.now[0] += timedelta(minutes=16)
        with pytest.raises(RuntimeError_, match="the proposal expired"):
            rt.resolve_approval(p["id"], True, "trader@example.com")
    elif scenario == "stale":
        rt.now[0] += timedelta(minutes=3)  # no tick for three minutes: the live price is no longer usable
        with pytest.raises(RuntimeError_, match="stale or missing"):
            rt.resolve_approval(p["id"], True, "trader@example.com")
    elif scenario == "moved":
        tick(rt, "BTC/USD", price * 1.02, minute, 40)  # the price ran away from the proposed entry
        with pytest.raises(RuntimeError_, match="the price moved"):
            rt.resolve_approval(p["id"], True, "trader@example.com")
    else:
        tick(rt, "BTC/USD", price * 1.0001, minute, 30)
        rt.kill_switch(True, "emergency stop", "admin")
        assert rt.resolve_approval(p["id"], True, "trader@example.com").status is OrderStatus.REJECTED
    assert sent() == [] and not rt.portfolio.slices and p["id"] not in rt.engine.approvals


# ---------------------------------------------------------------- Alpaca adapter against an emulated API
class FakeAlpaca:
    def __init__(self):
        self.equity, self.cash, self.buying_power = 100_000.0, 100_000.0, 200_000.0
        self.orders: dict[str, dict] = {}
        self.outside: list[dict] = []  # orders the user placed in Alpaca's own app (not through the platform)
        self.strict = True  # Alpaca's own rules on reserved shares, position flips and borrowable stocks
        self.oco = True     # Alpaca holds one-cancels-other exits (take profit + stop as one order)
        self.positions: list[dict] = []
        self.requests: list[tuple[str, str, dict | None]] = []
        self.fail: int | None = None
        self.assets = [{"symbol": "AAPL", "tradable": True, "shortable": True, "fractionable": True, "class": "us_equity"},
                       {"symbol": "SPY", "tradable": True, "shortable": False, "fractionable": True, "class": "us_equity"},
                       {"symbol": "BTC/USD", "tradable": True, "shortable": False, "fractionable": True, "class": "crypto"}]

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        import json

        path, body = request.url.path, json.loads(request.content) if request.content else None
        self.requests.append((request.method, str(request.url).split("?")[0], body))
        if request.headers.get("APCA-API-KEY-ID") != "PK-PAPER":
            return httpx.Response(401, json={"message": "unauthorized."})
        if self.fail:
            code, self.fail = self.fail, None
            return httpx.Response(code, json={"message": "insufficient buying power"}, headers={"Retry-After": "2"} if code == 429 else {})
        if path == "/v2/account":
            return httpx.Response(200, json={"equity": str(self.equity), "cash": str(self.cash), "buying_power": str(self.buying_power), "currency": "USD", "status": "ACTIVE"})
        if path == "/v2/assets":
            wanted = request.url.params["asset_class"]
            return httpx.Response(200, json=[a for a in self.assets if a["class"] == wanted])
        if path == "/v2/positions":
            return httpx.Response(200, json=self.positions)
        if path == "/v2/clock":
            return httpx.Response(200, json={"is_open": True, "next_close": "2026-11-13T21:00:00Z"})
        if path == "/v2/orders" and request.method == "POST":
            if any(o["client_order_id"] == body["client_order_id"] for o in self.orders.values()):
                return httpx.Response(422, json={"message": "client_order_id must be unique"})
            if self.strict:
                refusal = self._refusal(body)
                if refusal:
                    return httpx.Response(403, json={"message": refusal})
            oid = f"alp-{len(self.orders) + 1}"
            if body.get("order_class") == "oco":
                if not self.oco or body.get("type") != "limit" or "take_profit" not in body or "stop_loss" not in body:
                    return httpx.Response(422, json={"message": "invalid order class"})
                rest = {k: v for k, v in body.items() if k not in ("take_profit", "stop_loss")}
                self.orders[oid] = {"id": oid, "status": "new", "filled_qty": "0", "filled_avg_price": None, **rest,
                                    "limit_price": body["take_profit"]["limit_price"],
                                    "legs": [{"id": f"{oid}-sl", "symbol": body["symbol"], "side": body["side"], "type": "stop", "qty": body["qty"],
                                              "stop_price": body["stop_loss"]["stop_price"], "status": "held", "filled_qty": "0", "filled_avg_price": None}]}
                return httpx.Response(200, json=self.orders[oid])
            self.orders[oid] = {"id": oid, "status": "accepted", "filled_qty": "0", "filled_avg_price": None, **body}
            return httpx.Response(200, json=self.orders[oid])
        if path == "/v2/orders" and request.method == "GET":
            if request.url.params.get("status") == "all":
                return httpx.Response(200, json=list(reversed([*self.orders.values(), *self.outside])))
            if request.url.params.get("status") == "closed":
                done = [o for o in [*self.orders.values(), *self.outside] if o["status"] in ("filled", "canceled")]
                return httpx.Response(200, json=list(reversed(done)))
            return httpx.Response(200, json=[o for o in self.orders.values() if o["status"] in ("accepted", "new", "partially_filled")])
        if path == "/v2/orders:by_client_order_id":
            found = [o for o in self.orders.values() if o["client_order_id"] == request.url.params["client_order_id"]]
            return httpx.Response(200, json=found[0]) if found else httpx.Response(404, json={"message": "order not found"})
        if path.startswith("/v2/orders/"):
            order = self.orders.get(path.rsplit("/", 1)[1])
            if order is None:
                return httpx.Response(404, json={"message": "order not found"})
            if request.method == "DELETE":
                if order["status"] == "filled":
                    return httpx.Response(422, json={"message": "order is not cancelable"})
                order["status"] = "canceled"
                for leg in order.get("legs", []):
                    leg["status"] = "canceled"
                return httpx.Response(204)
            if request.method == "PATCH":
                order.update(body)
            return httpx.Response(200, json=order)
        return httpx.Response(404, json={"message": "not found"})

    def _refusal(self, body: dict) -> str | None:
        """What real Alpaca refuses: selling (or buying back) more than is free, because open orders on the same side
        reserve the shares; turning a position the other way in one order; shorting what is not easy to borrow."""
        sym, side, qty = body["symbol"], body["side"], float(body["qty"])
        rules = next((a for a in self.assets if a["symbol"] == sym), {})
        if rules.get("min_order_size") and qty < float(rules["min_order_size"]) - 1e-12:
            return f"qty must be >= {rules['min_order_size']}"
        held = sum(float(p["qty"]) * (-1 if p.get("side") == "short" and float(p["qty"]) > 0 else 1) for p in self.positions if p["symbol"] == sym)
        working = [o for o in self.orders.values() if o["symbol"] == sym and o["status"] in ("accepted", "new", "partially_filled", "pending_cancel")]
        reserved = sum(float(o["qty"]) - float(o.get("filled_qty") or 0) for o in working if o["side"] == side)
        if (side == "sell" and held > 0) or (side == "buy" and held < 0):
            available = abs(held) - reserved
            if qty > available + 1e-9:
                return f"insufficient qty available for order (requested: {qty:g}, available: {max(available, 0):g})"
            return None
        if side == "sell":   # opening (or adding to) a short
            asset = next((a for a in self.assets if a["symbol"] == sym), {})
            etb = asset["borrow_status"] == "easy_to_borrow" if asset.get("borrow_status") else asset.get("easy_to_borrow", True)
            if not (asset.get("shortable") and etb):
                return "asset is not shortable"
        return None

    def fill_stop_leg(self, oid: str, price: float):
        """The stop leg of a one-cancels-other exit executes; Alpaca cancels the take-profit limit."""
        o = self.orders[oid]
        leg = o["legs"][0]
        leg.update(status="filled", filled_qty=leg["qty"], filled_avg_price=str(price))
        o["status"] = "canceled"

    def fill(self, oid: str, price: float, qty: float | None = None):
        o = self.orders[oid]
        done = float(qty if qty is not None else o["qty"])
        o.update(status="filled" if done >= float(o["qty"]) else "partially_filled", filled_qty=str(done), filled_avg_price=str(price))


def adapter(fake, registry=None, **kw):
    registry = registry or InstrumentRegistry()
    if not registry.all():
        for inst in default_instruments():
            registry.register(inst)
    return AlpacaAdapter("alpaca-paper", registry, "PK-PAPER", "SECRET", client=fake.client(), **kw), registry


def test_alpaca_adapter_orders_account_and_errors():
    fake = FakeAlpaca()
    a, registry = adapter(fake, virtual_capital=1000.0, capital_fx=1.08)
    assert a.trading_url == PAPER_URL and a.environment == "paper" and not a.is_live
    a.connect()
    assert registry.is_mapped("alpaca-paper", "STOCK:AAPL") and registry.is_mapped("alpaca-paper", "ETF:SPY")
    assert not registry.is_mapped("alpaca-paper", "FOREX:EUR/USD") and not registry.is_mapped("alpaca-paper", "CRYPTO:BTC/USDT")  # not everything is tradable here

    # Virtual capital: 1,000 EUR converted once at 1.08, then moved only by the broker account's own profit and loss.
    bal = a.get_account_balance()
    assert (bal.currency, bal.equity, bal.cash) == ("USD", pytest.approx(1080.0), pytest.approx(1080.0))
    fake.equity += 12.5
    assert a.get_account_balance().equity == pytest.approx(1080.0)   # read at most once per interval
    a.invalidate()
    assert a.get_account_balance().equity == pytest.approx(1092.5)
    assert a.broker_account()["equity"] == 100_012.5 and a.broker_account()["buying_power"] == 200_000  # the broker's figures stay separate
    entry = a.adjust_virtual_capital(500, 1.10, "deposit")
    assert entry["amount_account"] == pytest.approx(550) and a.get_account_balance().equity == pytest.approx(1642.5)
    with pytest.raises(BrokerError, match="cannot exceed"):
        a.adjust_virtual_capital(-5000, 1.10, "withdrawal")
    assert [e["kind"] for e in a.to_state()["ledger"]] == ["initial_capital", "deposit"] and a.to_state()["capital_fx"] == 1.08

    buy = Order(id="o1", client_order_id="dep1|bar|open", broker_id="alpaca-paper", instrument_id="STOCK:AAPL", side=Side.BUY, qty=3, strategy="ema")
    assert a.unsupported_reasons(buy) == []
    sent = a.submit_order(buy)
    assert sent.status is OrderStatus.SUBMITTED and sent.broker_order_id == "alp-1" and sent.is_simulated is False
    assert fake.requests[-1] == ("POST", f"{PAPER_URL}/v2/orders", {"symbol": "AAPL", "qty": "3", "side": "buy", "type": "market",
                                                                    "client_order_id": "dep1|bar|open", "time_in_force": "day"})
    # A timeout after sending is resolved by asking the broker for the client order id, never by sending again.
    found = a.find_order("dep1|bar|open", "STOCK:AAPL")
    assert found.broker_order_id == "alp-1" and a.find_order("unknown", "STOCK:AAPL") is None
    fake.fill("alp-1", 201.5, qty=1)
    assert a.get_order_status(sent).status is OrderStatus.PARTIALLY_FILLED
    fake.fill("alp-1", 201.5)
    done = a.get_order_status(sent)
    assert (done.status, done.filled_qty, done.avg_fill_price) == (OrderStatus.FILLED, 3, 201.5)

    stop = a.submit_order(Order(id="o2", client_order_id="o2:stop", broker_id="alpaca-paper", instrument_id="STOCK:AAPL", side=Side.SELL, qty=3,
                                type=OrderType.STOP, stop_price=190.0, reduce_only=True))
    assert fake.orders["alp-2"]["type"] == "stop" and fake.orders["alp-2"]["stop_price"] == "190.0" and fake.orders["alp-2"]["time_in_force"] == "gtc"
    moved = a.replace_order(stop, stop_price=195.0)
    assert moved.stop_price == 195.0 and fake.orders["alp-2"]["stop_price"] == "195.0"
    assert [o.broker_order_id for o in a.get_open_orders()] == ["alp-2"]
    assert a.cancel_order(stop).status is OrderStatus.CANCELLED
    assert a.cancel_order(done).status is OrderStatus.FILLED  # cancelling a filled order reports the truth instead of failing

    fake.positions = [{"symbol": "AAPL", "qty": "3", "side": "long", "avg_entry_price": "201.5", "current_price": "203"},
                      {"symbol": "TSLA", "qty": "1", "side": "long", "avg_entry_price": "1", "current_price": "1"}]
    a.invalidate()
    [pos] = a.get_positions()
    assert (pos.instrument_id, pos.qty, pos.avg_price, pos.last_price) == ("STOCK:AAPL", 3, 201.5, 203)

    def order(iid, side=Side.BUY, qty=1.0, **kw):
        return Order(broker_id="alpaca-paper", instrument_id=iid, side=side, qty=qty, **kw)

    assert any("cannot be sold short" in r for r in a.unsupported_reasons(order("ETF:SPY", Side.SELL)))
    assert a.unsupported_reasons(order("ETF:SPY", Side.SELL, reduce_only=True)) == []
    assert any("no symbol mapping" in r for r in a.unsupported_reasons(order("FOREX:EUR/USD", qty=1000)))
    assert any("buying power" in r for r in a.unsupported_reasons(order("STOCK:AAPL", qty=5000, type=OrderType.LIMIT, limit_price=200.0)))
    fake.assets[0]["tradable"] = False
    a.connect()
    assert any("not tradable" in r for r in a.unsupported_reasons(order("STOCK:AAPL")))

    for code, error in ((429, RateLimited), (500, ConnectionLost), (422, OrderRejected), (403, OrderRejected)):
        fake.fail = code
        with pytest.raises(error):
            a.submit_order(order("ETF:SPY", client_order_id=f"x{code}"))
    fake.fail = 429
    try:
        a.broker_account()
    except RateLimited as exc:
        assert exc.retry_after == 2
    with pytest.raises(BrokerError, match="rejected the API key"):
        AlpacaAdapter("x", registry, "WRONG", "SECRET", client=fake.client()).connect()
    with pytest.raises(BrokerError, match="needs an API key"):
        AlpacaAdapter("x", registry, "", "", client=fake.client()).connect()


def test_alpaca_live_endpoint_is_reachable_only_through_the_live_gate():
    registry = InstrumentRegistry()
    assert AlpacaAdapter("x", registry, "k", "s").trading_url == PAPER_URL  # nothing but an authorization selects the live endpoint
    with pytest.raises(LiveTradingNotAuthorized):
        authorize_live_trading(Settings(_env_file=None))
    with pytest.raises(LiveTradingNotAuthorized):
        AlpacaAdapter("x", registry, "k", "s", authorization=object())  # a forged authorization is refused
    enabled = Settings(_env_file=None, live_trading_enabled=True, live_trading_confirmation="I UNDERSTAND THE RISKS OF LIVE TRADING",
                       jwt_secret="x" * 48, environment="production")
    if enabled.live_trading_authorized:
        assert AlpacaAdapter("x", registry, "k", "s", authorization=authorize_live_trading(enabled)).trading_url == LIVE_URL


def test_semi_automatic_flow_through_alpaca_paper_with_a_virtual_eur_ledger(tmp_path):
    from app.security.credentials import store_credentials
    from app.security.vault import CredentialVault

    fake = FakeAlpaca()
    key = CredentialVault.generate_key()
    db = Database(f"sqlite:///{tmp_path}/a.db")
    db.create_all()
    now = [T0]
    with db.session() as s:  # whole shares here, so that the protective stop can rest at the broker
        save_settings(s, initial_settings().model_copy(update={"fractional_shares": False}))
    rt = TradingRuntime(db, Settings(_env_file=None, credential_key=key), clock=lambda: now[0])
    rt.start()
    rt.now = now
    rt.add_fx_rate("EUR", "USD", 1.08, "manual", "admin", T0 - timedelta(hours=1))
    with db.session() as s:
        s.add(BrokerAccount(id="alpaca-paper", adapter="alpaca", label="Alpaca paper", is_live=False, currency="USD", config={}))
        s.flush()
        store_credentials(s, CredentialVault(key), "alpaca-paper", {"api_key": "PK-PAPER", "api_secret": "SECRET"}, ["trade"], "admin")
    out = rt.connect_broker("alpaca-paper", "admin", http_client=fake.client())
    assert out["connected"] and out["capabilities"]["trading_enabled"]
    status = next(b for b in rt.broker_status() if b["id"] == "alpaca-paper")
    assert status["environment"] == "paper" and status["broker_account"]["equity"] == 100_000 and status["virtual"]["virtual_capital_base"] == 1000
    assert rt.portfolio.equity(T0) == pytest.approx(1000.0)  # the platform trades 1,000 EUR, not the broker's 100,000 USD

    feeder = Feeder(rt.live_hub)
    rt.live_source_factory = lambda _rt: [(feeder, lambda inst: inst.symbol if inst.asset_class is AssetClass.STOCK else None)]
    rt.feeder = feeder
    dep = rt.add_deployment("ema_crossover", {"fast": 2, "slow": 5, "allow_short": False}, "STOCK:AAPL", "1m", "alpaca-paper", "admin")
    rt.update_deployment(dep, "admin", active=True)
    rt.live_subscribe(["STOCK:AAPL"], "admin")
    minute, price = 0, 200.0
    for price in [200 * (1 - 0.0005 * k) for k in range(60)] + [200 * (0.97 + 0.002 * k) for k in range(1, 30)]:
        tick(rt, "AAPL", price, minute)
        minute += 1
        if rt.engine.approvals:
            break
    [p] = rt.proposals()
    price = p["entry_price"]
    assert p["is_simulated"] is False and p["broker_id"] == "alpaca-paper" and p["qty"] == int(p["qty"]) >= 1 and p["risk_base"] <= 20.0
    assert not fake.orders  # semi-automatic: nothing reaches Alpaca before the click
    tick(rt, "AAPL", price * 1.0001, minute, 30)
    order = rt.resolve_approval(p["id"], True, "trader@example.com")
    assert order.status is OrderStatus.SUBMITTED and len(fake.orders) == 1
    sent = fake.orders["alp-1"]
    assert (sent["symbol"], sent["side"], sent["type"], float(sent["qty"])) == ("AAPL", "buy", "market", p["qty"])

    fake.fill("alp-1", price * 1.0002)
    fake.positions = [{"symbol": "AAPL", "qty": sent["qty"], "side": "long", "avg_entry_price": str(price * 1.0002), "current_price": str(price * 1.0002)}]
    tick(rt, "AAPL", price * 1.0003, minute + 1)   # the next live minute polls the broker: the fill is booked and the stop placed
    tick(rt, "AAPL", price * 1.0004, minute + 2)
    assert rt.portfolio.qty(("alpaca-paper", "STOCK:AAPL", "ema_crossover")) == p["qty"]
    exits = [o for o in fake.orders.values() if o.get("order_class") == "oco"]   # take profit and stop, held by Alpaca as one order
    assert len(exits) == 1 and exits[0]["side"] == "sell" and float(exits[0]["qty"]) == p["qty"]
    assert float(exits[0]["legs"][0]["stop_price"]) < price < float(exits[0]["limit_price"])
    assert rt.portfolio.reconcile() == []  # the platform's books agree with the broker's positions

    # Restart: the virtual ledger baseline is restored, not re-created from today's broker equity.
    fake.equity += 30
    again = TradingRuntime(db, Settings(_env_file=None, credential_key=key, live_feed_autostart=False), clock=lambda: now[0])
    again.start()
    again.connect_broker("alpaca-paper", "admin", http_client=fake.client())
    assert again.brokers.get("alpaca-paper").get_account_balance().equity == pytest.approx(1080 + 30)
    rt.live.stop()


def test_fractional_shares_make_expensive_stocks_tradable_and_are_handled_honestly_at_alpaca(tmp_path):
    # 1,000 EUR, 25% per instrument = 250 EUR: not enough for one whole share of a 400 USD stock.
    whole = Instrument(id="STOCK:X", asset_class=AssetClass.STOCK, symbol="X", quote_currency="USD", calendar="XNYS", lot_size=1, min_qty=1)
    fraction = whole.model_copy(update={"lot_size": 0.0001, "min_qty": 0.0001})
    assert position_size(1000, 0.02, 20.0, 400.0, whole, 0.9, max_notional=250) == 0
    assert position_size(1000, 0.02, 20.0, 400.0, fraction, 0.9, max_notional=250) == pytest.approx(0.6944, abs=1e-4)

    db = Database(f"sqlite:///{tmp_path}/f.db")
    db.create_all()
    rt = TradingRuntime(db, Settings(_env_file=None))
    rt.start()  # initial profile: fractional shares on
    assert rt.user_settings.fractional_shares and rt.registry.get("STOCK:AAPL").lot_size == 0.0001 and rt.registry.get("ETF:SPY").min_qty == 0.0001
    assert rt.registry.get("FUTURE:ES").lot_size == 1 and rt.registry.get("CRYPTO:BTC/USDT").lot_size == 0.00001  # only US stocks and ETFs change
    rt.add_instruments(["NEWCO"], "US", "stock", "admin")
    assert rt.registry.get("STOCK:NEWCO").lot_size == 0.0001
    with db.session() as s:
        save_settings(s, rt.user_settings.model_copy(update={"fractional_shares": False}))
        rt.reload_settings(s)
    assert rt.registry.get("STOCK:AAPL").lot_size == 1 and rt.registry.get("STOCK:NEWCO").min_qty == 1

    fake = FakeAlpaca()
    a, registry = adapter(fake)
    registry.register(registry.get("STOCK:AAPL").model_copy(update={"lot_size": 0.0001, "min_qty": 0.0001}))
    a.connect()

    def order(**kw):
        return Order(broker_id="alpaca-paper", instrument_id="STOCK:AAPL", side=Side.BUY, qty=0.6944, **kw)

    assert a.unsupported_reasons(order()) == []                                   # a fractional market order is accepted
    sent = a.submit_order(order(client_order_id="frac-1"))
    assert fake.orders[sent.broker_order_id]["qty"] == "0.6944" and fake.orders[sent.broker_order_id]["time_in_force"] == "day"
    stop = Order(broker_id="alpaca-paper", instrument_id="STOCK:AAPL", side=Side.SELL, qty=0.6944, type=OrderType.STOP, stop_price=190.0, reduce_only=True)
    assert any("fractional share quantities" in r for r in a.unsupported_reasons(stop))  # no resting stop: the platform watches it itself
    tiny = Order(broker_id="alpaca-paper", instrument_id="STOCK:AAPL", side=Side.BUY, qty=0.0001, type=OrderType.LIMIT, limit_price=200.0)
    assert any("less than 1 USD" in r for r in a.unsupported_reasons(tiny))
    fake.assets[0]["fractionable"] = False
    a.connect()
    assert any("fractional share quantities" in r for r in a.unsupported_reasons(order()))


def alpaca_runtime(tmp_path, fake, fractional=True):
    from app.security.credentials import store_credentials
    from app.security.vault import CredentialVault

    key = CredentialVault.generate_key()
    db = Database(f"sqlite:///{tmp_path}/x.db")
    db.create_all()
    with db.session() as s:
        save_settings(s, initial_settings().model_copy(update={"fractional_shares": fractional}))
    now = [T0]
    rt = TradingRuntime(db, Settings(_env_file=None, credential_key=key), clock=lambda: now[0])
    rt.start()
    rt.now = now
    rt.add_fx_rate("EUR", "USD", 1.08, "manual", "admin", T0 - timedelta(hours=1))
    with db.session() as s:
        s.add(BrokerAccount(id="alpaca-paper", adapter="alpaca", label="Alpaca paper", is_live=False, currency="USD", config={}))
        s.flush()
        store_credentials(s, CredentialVault(key), "alpaca-paper", {"api_key": "PK-PAPER", "api_secret": "SECRET"}, ["trade"], "admin")
    rt.connect_broker("alpaca-paper", "admin", http_client=fake.client())
    feeder = Feeder(rt.live_hub)
    rt.live_source_factory = lambda _rt: [(feeder, lambda inst: inst.symbol if inst.asset_class is AssetClass.STOCK else None)]
    rt.feeder = feeder
    return rt


def open_position_at_alpaca(rt, fake):
    """Proposal from the live feed, approved, filled at Alpaca. Returns (proposal, entry price, next minute)."""
    dep = rt.add_deployment("ema_crossover", {"fast": 2, "slow": 5, "allow_short": False}, "STOCK:AAPL", "1m", "alpaca-paper", "admin")
    rt.update_deployment(dep, "admin", active=True)
    rt.live_subscribe(["STOCK:AAPL"], "admin")
    minute = 0
    for price in [200 * (1 - 0.0005 * k) for k in range(60)] + [200 * (0.97 + 0.002 * k) for k in range(1, 30)]:
        tick(rt, "AAPL", price, minute)
        minute += 1
        if rt.engine.approvals:
            break
    [p] = rt.proposals()
    tick(rt, "AAPL", p["entry_price"] * 1.0001, minute, 30)
    rt.resolve_approval(p["id"], True, "trader@example.com")
    entry_id = next(i for i, o in fake.orders.items() if o["side"] == "buy")
    fill = p["entry_price"] * 1.0002
    fake.fill(entry_id, fill)
    fake.positions = [{"symbol": "AAPL", "qty": fake.orders[entry_id]["qty"], "side": "long", "avg_entry_price": str(fill), "current_price": str(fill)}]
    tick(rt, "AAPL", fill, minute + 1)
    tick(rt, "AAPL", fill, minute + 2)
    return p, fill, minute + 3


def test_fractional_position_at_alpaca_is_protected_by_the_platform_on_live_prices(tmp_path):
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    held = rt.portfolio.qty(key)
    assert p["qty"] != int(p["qty"]) and 0 < held <= p["qty"] and held == pytest.approx(p["qty"], rel=0.01)   # a fraction of a share
    p = {**p, "qty": held}
    # Nothing can rest at Alpaca for a fractional quantity: no stop and no target were sent, and the platform knows it is watching.
    assert [o["type"] for o in fake.orders.values()] == ["market"] and rt.engine.unwatched_positions() == [key]
    prot = rt.engine.protections[key]
    assert prot.soft_stop and prot.stop_order is None and prot.target_order is None and prot.stop_price < fill

    tick(rt, "AAPL", prot.stop_price * 1.001, minute)        # above the stop: nothing happens
    tick(rt, "AAPL", prot.stop_price * 1.001, minute + 1)
    assert len(fake.orders) == 1
    tick(rt, "AAPL", prot.stop_price * 0.995, minute + 2)    # through the stop within the minute
    tick(rt, "AAPL", prot.stop_price * 0.995, minute + 3)    # that minute completes: the platform closes at market
    sells = [o for o in fake.orders.values() if o["side"] == "sell"]
    assert len(sells) == 1 and sells[0]["type"] == "market" and float(sells[0]["qty"]) == pytest.approx(p["qty"])
    # The sale has not filled yet (think: after hours). More bad prices must not send it a second time.
    tick(rt, "AAPL", prot.stop_price * 0.99, minute + 4)
    tick(rt, "AAPL", prot.stop_price * 0.99, minute + 5)
    assert len([o for o in fake.orders.values() if o["side"] == "sell"]) == 1
    fake.fill(sells[0]["id"], prot.stop_price * 0.995)
    fake.positions = []
    tick(rt, "AAPL", prot.stop_price * 0.99, minute + 6)
    assert rt.portfolio.qty(key) == 0 and rt.portfolio.trades[-1].exit_reason == "stop_loss" and rt.portfolio.trades[-1].pnl < 0
    assert rt.engine.unwatched_positions() == [] and rt.portfolio.reconcile() == []
    rt.live.stop()


def test_take_profit_at_alpaca_is_watched_by_the_platform_when_alpaca_refuses_a_one_cancels_other_exit(tmp_path):
    fake = FakeAlpaca()
    fake.oco = False   # an account or symbol where Alpaca refuses the combined exit: the stop alone rests there
    rt = alpaca_runtime(tmp_path, fake, fractional=False)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    prot = rt.engine.protections[key]
    # Whole shares: the stop rests at Alpaca. The target cannot rest next to it (Alpaca reserves the shares), so it is watched.
    assert [o["type"] for o in fake.orders.values()] == ["market", "stop"] and not prot.soft_stop and prot.target_order is None
    assert rt.engine.unwatched_positions() == [key]
    target = fill + prot.take_profit_distance
    tick(rt, "AAPL", target * 1.001, minute)
    tick(rt, "AAPL", target * 1.001, minute + 1)
    sells = [o for o in fake.orders.values() if o["side"] == "sell" and o["type"] == "market"]
    assert len(sells) == 1
    fake.fill(sells[0]["id"], target * 1.001)
    fake.positions = []
    tick(rt, "AAPL", target, minute + 2)
    assert rt.portfolio.qty(key) == 0 and rt.portfolio.trades[-1].exit_reason == "take_profit" and rt.portfolio.trades[-1].pnl > 0
    assert next(o for o in fake.orders.values() if o["type"] == "stop")["status"] == "canceled"   # the resting stop is withdrawn with the position
    rt.live.stop()


@pytest.mark.parametrize("leg", ["take_profit", "stop_loss"])
def test_whole_shares_at_alpaca_rest_take_profit_and_stop_as_one_order_and_either_closes_the_position(tmp_path, leg):
    """The take profit is a real order at Alpaca (visible there, executed even with the platform off), held together with
    the stop as one-cancels-other: it reserves the shares once, and Alpaca cancels the other leg when one executes."""
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake, fractional=False)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    prot = rt.engine.protections[key]
    [oco] = [o for o in fake.orders.values() if o.get("order_class") == "oco"]
    assert prot.stop_order is prot.target_order and prot.stop_order.oco and not prot.soft_stop
    assert rt.engine.unwatched_positions() == []                  # nothing depends on the platform watching prices
    assert float(oco["limit_price"]) == pytest.approx(fill + prot.take_profit_distance, rel=1e-3)
    assert float(oco["legs"][0]["stop_price"]) == pytest.approx(prot.stop_price, rel=1e-3)
    if leg == "take_profit":
        fake.fill(oco["id"], float(oco["limit_price"]))
    else:
        fake.fill_stop_leg(oco["id"], float(oco["legs"][0]["stop_price"]))
    fake.positions = []
    tick(rt, "AAPL", fill, minute)
    t = rt.portfolio.trades[-1]
    assert rt.portfolio.qty(key) == 0 and t.exit_reason == leg and (t.pnl > 0) == (leg == "take_profit")
    assert [o for o in fake.orders.values() if o["side"] == "sell" and o["type"] == "market"] == []   # Alpaca closed it, not the platform
    rt.live.stop()


def test_a_position_without_live_prices_and_without_a_resting_stop_raises_a_critical_alert(tmp_path):
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    open_position_at_alpaca(rt, fake)
    rt.live_unsubscribe(["STOCK:AAPL"], "admin")
    rt.autopilot.tick()   # the live source still exists: the feed is requested again by itself
    assert "STOCK:AAPL" in rt.live.subscribed
    rt.live_unsubscribe(["STOCK:AAPL"], "admin")
    rt.live_source_factory = lambda _rt: []   # now nothing can supply live prices for it
    rt.configure_live()
    rt.autopilot.tick()
    rt.autopilot.tick()
    with rt.db.session() as s:
        alerts = [n for n in s.query(Notification) if n.severity == "critical" and "No working stop on STOCK:AAPL" in n.title]
    assert len(alerts) == 1   # said once, loudly, not every minute
    rt.live.stop()


def test_automatic_exits_apply_to_paper_accounts_only_and_only_when_switched_on(tmp_path):
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    rt.create_paper_account("paper-main", "Main", "admin")
    sell = lambda broker: Order(broker_id=broker, instrument_id="STOCK:AAPL", side=Side.SELL, qty=1, reduce_only=True, reason="signal")  # noqa: E731
    assert not rt._auto_exit(sell("paper-main")) and not rt._auto_exit(sell("alpaca-paper"))   # off by default
    with rt.db.session() as s:
        save_settings(s, rt.user_settings.model_copy(update={"auto_close_on_exit_signal": True}))
        rt.reload_settings(s)
    assert rt._auto_exit(sell("paper-main")) and rt._auto_exit(sell("alpaca-paper"))           # internal paper and Alpaca paper
    rt.brokers.get("alpaca-paper")._authorization = object()                                    # what a live connection looks like
    assert not rt._auto_exit(sell("alpaca-paper"))                                              # never on a real-money account
    rt.live.stop()


def test_orders_at_a_broker_are_followed_up_once_per_round_of_live_minutes_not_once_per_instrument(tmp_path):
    """Every followed instrument closes its minute at the same moment. Asking the broker about working orders once per
    instrument kept the engine locked (and every page waiting) for seconds each minute."""
    from app.domain.models import Order, OrderStatus, Side

    rt = make_rt(tmp_path)
    working = Order(broker_id="alpaca-paper", instrument_id="CRYPTO:BTC/USD", side=Side.BUY, qty=1, status=OrderStatus.SUBMITTED, is_simulated=False)
    rt.engine._record(working)
    calls = []
    rt.engine.poll_orders = lambda ts: calls.append(ts)
    rt.persist = lambda: None
    for k in range(30):
        rt._live_minute_checks(f"STOCK:S{k}", 10.0)
    assert len(calls) == 1
    rt.now[0] += timedelta(minutes=1)
    for k in range(30):
        rt._live_minute_checks(f"STOCK:S{k}", 10.0)
    assert len(calls) == 2


def test_the_agreed_starting_configuration_is_unchanged():
    """1,000 EUR virtual capital, semi-automatic, 2% risk per trade (20 EUR), live trading off, real-money orders approved
    one by one, exploration off, automatic exits off."""
    from app.core.config import Settings

    s = initial_settings()
    assert s.initial_paper_capital * s.risk.risk_per_trade == pytest.approx(20.0)
    assert s.live_orders_require_approval is True and s.safety_limits_confirmed is False
    assert s.autopilot.exploration is False and s.autopilot.enabled is False and s.auto_close_on_exit_signal is False
    assert Settings(_env_file=None).live_trading_authorized is False


def test_instruments_added_after_alpaca_was_connected_are_tradable_there_at_once(tmp_path):
    """The Autopilot adds stocks, ETFs and crypto pairs over time. Alpaca linked its symbols only when the account was
    connected, so every later instrument was 'not tradable at alpaca-paper' until a restart: candidates on them never traded."""
    fake = FakeAlpaca()
    fake.assets += [{"symbol": "MSFT", "tradable": True, "shortable": True, "fractionable": True, "class": "us_equity"},
                    {"symbol": "ETH/USD", "tradable": True, "shortable": False, "fractionable": True, "class": "crypto"}]
    rt = alpaca_runtime(tmp_path, fake)
    assert not any(i.symbol in ("MSFT", "ETH/USD") for i in rt.registry.all())
    rt.add_instruments(["MSFT"], "US", "stock", "admin")
    rt.add_instruments(["ETH/USD"], "", "crypto", "admin")
    rt.add_instruments(["NOTLISTED"], "US", "stock", "admin")
    assert rt.registry.is_mapped("alpaca-paper", "STOCK:MSFT") and rt.registry.is_mapped("alpaca-paper", "CRYPTO:ETH/USD")
    assert not rt.registry.is_mapped("alpaca-paper", "STOCK:NOTLISTED")   # only what Alpaca lists
    rt.live.stop()


def close_in_alpacas_app(fake, symbol, qty, price):
    """What the user does on Alpaca's website: sell the shares; the position is gone."""
    fake.outside.append({"id": f"app-{len(fake.outside) + 1}", "client_order_id": f"web-{len(fake.outside) + 1}", "symbol": symbol, "side": "sell",
                         "qty": str(qty), "status": "filled", "filled_qty": str(qty), "filled_avg_price": str(price),
                         "filled_at": datetime.now(timezone.utc).isoformat()})
    fake.positions = [p for p in fake.positions if p["symbol"] != symbol]


def test_a_position_closed_in_alpacas_own_app_is_booked_at_its_price_and_never_sold_again(tmp_path):
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    held = rt.portfolio.qty(key)
    assert held > 0 and rt.engine.protections[key].soft_stop
    close_in_alpacas_app(fake, "AAPL", held, fill * 1.01)
    stop = rt.engine.protections[key].stop_price
    # The price falls through the platform's own stop before it has noticed: it must NOT sell shares that are gone.
    tick(rt, "AAPL", stop * 0.99, minute)
    tick(rt, "AAPL", stop * 0.99, minute + 1)
    sells = [o for o in fake.orders.values() if o["side"] == "sell"]
    assert sells == [], "the platform sold shares the user had already sold: a short sale"
    # Seen twice, 20 seconds or more apart: booked as an exit at Alpaca's own fill price.
    tick(rt, "AAPL", stop * 0.99, minute + 2)
    assert rt.portfolio.qty(key) == 0 and key not in rt.engine.protections
    t = rt.portfolio.trades[-1]
    assert t.exit_reason == "closed_at_broker" and t.exit_price == pytest.approx(fill * 1.01) and t.qty == pytest.approx(held)
    assert rt.portfolio.reconcile() == [] and not rt.risk.breakers.get("reconciliation")
    assert [o for o in fake.orders.values() if o["side"] == "sell"] == []
    rt.live.stop()


def test_a_partial_close_in_alpacas_app_keeps_the_rest_protected_and_an_own_position_is_adopted(tmp_path):
    fake = FakeAlpaca()
    fake.assets.append({"symbol": "MSFT", "tradable": True, "shortable": True, "fractionable": True, "class": "us_equity"})
    rt = alpaca_runtime(tmp_path, fake)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    held = rt.portfolio.qty(key)
    fake.outside.append({"id": "app-1", "client_order_id": "web-1", "symbol": "AAPL", "side": "sell", "qty": str(held / 2), "status": "filled",
                         "filled_qty": str(held / 2), "filled_avg_price": str(fill)})
    fake.positions = [{**fake.positions[0], "qty": str(held / 2)}]
    rt.add_instruments(["MSFT"], "US", "stock", "admin")
    fake.positions.append({"symbol": "MSFT", "qty": "3", "side": "long", "avg_entry_price": "400", "current_price": "401"})
    for k in range(3):
        tick(rt, "AAPL", fill, minute + k)
    assert rt.portfolio.qty(key) == pytest.approx(held / 2) and key in rt.engine.protections
    assert rt.portfolio.qty(("alpaca-paper", "STOCK:MSFT", "manual:broker")) == 3
    assert rt.portfolio.reconcile() == []
    rt.live.stop()


def test_resetting_the_reconciliation_breaker_takes_in_what_was_done_at_the_broker(tmp_path):
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    close_in_alpacas_app(fake, "AAPL", rt.portfolio.qty(key), fill)
    rt.brokers.get("alpaca-paper").invalidate()
    rt.portfolio.reconcile()   # e.g. tripped before this version, or by a difference that was never confirmed
    rt.risk.monitor(rt.portfolio.state(rt.clock()))
    assert "reconciliation" in rt.risk.breakers
    rt.reset_breaker("reconciliation", "admin")
    assert "reconciliation" not in rt.risk.breakers and rt.portfolio.qty(key) == 0
    rt.live.stop()


def test_short_sales_at_alpaca_are_whole_shares_because_alpaca_does_not_short_fractions(tmp_path):
    from app.domain.models import Order, OrderType, Side

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    inst = rt.registry.get("STOCK:AAPL")
    assert rt.engine.whole_if_short("alpaca-paper", inst, -1, 3.7) == 3.0
    assert rt.engine.whole_if_short("alpaca-paper", inst, -1, 0.6) == 0.0      # under one share: no short at all
    assert rt.engine.whole_if_short("alpaca-paper", inst, 1, 3.7) == 3.7       # buying fractions is fine
    rt.add_instruments(["BTC/USD"], "", "crypto", "admin")
    assert rt.engine.whole_if_short("alpaca-paper", rt.registry.get("CRYPTO:BTC/USD"), -1, 0.37) == 0.37
    adapter = rt.brokers.get("alpaca-paper")
    short = Order(broker_id="alpaca-paper", instrument_id="STOCK:AAPL", side=Side.SELL, qty=2.5, type=OrderType.MARKET)
    assert any("fractions of a share short" in r for r in adapter.instrument_reasons(short))
    assert not any("short" in r for r in adapter.instrument_reasons(short.model_copy(update={"qty": 2.0})))
    closing = short.model_copy(update={"reduce_only": True})     # selling fractions you own is not a short sale
    assert not any("fractions of a share short" in r for r in adapter.instrument_reasons(closing))
    rt.live.stop()


def test_the_positions_table_shows_each_exit_and_who_holds_it(tmp_path):
    from app.api.routes_quant import _position_row

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    row = _position_row(rt, *key, rt.portfolio.slices[key])
    prot = rt.engine.protections[key]
    assert row["stop_price"] == prot.stop_price and row["stop_held_by"] == "platform"           # fractional shares: nothing rests at Alpaca
    assert row["take_profit_price"] == pytest.approx(rt.portfolio.slices[key].avg_price + prot.take_profit_distance)
    assert row["take_profit_held_by"] == "platform" and row["exit_rule"] == "stop and take profit"
    prot.take_profit_distance = None
    assert _position_row(rt, *key, rt.portfolio.slices[key])["take_profit_price"] is None
    assert "no take profit was chosen" in _position_row(rt, *key, rt.portfolio.slices[key])["exit_rule"]
    rt.live.stop()


def test_the_close_button_frees_the_shares_the_stop_reserves_and_alpaca_accepts_the_sale(tmp_path):
    """At Alpaca a resting stop reserves its shares: any other sale of them is refused ("insufficient qty available").
    This is why a close, the platform's or one made in Alpaca's app, did not go through."""
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake, fractional=False)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    held = rt.portfolio.qty(key)
    stop = next(o for o in fake.orders.values() if o.get("order_class") == "oco")   # take profit + stop, reserving the shares
    assert fake._refusal({"symbol": "AAPL", "side": "sell", "qty": str(held)}).startswith("insufficient qty available")  # Alpaca's rule
    [close] = rt.close_position("alpaca-paper", "STOCK:AAPL", None, "trader@example.com")
    assert close.status.value == "submitted" and close.reason == "closed_by_user"
    assert stop["status"] == "canceled"                       # freed first, then sold
    sells = [o for o in fake.orders.values() if o["side"] == "sell" and o["type"] == "market"]
    assert len(sells) == 1 and float(sells[0]["qty"]) == held
    assert rt.engine.protections[key].soft_stop                # watched by the platform until the sale fills
    fake.fill(sells[0]["id"], fill)
    fake.positions = []
    tick(rt, "AAPL", fill, minute)
    assert rt.portfolio.qty(key) == 0 and rt.portfolio.trades[-1].exit_reason == "closed_by_user"
    with pytest.raises(Exception, match="No open position"):
        rt.close_position("alpaca-paper", "STOCK:AAPL", None, "trader@example.com")
    rt.live.stop()


def test_a_reversal_at_alpaca_closes_first_and_opens_the_short_once_the_long_is_gone(tmp_path):
    from app.database.settings_store import save_settings
    from app.domain.models import Signal, SignalAction, TradingMode

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake, fractional=False)
    with rt.db.session() as s:
        save_settings(s, rt.user_settings.model_copy(update={"autopilot": rt.user_settings.autopilot.model_copy(update={"allow_short": True})}))
        rt.reload_settings(s)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    held = rt.portfolio.qty(key)
    dep = next(d for d in rt.deployments.values() if d.instrument_id == "STOCK:AAPL")
    sig = Signal(ts=rt.clock(), instrument_id="STOCK:AAPL", timeframe="1m", strategy=dep.strategy.name, strategy_version="1.0.0",
                 action=SignalAction.SELL, target=-1, price=fill, stop_distance=fill * 0.02, meta={"bar_open": "reverse-1"})
    with rt.lock:
        orders = rt.engine.on_signal(sig, dep, mode_override=TradingMode.AUTO)
    assert [(o.side.value, o.reduce_only, o.status.value) for o in orders] == [("sell", True, "submitted")]   # the close only, for now
    sells = [o for o in fake.orders.values() if o["side"] == "sell" and o["type"] == "market"]
    assert len(sells) == 1 and float(sells[0]["qty"]) == held          # accepted: its stop was freed first
    fake.fill(sells[0]["id"], fill)
    fake.positions = []
    tick(rt, "AAPL", fill, minute)
    shorts = [o for o in fake.orders.values() if o["side"] == "sell" and o["type"] == "market" and o["id"] != sells[0]["id"]]
    assert len(shorts) == 1 and float(shorts[0]["qty"]) == int(float(shorts[0]["qty"])) > 0, "the short was not sent once the long was gone"
    rt.live.stop()


def test_alpaca_opens_short_sales_only_in_easy_to_borrow_stocks(tmp_path):
    from app.domain.models import Order, Side

    fake = FakeAlpaca()
    fake.assets[0]["easy_to_borrow"] = False
    rt = alpaca_runtime(tmp_path, fake)
    short = Order(broker_id="alpaca-paper", instrument_id="STOCK:AAPL", side=Side.SELL, qty=2)
    assert any("easy to borrow" in r for r in rt.brokers.get("alpaca-paper").instrument_reasons(short))
    rt.live.stop()


def test_a_manual_close_at_alpaca_is_measured_in_r_and_followed_to_the_exit_the_system_would_have_made(tmp_path):
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    held, prot = rt.portfolio.qty(key), rt.engine.protections[key]
    stop, target = prot.stop_price, rt.portfolio.slices[key].avg_price + prot.take_profit_distance
    close_in_alpacas_app(fake, "AAPL", held, fill * 1.002)   # a small winner, taken by hand
    for k in range(3):
        tick(rt, "AAPL", fill * 1.002, minute + k)
    t = rt.portfolio.trades[-1]
    assert t.exit_reason == "closed_at_broker" and t.initial_risk_quote and t.r_multiple is not None
    assert t.fx_source and t.pnl_base == pytest.approx(t.pnl) and t.asset_class == "stock" and t.timeframe == "1m"
    assert t.shadow["status"] == "pending" and t.shadow["stop"] == pytest.approx(stop) and t.shadow["target"] == pytest.approx(target)
    # The market then falls through the stop the system had: the shadow exit is a stop-loss, at the stop.
    for k in range(3, 6):
        tick(rt, "AAPL", stop * 0.99, minute + k)
    rt.analytics.update_shadows()
    assert t.shadow["status"] == "done" and t.shadow["exit_reason"] in ("stop_loss", "signal") and t.shadow["pnl_r"] < t.r_multiple
    report = rt.analytics.report()
    assert report["shadow"]["manual_trades"] == 1 and report["shadow"]["compared"] == 1 and report["total"]["insufficient_sample"]
    rt.live.stop()


def test_older_trades_get_their_base_pnl_risk_and_shadow_backfilled_where_the_data_allow(tmp_path):
    from app.portfolio.engine import ClosedTrade

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake, fractional=False)
    p, fill, minute = open_position_at_alpaca(rt, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    stop = rt.engine.protections[key].stop_price
    old = ClosedTrade("alpaca-paper", "STOCK:AAPL", "ema_crossover", 1, rt.portfolio.qty(key), rt.portfolio.slices[key].entry_ts,
                      rt.clock(), rt.portfolio.slices[key].avg_price, fill * 1.01, 0.0, 1.0, 0.9, "closed_at_broker")
    lost = ClosedTrade("alpaca-paper", "STOCK:ZZZ", "nothing", 1, 1.0, rt.clock(), rt.clock(), 10.0, 11.0, 0.0, 1.0, 0.9, "closed_at_broker")
    rt.portfolio.trades += [old, lost]
    out = rt.analytics.backfill()
    assert old.pnl_base == pytest.approx(0.9) and "rate not stored" in old.fx_source
    assert old.initial_stop_distance == pytest.approx(abs(old.entry_price - stop), abs=0.01)   # the order's stop, rounded to the tick
    assert old.risk_source == "recorded orders" and old.r_multiple is not None
    assert old.shadow["status"] == "pending" and lost.shadow["status"] == "not_reconstructible"
    assert out["shadow_seeded"] >= 1 and out["not_reconstructible"] >= 1
    rt.live.stop()


def crypto_at_alpaca(tmp_path, books_qty, broker_qty, price=68_000.0, fake=None):
    """A bitcoin position at Alpaca whose quantity is not a multiple of the lot: Alpaca took its fee in coins."""
    from app.portfolio.engine import Slice

    fake = fake or FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    iid = "CRYPTO:BTC/USD"
    rt.registry.register(Instrument(id=iid, asset_class=AssetClass.CRYPTO, symbol="BTC/USD", base_currency="BTC", quote_currency="USD",
                                    calendar="24x7", lot_size=0.00001, min_qty=0.00001))
    rt.brokers.get("alpaca-paper").map_instruments()
    assert rt.registry.is_mapped("alpaca-paper", iid)
    key = ("alpaca-paper", iid, "ema_crossover")
    rt.portfolio.slices[key] = Slice(books_qty, price, T0, 0.0)
    rt.portfolio.mark(iid, price, rt.clock())
    fake.positions = [{"symbol": "BTC/USD", "qty": str(broker_qty), "side": "long", "avg_entry_price": str(price), "current_price": str(price)}] if broker_qty else []
    return fake, rt, iid, key


def test_a_crypto_close_at_alpaca_is_sent_in_whole_lots_and_the_remainder_closes_with_it(tmp_path):
    """Alpaca takes its crypto fee out of the coins bought, so the holding is not a multiple of the lot (0.00001 BTC).
    The close was sent for the exact holding and refused every minute ("not a multiple of lot size"): the position could
    never be closed. It is sent for the whole lots; what is left below one lot closes in the books with it."""
    held = 0.0099751234
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, held, held)
    [close] = rt.close_position("alpaca-paper", iid, None, "trader@example.com")
    assert close.status.value == "submitted", close.reason
    [sell] = [o for o in fake.orders.values() if o["side"] == "sell"]
    assert float(sell["qty"]) == pytest.approx(0.00997)
    fake.fill(sell["id"], 69_000.0)
    fake.positions = [{"symbol": "BTC/USD", "qty": str(held - 0.00997), "side": "long", "avg_entry_price": "68000", "current_price": "69000"}]
    rt.engine.poll_orders(rt.clock())
    assert rt.portfolio.qty(key) == 0 and key not in rt.engine.protections
    t = rt.portfolio.trades[-1]
    assert t.qty == pytest.approx(held) and t.exit_reason == "closed_by_user"
    assert rt.portfolio.reconcile() == [], "the coins below one lot left at Alpaca are not a discrepancy"
    assert rt.engine.sync_with_broker(rt.clock(), confirmed=True) == [], "nor a position opened outside the platform"
    rt.live.stop()


def test_a_position_smaller_than_one_lot_is_written_off_without_sending_an_order(tmp_path):
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, 0.000004, 0.000004)
    assert rt.close_position("alpaca-paper", iid, None, "trader@example.com") in ([], [None])
    assert [o for o in fake.orders.values() if o["side"] == "sell"] == []
    assert rt.portfolio.qty(key) == 0 and rt.portfolio.trades[-1].exit_reason == "dust"
    assert rt.portfolio.reconcile() == []
    rt.live.stop()


@pytest.mark.parametrize("reason", ["signal", "manual", "rebalance"])
def test_every_close_goes_out_in_whole_lots_whatever_produced_it(tmp_path, reason):
    """The lot rounding of closes sat in one exit path only (stops, targets, the Close button); a strategy's own exit,
    the chart's close and a rebalance sale built their order from the unrounded holding. It is now enforced where every
    order leaves the engine, at any venue."""
    from app.domain.models import Order

    held = 0.0099751234
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, held, held)
    order = Order(id=rt.engine._new_id(), client_order_id=f"t:{reason}", broker_id="alpaca-paper", instrument_id=iid, side=Side.SELL,
                  qty=held, reduce_only=True, strategy=key[2], reason=reason, created_at=rt.clock(), updated_at=rt.clock())
    sent = rt.engine._submit(order, rt.clock())
    assert sent.status.value == "submitted", sent.reason
    assert float(next(o for o in fake.orders.values() if o["side"] == "sell")["qty"]) == pytest.approx(0.00997)
    dust = order.model_copy(update={"id": rt.engine._new_id(), "client_order_id": f"t:{reason}:dust", "qty": 0.000004})
    refused = rt.engine._submit(dust, rt.clock())
    assert refused.status.value == "rejected" and "less than the smallest order" in refused.reason
    assert len([o for o in fake.orders.values() if o["side"] == "sell"]) == 1
    rt.live.stop()


def test_the_fill_journal_keeps_what_the_broker_executed_while_the_books_close_the_remainder(tmp_path):
    held = 0.0099751234
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, held, held)
    rt.close_position("alpaca-paper", iid, None, "trader@example.com")
    [sell] = [o for o in fake.orders.values() if o["side"] == "sell"]
    fake.fill(sell["id"], 69_000.0)
    rt.engine.poll_orders(rt.clock())
    assert rt.portfolio.qty(key) == 0 and rt.portfolio.trades[-1].qty == pytest.approx(held)
    from sqlalchemy import select

    from app.database.models import FillRow
    with rt.db.session() as s:
        [row] = s.scalars(select(FillRow).where(FillRow.order_id == sell["client_order_id"].split(":")[0])).all()
        assert float(row.qty) == pytest.approx(0.00997), "the fill table must match the broker's execution"
    rt.live.stop()


def protect_softly(rt, key, stop, target_distance=None, stop_distance=1_000.0):
    from app.execution.engine import Protection

    rt.portfolio.set_initial_stop(key, stop_distance)
    rt.engine.protections[key] = Protection(1, stop_distance, target_distance, None, stop_price=stop, soft_stop=True)


def sell_attempts(fake):
    return [r for r in fake.requests if r[0] == "POST" and r[1].endswith("/v2/orders") and (r[2] or {}).get("side") == "sell"]


def test_a_close_refused_again_and_again_raises_one_critical_alert_and_is_then_retried_only_after_a_pause(tmp_path):
    """BUG-2026-11-26 went unnoticed for days: the stop was refused at every price, about 100 times per position, with
    only a warning each time. After `close_retry_limit` refusals in a row: one critical alert, then one attempt per
    `close_retry_backoff_minutes`. The Close button is never held back."""
    held = 0.01
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, held, held)
    fake._refusal = lambda body: "asset BTC/USD is not active" if body["side"] == "sell" else None
    protect_softly(rt, key, stop=67_000.0)
    limits = rt.user_settings.risk
    assert (limits.close_retry_limit, limits.close_retry_backoff_minutes) == (3, 30.0)
    t0 = rt.clock()
    for minute in range(10):                                     # the price stays below the stop for ten minutes
        rt.engine.check_soft_exits(iid, 66_000.0, t0 + timedelta(minutes=minute))
    assert len(sell_attempts(fake)) == 3, "refusals beyond the limit kept being sent every minute"
    with rt.db.session() as s:
        crit = [n for n in s.query(Notification) if n.severity == "critical" and "refused 3 times" in n.title]
    assert len(crit) == 1
    [stuck] = rt.engine.refused_closes()
    assert stuck["held_back"] and stuck["refusals"] == 3 and "not active" in stuck["last_reason"]
    rt.engine.check_soft_exits(iid, 66_000.0, t0 + timedelta(minutes=2 + 31))  # the pause is over: one more attempt
    assert len(sell_attempts(fake)) == 4
    rt.engine.check_soft_exits(iid, 66_000.0, t0 + timedelta(minutes=2 + 32))
    assert len(sell_attempts(fake)) == 4
    rt.now[0] = t0 + timedelta(minutes=34)
    rt.close_position("alpaca-paper", iid, None, "trader@example.com")   # a person's close goes out at once, during the pause
    assert len(sell_attempts(fake)) == 5
    assert rt.engine.refused_closes()[0]["refusals"] == 4, "a person's close is not counted as an automatic refusal"
    # Once the broker accepts a close, the count starts over.
    fake._refusal = lambda body: None
    rt.now[0] = t0 + timedelta(minutes=35)
    [accepted] = rt.close_position("alpaca-paper", iid, None, "trader@example.com")
    assert accepted.status.value == "submitted" and len(sell_attempts(fake)) == 6 and rt.engine.refused_closes() == []
    rt.live.stop()


def test_each_trade_records_its_evidence_level_and_the_slippage_of_its_exit_against_the_planned_level(tmp_path):
    held = 0.01
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, held, held)
    rt.evidence[rt.evidence_key(*key)] = "exploration"
    protect_softly(rt, key, stop=67_000.0, stop_distance=1_000.0)   # entry 68,000, stop 67,000: 1R = 1,000 per coin
    [order] = rt.engine.check_soft_exits(iid, 66_900.0, rt.clock())  # seen through the stop
    sell = next(o for o in fake.orders.values() if o["side"] == "sell")
    fake.fill(sell["id"], 66_800.0)                                    # filled 200 below the stop
    rt.engine.poll_orders(rt.clock())
    t = rt.portfolio.trades[-1]
    assert t.exit_reason == "stop_loss" and t.evidence_level == "exploration"
    assert t.planned_exit == pytest.approx(67_000.0) and t.slippage_r == pytest.approx(-0.2)   # (66,800 - 67,000) / 1,000
    assert t.slippage_bps == pytest.approx(-200 / 67_000 * 10_000)                              # -29.85 bps
    assert t.r_multiple == pytest.approx(-1.2)                                                 # hand check: 0.01 x -1,200 / (0.01 x 1,000)
    report = rt.analytics.report(("evidence_level",))
    [row] = report["rows"]
    assert row["evidence_level"] == "exploration" and row["avg_slippage_r"] == pytest.approx(-0.2)
    rt.live.stop()


def test_a_take_profit_records_its_target_and_a_position_opened_by_hand_is_labelled_manual(tmp_path):
    from app.portfolio.engine import Slice

    held = 0.01
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, held, held)
    protect_softly(rt, key, stop=67_000.0, target_distance=2_000.0)   # target 70,000
    rt.engine.check_soft_exits(iid, 70_100.0, rt.clock())
    sell = next(o for o in fake.orders.values() if o["side"] == "sell")
    fake.fill(sell["id"], 70_050.0)
    rt.engine.poll_orders(rt.clock())
    t = rt.portfolio.trades[-1]
    assert t.exit_reason == "take_profit" and t.planned_exit == pytest.approx(70_000.0) and t.slippage_r == pytest.approx(0.05)
    assert t.evidence_level == "deployment", "a slice the scan did not open is not claimed to be validated"
    manual = ("alpaca-paper", iid, "manual")
    rt.portfolio.slices[manual] = Slice(0.01, 68_000.0, T0, 0.0)
    fake.positions = [{"symbol": "BTC/USD", "qty": "0.01", "side": "long", "avg_entry_price": "68000", "current_price": "69000"}]
    rt.close_position("alpaca-paper", iid, "manual", "trader@example.com")
    sell = [o for o in fake.orders.values() if o["side"] == "sell"][-1]
    fake.fill(sell["id"], 69_000.0)
    rt.engine.poll_orders(rt.clock())
    t = rt.portfolio.trades[-1]
    assert t.evidence_level == "manual" and t.planned_exit is None and t.slippage_r is None
    rt.live.stop()


def test_trades_recorded_before_these_fields_existed_load_and_report_as_unknown(tmp_path):
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, 0.01, 0.01)
    old = {"broker_id": "b", "instrument_id": iid, "strategy": "s", "direction": 1, "qty": 1.0, "entry_ts": T0.isoformat(),
           "exit_ts": T0.isoformat(), "entry_price": 1.0, "exit_price": 2.0, "commission": 0.0, "pnl_quote": 1.0, "pnl": 0.9, "exit_reason": "signal"}
    state = rt.portfolio.to_state()
    state["trades"] = [old]
    rt.portfolio.load_state(state)
    assert rt.portfolio.trades[0].evidence_level is None and rt.portfolio.trades[0].slippage_r is None
    [row] = rt.analytics.report(("evidence_level",))["rows"]
    assert row["evidence_level"] == "unknown" and row["avg_slippage_r"] is None
    rt.live.stop()



def test_alpacas_per_pair_minimum_order_is_adopted_and_a_holding_below_it_is_written_off_not_retried(tmp_path):
    """Alpaca publishes a minimum order and a quantity step per crypto pair and refuses orders below or off them. The
    platform assumed 0.00001 for every pair. It now takes the stricter of the two, and a holding below the minimum
    (which Alpaca would refuse to sell) is treated like one below the lot."""
    fake = FakeAlpaca()
    fake.assets = [a for a in fake.assets if a["symbol"] != "BTC/USD"] + [
        {"symbol": "BTC/USD", "tradable": True, "shortable": False, "fractionable": True, "class": "crypto",
         "min_order_size": "0.0001", "min_trade_increment": "0.000000001"}]
    _, rt, iid, key = crypto_at_alpaca(tmp_path, 0.00005, 0.00005, fake=fake)
    inst = rt.registry.get(iid)
    assert inst.lot_size == 0.00001, "a finer step than the platform's lot is not adopted (float precision of the lot check)"
    assert inst.min_qty == pytest.approx(0.0001) and inst.smallest_order == pytest.approx(0.0001)
    assert fake._refusal({"symbol": "BTC/USD", "side": "sell", "qty": "0.00005"}).startswith("qty must be")   # Alpaca's rule
    protect_softly(rt, key, stop=67_000.0)
    rt.engine.check_soft_exits(iid, 66_000.0, rt.clock())
    assert sell_attempts(fake) == [] and rt.portfolio.qty(key) == 0 and rt.portfolio.trades[-1].exit_reason == "dust"
    assert rt.portfolio.reconcile() == [], "coins below Alpaca's minimum left at the broker are not a discrepancy"
    rt.live.stop()


def opposite_slices_at_alpaca(tmp_path):
    """The state of STOCK:CLS in the 2 December health report: rsi_momentum long 25.258 and rate_of_change short 2 in the
    books. Alpaca keeps one net position, so it saw the "short" as a sale and holds long 23.258."""
    from app.portfolio.engine import Slice

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    iid = "STOCK:AAPL"
    long_key, short_key = ("alpaca-paper", iid, "rsi_momentum"), ("alpaca-paper", iid, "rate_of_change")
    rt.portfolio.slices[long_key] = Slice(25.258, 200.0, T0, 0.0)
    rt.portfolio.slices[short_key] = Slice(-2.0, 205.0, T0, 0.0)
    rt.portfolio.mark(iid, 210.0, rt.clock())
    fake.positions = [{"symbol": "AAPL", "qty": "23.258", "side": "long", "avg_entry_price": "199.6", "current_price": "210"}]
    return fake, rt, iid, long_key, short_key


def test_closing_one_of_two_opposite_positions_at_a_one_net_position_broker_crosses_them_in_the_books(tmp_path):
    """The short's cover was refused 32 times ("no longer held at the broker": the broker is long), and the long's sale
    was refused by Alpaca (25.258 requested, 23.258 held). The overlap is closed in the books, both sides at the current
    price, with no order; the books' net position, which is what Alpaca holds, does not change."""
    fake, rt, iid, long_key, short_key = opposite_slices_at_alpaca(tmp_path)
    out = rt.engine._close_slice(short_key, "signal", rt.clock())
    assert out.status.value == "cancelled" and "opposite position of another strategy" in out.reason
    assert [o for o in fake.orders.values()] == [], "nothing is sent for a cross"
    assert rt.portfolio.qty(short_key) == 0 and rt.portfolio.qty(long_key) == pytest.approx(23.258)
    crosses = [t for t in rt.portfolio.trades if t.exit_reason == "internal_cross"]
    assert {t.strategy for t in crosses} == {"rsi_momentum", "rate_of_change"} and all(t.exit_price == 210.0 for t in crosses)
    assert sum(t.pnl_quote for t in crosses) == pytest.approx(2 * (210 - 200) + 2 * (205 - 210)), "each side keeps its own entry price"
    assert rt.portfolio.reconcile() == [] and rt.engine.refused_closes() == []
    rt.live.stop()


def test_closing_the_larger_side_crosses_the_overlap_and_sells_only_what_the_broker_holds(tmp_path):
    fake, rt, iid, long_key, short_key = opposite_slices_at_alpaca(tmp_path)
    [close] = rt.close_position("alpaca-paper", iid, "rsi_momentum", "trader@example.com")
    assert close.status.value == "submitted", close.reason
    [sell] = [o for o in fake.orders.values() if o["side"] == "sell"]
    assert float(sell["qty"]) == pytest.approx(23.258), "Alpaca refuses to sell more than it holds"
    assert rt.portfolio.qty(short_key) == 0
    fake.fill(sell["id"], 210.0)
    fake.positions = []
    rt.engine.poll_orders(rt.clock())
    assert rt.portfolio.qty(long_key) == 0 and rt.portfolio.reconcile() == []
    rt.live.stop()


def test_no_strategy_opens_a_position_opposite_to_another_ones_at_a_one_net_position_broker(tmp_path):
    from app.domain.models import Order

    fake, rt, iid, long_key, short_key = opposite_slices_at_alpaca(tmp_path)
    rt.portfolio.slices.pop(short_key)
    fake.positions[0]["qty"] = "25.258"
    entry = Order(id=rt.engine._new_id(), client_order_id="t:opp", broker_id="alpaca-paper", instrument_id=iid, side=Side.SELL, qty=3,
                  strategy="rate_of_change", reason="signal", created_at=rt.clock(), updated_at=rt.clock())
    refused = rt.engine._submit(entry, rt.clock())
    assert refused.status.value == "rejected" and "opposite position" in refused.reason
    assert [o for o in fake.orders.values() if o["side"] == "sell"] == []
    # The internal paper account keeps one book per strategy: opposite positions there are fine.
    from types import SimpleNamespace

    from app.paper_trading.broker import _CAPS
    assert not rt.engine._nets(SimpleNamespace(capabilities=_CAPS))
    rt.live.stop()


def test_shorts_are_validated_and_proposed_only_where_the_trading_account_can_open_them(tmp_path):
    """DOGE short sales were refused 35 times: setups were validated long/short because shorts were allowed in the
    settings, but Alpaca never opens a crypto short. The rule now lives in one place (`can_short`), asked by the
    validation, the scan, the engine and the order check."""
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, 0.01, 0.01)
    alpaca = rt.brokers.get("alpaca-paper")
    assert not alpaca.can_short(rt.registry.get(iid))
    assert alpaca.can_short(rt.registry.get("STOCK:AAPL"))          # shortable and easy to borrow
    assert not alpaca.can_short(rt.registry.get("ETF:SPY"))         # listed as not shortable
    def autopilot(**kw):
        rt.user_settings = rt.user_settings.model_copy(update={"autopilot": rt.user_settings.autopilot.model_copy(update=kw)})

    autopilot(allow_short=True, broker_id="alpaca-paper")
    rt.autopilot._shorts_cache = {}
    assert rt.autopilot.shorts_for(iid) is False and rt.autopilot.shorts_for("STOCK:AAPL") is True
    autopilot(allow_short=False)
    rt.autopilot._shorts_cache = {}
    assert rt.autopilot.shorts_for("STOCK:AAPL") is False
    rt.live.stop()


def test_two_strategies_long_the_same_stock_at_alpaca_each_close_frees_only_its_own_reserved_shares(tmp_path):
    """RC-7 check: Alpaca reserves shares per symbol for every resting exit. Closing one strategy's position cancels its
    own stop and target, which frees exactly its shares; the other strategy keeps its protection."""
    from app.execution.engine import Protection
    from app.portfolio.engine import Slice

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake, fractional=False)
    iid = "STOCK:AAPL"
    a, b = ("alpaca-paper", iid, "ema_crossover"), ("alpaca-paper", iid, "macd")
    rt.portfolio.slices[a] = Slice(10.0, 200.0, T0, 0.0)
    rt.portfolio.slices[b] = Slice(5.0, 200.0, T0, 0.0)
    rt.portfolio.mark(iid, 205.0, rt.clock())
    fake.positions = [{"symbol": "AAPL", "qty": "15", "side": "long", "avg_entry_price": "200", "current_price": "205"}]
    for key in (a, b):
        rt.engine.protections[key] = Protection(1, 10.0, 20.0, None, stop_price=190.0)
        rt.engine._place_protection(key, rt.engine.protections[key], rt.clock())
    resting = [o for o in fake.orders.values() if o["status"] in ("new", "accepted")]
    assert sorted(float(o["qty"]) for o in resting) == [5.0, 10.0]                     # one exit per strategy, all 15 reserved
    [close] = rt.close_position("alpaca-paper", iid, "ema_crossover", "trader@example.com")
    assert close.status.value == "submitted", close.reason
    sells = [o for o in fake.orders.values() if o["type"] == "market" and o["side"] == "sell"]
    assert len(sells) == 1 and float(sells[0]["qty"]) == 10
    still = [o for o in fake.orders.values() if o["status"] in ("new", "accepted") and o["type"] != "market"]
    assert [float(o["qty"]) for o in still] == [5.0], "the other strategy's exit must stay in place"
    rt.live.stop()



def test_validations_use_the_costs_of_the_account_that_trades_and_are_redone_when_they_change(tmp_path):
    """Every validation used the built-in costs whatever the account: 0.1% per side on crypto (Alpaca charges 0.25%) and
    $1 minimum per stock order (Alpaca charges nothing). It now uses the Autopilot account's fee schedule and the risk
    settings' spread and slippage, records them, and is redone when they change."""
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, 0.01, 0.01)
    rt.user_settings = rt.user_settings.model_copy(update={"autopilot": rt.user_settings.autopilot.model_copy(update={"broker_id": "alpaca-paper"})})
    model = rt.execution_model_for(iid)
    assert model.commissions["crypto"].rate == 0.0025 and model.commissions["crypto"].maker_rate == 0.0015
    assert model.commissions["stock"].per_unit == 0 and model.commissions["stock"].minimum == 0
    assert (model.spread_bps, model.slippage_bps, model.stop_slippage_bps) == (rt.user_settings.risk.est_spread_bps, rt.user_settings.risk.est_slippage_bps, 0.0)
    sig = rt.cost_signature(iid)
    assert sig["commission"]["rate"] == 0.0025
    rt.user_settings = rt.user_settings.model_copy(update={"autopilot": rt.user_settings.autopilot.model_copy(update={"validation_stop_slippage_bps": 15.0})})
    assert rt.cost_signature(iid) != sig and rt.execution_model_for(iid).stop_slippage_bps == 15.0
    rt.live.stop()



def test_borrow_status_decides_short_sales_at_alpaca_and_the_deprecated_flag_is_only_a_fallback(tmp_path):
    """alpaca-py 0.45 marks `easy_to_borrow` deprecated in favour of `borrow_status`. A stock Alpaca lists as
    borrow_status "easy_to_borrow" with the old flag false must be shortable, and "hard_to_borrow" must not."""
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    alpaca, aapl = rt.brokers.get("alpaca-paper"), rt.registry.get("STOCK:AAPL")
    asset = alpaca.assets["AAPL"]                      # Alpaca's asset list as read at connect
    asset.update(easy_to_borrow=False, borrow_status="easy_to_borrow")
    assert alpaca.can_short(aapl)
    asset.update(easy_to_borrow=True, borrow_status="hard_to_borrow")
    assert not alpaca.can_short(aapl)
    asset.pop("borrow_status")
    assert alpaca.can_short(aapl)                      # old flag only: still honoured
    rt.live.stop()


def test_a_strategy_exit_of_a_position_below_the_smallest_order_writes_it_off_instead_of_being_refused_every_bar(tmp_path):
    """After the venue minimum was adopted (P1-4), positions opened earlier below it could no longer be closed: the
    strategy's own exit built its order directly and was refused at every bar ("less than the smallest order")."""
    from app.domain.models import Order

    fake = FakeAlpaca()
    fake.assets = [a for a in fake.assets if a["symbol"] != "BTC/USD"] + [
        {"symbol": "BTC/USD", "tradable": True, "shortable": False, "fractionable": True, "class": "crypto", "min_order_size": "0.0001"}]
    _, rt, iid, key = crypto_at_alpaca(tmp_path, 0.00005, 0.00005, price=68_000.0, fake=fake)   # worth about 3.1 EUR
    exit_ = Order(id=rt.engine._new_id(), client_order_id="dep|bar|close", broker_id="alpaca-paper", instrument_id=iid, side=Side.SELL,
                  qty=0.00005, reduce_only=True, strategy=key[2], reason="signal", created_at=rt.clock(), updated_at=rt.clock())
    out = rt.engine._submit(exit_, rt.clock())
    assert out.status.value == "cancelled" and "written off as dust" in out.reason
    assert rt.portfolio.qty(key) == 0 and rt.portfolio.trades[-1].exit_reason == "dust" and sell_attempts(fake) == []
    assert rt.engine.refused_closes() == []
    rt.live.stop()


def test_a_position_below_the_smallest_order_but_worth_more_than_dust_is_kept_and_alerted_never_written_off(tmp_path):
    """Safety net for a wrongly read venue minimum: a real position must never vanish from the books as "dust"."""
    fake = FakeAlpaca()
    fake.assets = [a for a in fake.assets if a["symbol"] != "BTC/USD"] + [
        {"symbol": "BTC/USD", "tradable": True, "shortable": False, "fractionable": True, "class": "crypto", "min_order_size": "1"}]
    _, rt, iid, key = crypto_at_alpaca(tmp_path, 0.5, 0.5, price=68_000.0, fake=fake)           # 0.5 BTC, "minimum" 1 BTC
    protect_softly(rt, key, stop=67_000.0)
    for minute in range(3):
        assert rt.engine.check_soft_exits(iid, 66_000.0, rt.clock() + timedelta(minutes=minute)) == []
    assert rt.portfolio.qty(key) == pytest.approx(0.5), "a real position was written off as dust"
    with rt.db.session() as s:
        crit = [n for n in s.query(Notification) if n.severity == "critical" and "below the venue's smallest order" in n.title]
    assert len(crit) == 1
    rt.portfolio.slices.pop(key)                                                                   # books flat, broker holds 0.5 BTC
    assert rt.portfolio.reconcile(), "0.5 BTC at the broker is a discrepancy, whatever minimum the venue reported"
    rt.live.stop()


def test_a_close_made_at_the_broker_never_takes_the_price_of_an_older_unrelated_order(tmp_path):
    """The price of a close made in Alpaca's app was the most recent filled order on the symbol not sent by the platform,
    however old: a forgotten order weeks earlier, at a very different price, could become the exit of today's position
    (the 2 December report showed SNDK exits 8.7x away from their entries). Only fills after the position was opened
    count; a broker price far from the market price is not used, and is reported."""
    from app.portfolio.engine import Slice

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    iid, key = "STOCK:AAPL", ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    opened = rt.clock()
    rt.portfolio.slices[key] = Slice(10.0, 200.0, opened, 0.0)
    rt.portfolio.mark(iid, 210.0, rt.clock())
    fake.positions = []
    old = (opened - timedelta(days=20)).isoformat()
    fake.outside.append({"id": "app-old", "client_order_id": "web-old", "symbol": "AAPL", "side": "sell", "qty": "10", "status": "filled",
                         "filled_qty": "10", "filled_avg_price": "1800", "filled_at": old})
    rt.engine.sync_with_broker(rt.clock(), confirmed=True)
    t = rt.portfolio.trades[-1]
    assert t.exit_reason == "closed_at_broker" and t.exit_price == pytest.approx(210.0), "an order filled before the position existed was used"
    # A fill after the opening, but far from the market: not used either, and said loudly.
    rt.portfolio.slices[key] = Slice(10.0, 200.0, opened, 0.0)
    fake.outside.append({"id": "app-new", "client_order_id": "web-new", "symbol": "AAPL", "side": "sell", "qty": "10", "status": "filled",
                         "filled_qty": "10", "filled_avg_price": "1800", "filled_at": (opened + timedelta(minutes=1)).isoformat()})
    rt.engine.sync_with_broker(rt.clock(), confirmed=True)
    assert rt.portfolio.trades[-1].exit_price == pytest.approx(210.0)
    with rt.db.session() as s:
        assert [n for n in s.query(Notification) if n.severity == "critical" and "Suspect broker price for STOCK:AAPL" in n.title]
    # A plausible one after the opening is the exit price.
    rt.portfolio.slices[key] = Slice(10.0, 200.0, opened, 0.0)
    fake.outside.append({"id": "app-ok", "client_order_id": "web-ok", "symbol": "AAPL", "side": "sell", "qty": "10", "status": "filled",
                         "filled_qty": "10", "filled_avg_price": "212.5", "filled_at": (opened + timedelta(minutes=2)).isoformat()})
    rt.engine.sync_with_broker(rt.clock(), confirmed=True)
    assert rt.portfolio.trades[-1].exit_price == pytest.approx(212.5)
    rt.live.stop()


def test_a_fill_far_from_the_market_price_raises_a_critical_alert(tmp_path):
    held = 0.01
    fake, rt, iid, key = crypto_at_alpaca(tmp_path, held, held)          # market price 68,000
    rt.close_position("alpaca-paper", iid, None, "trader@example.com")
    sell = next(o for o in fake.orders.values() if o["side"] == "sell")
    fake.fill(sell["id"], 7_800.0)                                         # 89% below the market: data or fill is wrong
    rt.engine.poll_orders(rt.clock())
    assert rt.portfolio.trades[-1].exit_price == 7_800.0                   # booked as the broker reported it...
    with rt.db.session() as s:                                             # ...but never silently
        assert [n for n in s.query(Notification) if n.severity == "critical" and "far from its market price" in n.title]
    rt.live.stop()



def test_orders_in_the_platforms_format_that_this_copy_never_sent_reveal_a_second_copy_trading_the_account(tmp_path):
    """The 3 December report: refusals of closes with quantities this version can no longer produce, positions "opened
    outside the platform", closes "made at the broker" at 03:19 New York time. All fit a second, older copy of the
    platform trading the same Alpaca account. It is now detected and raised as a critical alert, once."""
    from app.portfolio.engine import Slice

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    rt.portfolio.slices[key] = Slice(10.0, 200.0, rt.clock(), 0.0)
    rt.portfolio.mark("STOCK:AAPL", 205.0, rt.clock())
    # A sale by a person in Alpaca's app has Alpaca's own kind of id: not a second platform.
    close_in_alpacas_app(fake, "AAPL", 4, 205.0)
    fake.positions = [{"symbol": "AAPL", "qty": "6", "side": "long", "avg_entry_price": "200", "current_price": "205"}]
    rt.engine.sync_with_broker(rt.clock(), confirmed=True, fresh=True)
    with rt.db.session() as s:
        assert not [n for n in s.query(Notification) if "Another copy of the platform" in n.title]
    # An order with this platform's id format that this copy never sent: another copy is trading.
    fake.outside.append({"id": "x1", "client_order_id": "o0000042:stop_loss", "symbol": "AAPL", "side": "sell", "qty": "6", "status": "filled",
                         "filled_qty": "6", "filled_avg_price": "204", "submitted_at": datetime.now(timezone.utc).isoformat(),
                         "filled_at": datetime.now(timezone.utc).isoformat()})
    fake.positions = []
    rt.engine.sync_with_broker(rt.clock(), confirmed=True, fresh=True)
    rt.engine.sync_with_broker(rt.clock(), confirmed=True, fresh=True)
    with rt.db.session() as s:
        alerts = [n for n in s.query(Notification) if n.severity == "critical" and "Another copy of the platform is trading alpaca-paper" in n.title]
    assert len(alerts) == 1 and "o0000042:stop_loss" in alerts[0].body
    rt.live.stop()


def test_each_copy_of_the_platform_leaves_a_heartbeat_so_two_copies_on_one_database_are_seen(tmp_path):
    from app.api.routes_trading import instances

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    rt.persist()
    with rt.db.session() as s:
        from app.database.models import AppSetting
        s.add(AppSetting(key="instance:old-container:7", value={"seen": datetime.now(timezone.utc).isoformat()}))
    with rt.db.session() as s:
        out = instances(15, None, rt, s)
    assert out["this"] in [i["instance"] for i in out["recent"]] and "old-container:7" in [i["instance"] for i in out["recent"]]
    # A restart (3 December 19:05 / 19:07): the old copy last wrote BEFORE this one started. Not two copies.
    now = datetime.now(timezone.utc)
    with rt.db.session() as s:
        row = s.get(AppSetting, "instance:old-container:7")
        row.value = {"seen": (rt.process_started - timedelta(minutes=2)).isoformat(), "started": (now - timedelta(days=1)).isoformat()}
    with rt.db.session() as s:
        assert instances(15, None, rt, s)["concurrent"] == []
    # Two copies at once: each still writing after the other started.
    with rt.db.session() as s:
        row = s.get(AppSetting, "instance:old-container:7")
        row.value = {"seen": (now + timedelta(minutes=5)).isoformat(), "started": (now - timedelta(days=1)).isoformat()}
    rt.persist()
    with rt.db.session() as s:
        future = s.get(AppSetting, rt.instance_key())
        future.value = {**future.value, "seen": (now + timedelta(minutes=5)).isoformat()}
    with rt.db.session() as s:
        assert set(instances(15, None, rt, s)["concurrent"]) == {"old-container:7", rt.instance_key().removeprefix("instance:")}
    rt.live.stop()


def doge_at_alpaca(tmp_path):
    fake = FakeAlpaca()
    fake.assets.append({"symbol": "DOGE/USD", "tradable": True, "shortable": False, "fractionable": True, "class": "crypto"})
    rt = alpaca_runtime(tmp_path, fake)
    iid = "CRYPTO:DOGE/USD"
    rt.registry.register(Instrument(id=iid, asset_class=AssetClass.CRYPTO, symbol="DOGE/USD", base_currency="DOGE", quote_currency="USD",
                                    calendar="24x7", lot_size=0.00001, min_qty=0.00001))
    rt.brokers.get("alpaca-paper").map_instruments()
    rt.portfolio.mark(iid, 0.06, rt.clock())
    return fake, rt, iid


def test_two_stops_in_the_same_minute_do_not_block_each_other_for_half_an_hour(tmp_path):
    """3 December 05:21: the rsi_reversion and bollinger_reversion stops on DOGE fired together. Alpaca already showed the
    rsi sale while the books did not, so bollinger's share looked gone: refused 3 times as "no longer held", then held
    back 30 minutes by the refusal back-off; the stop went out at 05:57."""
    from app.portfolio.engine import Slice

    fake, rt, iid = doge_at_alpaca(tmp_path)
    rsi, boll = ("alpaca-paper", iid, "rsi_reversion"), ("alpaca-paper", iid, "bollinger_reversion")
    rt.portfolio.slices[rsi] = Slice(27_281.28163, 0.061, T0, 0.0)
    rt.portfolio.slices[boll] = Slice(363.69628, 0.061, T0, 0.0)
    fake.positions = [{"symbol": "DOGE/USD", "qty": str(27_281.28163 + 363.69628), "side": "long", "avg_entry_price": "0.061", "current_price": "0.06"}]
    [rsi_close] = [o for o in [rt.engine._close_slice(rsi, "stop_loss", rt.clock())] if o]
    assert rsi_close.status.value == "submitted"
    rsi_at_alpaca = next(o for o in fake.orders.values() if o["side"] == "sell")
    fake.fill(rsi_at_alpaca["id"], 0.06)            # Alpaca executed the rsi sale...
    fake.positions[0]["qty"] = "363.69628"          # ...and shows it, before the platform has polled and booked it
    boll_close = rt.engine._close_slice(boll, "stop_loss", rt.clock())
    assert boll_close.status.value == "submitted", boll_close.reason
    rt.live.stop()


def test_a_no_longer_held_refusal_is_not_counted_toward_the_back_off(tmp_path):
    from app.portfolio.engine import Slice

    fake, rt, iid = doge_at_alpaca(tmp_path)
    boll = ("alpaca-paper", iid, "bollinger_reversion")
    for minute in range(4):
        rt.portfolio.slices[boll] = Slice(363.69628, 0.061, T0, 0.0)
        fake.positions = []                         # gone at the broker (each time the books are told again)
        out = rt.engine._close_slice(boll, "stop_loss", rt.clock() + timedelta(seconds=minute))
        assert out is not None and "no longer held" in out.reason
    assert not rt.engine.close_held_back(boll, rt.clock() + timedelta(seconds=5))
    rt.live.stop()


def test_dust_left_by_successive_closes_is_never_adopted_as_a_position_opened_outside_the_platform(tmp_path):
    """Four "Position opened outside the platform: DOGE" of 0.000006 DOGE: once the books held one piece of dust, the next
    piece was no longer recognised as dust and was adopted as a manual position."""
    from app.portfolio.engine import Slice

    fake, rt, iid = doge_at_alpaca(tmp_path)
    dust = ("alpaca-paper", iid, "manual:broker")
    rt.portfolio.slices[dust] = Slice(5.66e-05, 0.0585, T0, 0.0)
    fake.positions = [{"symbol": "DOGE/USD", "qty": str(5.66e-05 + 5.52e-06), "side": "long", "avg_entry_price": "0.06", "current_price": "0.06"}]
    assert rt.engine.sync_with_broker(rt.clock(), confirmed=True, fresh=True) == []
    assert rt.portfolio.reconcile() == []
    assert rt.portfolio.qty(dust) == pytest.approx(5.66e-05)
    rt.live.stop()


def test_after_a_restart_a_paper_account_with_positions_is_connected_again_by_itself(tmp_path, monkeypatch):
    """3 December 13:04-14:15: NVDA stops refused with "Unknown broker account alpaca-paper". External accounts were
    connected only when a person pressed Connect: after every restart (every update) the Alpaca positions had no route
    for their stops. A paper account the books need is now connected again at start, and retried every minute while it
    fails (one critical alert per outage). A live account is never reconnected by itself."""
    from app.portfolio.engine import Slice

    monkeypatch.setenv("QAT_BROKER_AUTOCONNECT", "true")
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    rt.portfolio.slices[("alpaca-paper", "STOCK:AAPL", "ema_crossover")] = Slice(10.0, 200.0, T0, 0.0)
    rt.persist()
    rt.live.stop()
    # Restart: a new runtime on the same database. Alpaca does not answer at first.
    fake.fail = 503
    rt2 = TradingRuntime(rt.db, Settings(_env_file=None, credential_key=rt.settings.credential_key), clock=rt.clock)
    rt2.broker_http_clients["alpaca-paper"] = fake.client()
    rt2.start()
    assert "alpaca-paper" not in {a.broker_id for a in rt2.brokers.all()}
    with rt2.db.session() as s:
        assert len([n for n in s.query(Notification) if n.severity == "critical" and "Broker alpaca-paper is not connected" in n.title]) == 1
    rt.now[0] += timedelta(minutes=2)
    rt2.autopilot.tick()                                   # the next minute: Alpaca answers again
    assert "alpaca-paper" in {a.broker_id for a in rt2.brokers.all()}
    with rt2.db.session() as s:
        assert [n for n in s.query(Notification) if "Broker alpaca-paper connected again" in n.title]
    rt2.live.stop()


def test_a_live_account_is_never_reconnected_by_itself(tmp_path, monkeypatch):
    monkeypatch.setenv("QAT_BROKER_AUTOCONNECT", "true")
    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    with rt.db.session() as s:
        s.add(BrokerAccount(id="alpaca-live", adapter="alpaca", label="Alpaca live", is_live=True, currency="USD", config={}))
    from app.portfolio.engine import Slice
    rt.portfolio.slices[("alpaca-live", "STOCK:AAPL", "ema_crossover")] = Slice(1.0, 200.0, T0, 0.0)
    rt.settings = Settings(_env_file=None, credential_key=rt.settings.credential_key)
    assert rt.ensure_brokers() == [] and "alpaca-live" not in {a.broker_id for a in rt.brokers.all()}
    with rt.db.session() as s:
        assert [n for n in s.query(Notification) if n.severity == "critical" and "Live account alpaca-live is not connected" in n.title]
    assert not [r for r in fake.requests if "api.alpaca.markets" in r[1] and "paper" not in r[1]]
    rt.live.stop()


def test_one_alpaca_symbol_belongs_to_one_instrument_and_a_listing_is_never_added_twice(tmp_path):
    """The 3 December report showed STOCK:TQQQ and ETF:TQQQ, both "TQQQ" at Alpaca. Alpaca keeps ONE position per
    symbol, and the platform matched it to whichever instrument came last: each saw the other's trades as changes made
    outside the platform."""
    from app.instruments.registry import make_equity
    from app.portfolio.engine import Slice

    fake = FakeAlpaca()
    fake.assets.append({"symbol": "TQQQ", "tradable": True, "shortable": True, "fractionable": True, "class": "us_equity"})
    rt = alpaca_runtime(tmp_path, fake)
    alpaca = rt.brokers.get("alpaca-paper")
    alpaca.assets["TQQQ"] = fake.assets[-1]
    stock, etf = make_equity("TQQQ", "US", AssetClass.STOCK), make_equity("TQQQ", "US", AssetClass.ETF)
    for inst in (stock, etf):                                       # the state found on the user's platform
        rt.registry.register(inst)
        rt.registry.map_symbol("alpaca-paper", inst.id, "TQQQ")
    rt.portfolio.slices[("alpaca-paper", stock.id, "donchian_breakout")] = Slice(4.0, 50.0, T0, 0.0)
    assert rt.one_instrument_per_symbol("alpaca-paper") == [etf.id]   # the one holding the position keeps the symbol
    assert rt.registry.is_mapped("alpaca-paper", stock.id) and not rt.registry.is_mapped("alpaca-paper", etf.id)
    alpaca.map_instruments()
    assert not rt.registry.is_mapped("alpaca-paper", etf.id), "mapped again to a symbol another instrument holds"
    # Adding the same listing under the other class is "already known", never a second instrument.
    out = rt.add_instruments(["TQQQ"], "US", "etf", "admin")
    assert out["created"] == [] and out["existing"] == [etf.id]
    rt.registry.unregister(etf.id)
    out = rt.add_instruments(["TQQQ"], "US", "etf", "admin")
    assert out["created"] == [] and out["existing"] == [stock.id]
    rt.live.stop()


def test_a_stock_split_is_taken_into_the_books_and_never_read_as_trades_or_a_stop(tmp_path):
    """SNDK split 8-for-1 in November 2026 while the platform was short 7 at 775.63. The books kept -7 at 775.63: the
    cover of 7 at 89 was booked as +4,410 EUR and the 49 shares the split added as a +30,860 EUR "close at the broker"
    (actual result about +445 USD). A split is now recognised (whole ratio on the quantity, same ratio on the average
    price) and the books, stops and targets adjusted; a stop never fires on the split price."""
    from app.execution.engine import Protection
    from app.portfolio.engine import Slice

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    iid, key = "STOCK:AAPL", ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    rt.portfolio.slices[key] = Slice(10.0, 800.0, T0, 0.0)            # long 10 at 800, stop 760 watched by the platform
    rt.portfolio.set_initial_stop(key, 40.0)
    rt.engine.protections[key] = Protection(1, 40.0, 80.0, None, stop_price=760.0, soft_stop=True)
    rt.portfolio.mark(iid, 800.0, rt.clock())
    # Overnight: 8-for-1. Alpaca shows 80 shares at 100; the first price is 101.
    fake.positions = [{"symbol": "AAPL", "qty": "80", "side": "long", "avg_entry_price": "100", "current_price": "101"}]
    assert rt.engine.check_soft_exits(iid, 101.0, rt.clock()) == []
    assert [o for o in fake.orders.values() if o["side"] == "sell" and o["type"] == "market"] == [], "the stop fired on the split price"
    [oco] = [o for o in fake.orders.values() if o.get("order_class") == "oco"]       # protection placed again for 80 shares
    assert float(oco["qty"]) == 80 and float(oco["legs"][0]["stop_price"]) == pytest.approx(95.0)
    s, prot = rt.portfolio.slices[key], rt.engine.protections[key]
    assert (s.qty, s.avg_price, s.initial_stop_distance) == (80.0, 100.0, 5.0)
    assert prot.stop_price == pytest.approx(95.0) and prot.take_profit_distance == pytest.approx(10.0)
    assert rt.portfolio.reconcile() == [] and rt.portfolio.trades == []
    with rt.db.session() as db:
        assert [n for n in db.query(Notification) if "Stock split of STOCK:AAPL (8-for-1)" in n.title]
    # A real crash far through the stop (no split at the broker) still closes the position.
    rt.engine.protections[key].soft_stop = True
    rt.engine.protections[key].stop_order = rt.engine.protections[key].target_order = None
    oco["status"] = "canceled"                                                     # as if the broker could not hold it
    fake.positions[0].update(current_price="40")
    rt.engine.check_soft_exits(iid, 40.0, rt.clock())
    assert [o for o in fake.orders.values() if o["side"] == "sell" and o["type"] == "market"]
    rt.live.stop()


def test_a_short_through_a_split_and_a_reverse_split_are_both_recognised(tmp_path):
    from app.portfolio.engine import Slice

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    key = ("alpaca-paper", "STOCK:AAPL", "ema_crossover")
    rt.portfolio.slices[key] = Slice(-7.0, 775.63, T0, 0.0)            # the SNDK case
    fake.positions = [{"symbol": "AAPL", "qty": "-56", "side": "short", "avg_entry_price": str(775.63 / 8), "current_price": "89"}]
    notes = rt.engine.sync_with_broker(rt.clock(), fresh=True)
    assert notes and rt.portfolio.slices[key].qty == pytest.approx(-56) and rt.portfolio.slices[key].avg_price == pytest.approx(96.95375)
    rt.portfolio.slices[key] = Slice(100.0, 2.0, T0, 0.0)              # 1-for-10 reverse split
    fake.positions = [{"symbol": "AAPL", "qty": "10", "side": "long", "avg_entry_price": "20", "current_price": "21"}]
    rt.engine.sync_with_broker(rt.clock(), fresh=True)
    assert rt.portfolio.slices[key].qty == pytest.approx(10) and rt.portfolio.slices[key].avg_price == pytest.approx(20)
    # Shares moved by a whole ratio but the price did not: a person's trade, not a split (left to the usual confirmation).
    rt.portfolio.slices[key] = Slice(10.0, 20.0, T0, 0.0)
    fake.positions = [{"symbol": "AAPL", "qty": "20", "side": "long", "avg_entry_price": "20", "current_price": "21"}]
    rt.engine.sync_with_broker(rt.clock(), fresh=True)
    assert rt.portfolio.slices[key].qty == pytest.approx(10)
    rt.live.stop()


def test_closed_trades_are_corrected_only_on_request_all_or_nothing_and_keep_their_original(tmp_path):
    from app.analytics.report import breakdown
    from app.portfolio.engine import ClosedTrade
    from app.scripts.correct_split import plan

    fake = FakeAlpaca()
    rt = alpaca_runtime(tmp_path, fake)
    t0 = datetime(2026, 11, 19, 17, 48, 1, tzinfo=timezone.utc)
    t1, t2 = datetime(2026, 11, 30, 15, 16, 4, tzinfo=timezone.utc), datetime(2026, 12, 1, 8, 19, 50, tzinfo=timezone.utc)
    a_net, b_net = 7 * (775.63 - 89.004286), 49 * (775.63 - 89.18)
    rt.portfolio.trades += [
        ClosedTrade("alpaca-paper", "STOCK:SNDK", "ema_crossover", -1, 7.0, t0, t1, 775.63, 89.004286, 0.0, a_net, a_net * 0.9, "signal",
                    pnl_net_quote=a_net, pnl_base=a_net * 0.9, initial_stop_distance=40.0),
        ClosedTrade("alpaca-paper", "STOCK:SNDK", "ema_crossover", 1, 49.0, t1 + timedelta(seconds=10), t2, 89.18, 775.63, 0.0, b_net, b_net * 0.9,
                    "closed_at_broker", pnl_net_quote=b_net, pnl_base=b_net * 0.9)]
    corrections, _ = plan([t.to_dict() for t in rt.portfolio.trades], "STOCK:SNDK", 8)
    preview = rt.analytics.correct(corrections, "split 8-for-1", "admin", apply=False)
    assert not preview["applied"] and rt.portfolio.trades[-1].exit_price == 775.63        # a preview changes nothing
    rt.analytics.correct(corrections, "split 8-for-1", "admin", apply=True)
    a, b = rt.portfolio.trades[-2:]
    assert a.pnl_quote == pytest.approx(55.646248, abs=1e-6) and b.exit_reason == "split_netted" and b.exit_ts == t1 + timedelta(seconds=10)
    assert b.correction["original"]["exit_price"] == 775.63 and b.correction["by"] == "admin" and b.correction["note"] == "split 8-for-1"
    assert breakdown([t.to_dict() for t in rt.portfolio.trades], 30)["total"]["pnl_base"] == pytest.approx((55.646248 + 380.91375) * 0.9, abs=1e-3)
    with pytest.raises(ValueError, match="nothing was changed"):                             # never corrected twice
        rt.analytics.correct(corrections, "again", "admin", apply=True)
    # Survives a restart.
    rt.persist()
    state = rt.portfolio.to_state()
    rt.portfolio.load_state(state)
    assert rt.portfolio.trades[-1].correction["original"]["exit_reason"] == "closed_at_broker"
    rt.live.stop()
