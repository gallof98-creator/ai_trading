"""Execution quality: every order keeps the signal's price, the price it was sent on, when it was sent and when it first
executed; the report turns them into slippage and latency. Old orders without these fields still load."""
import pytest

from app.analytics.execution_quality import measure, report
from app.domain.models import Order
from tests.integration.test_semi_auto import proposal_on_live_feed, tick


def test_an_approved_entry_records_its_requested_price_send_time_and_first_fill_and_the_report_measures_them(tmp_path):
    rt, minute, price = proposal_on_live_feed(tmp_path)
    approval = next(iter(rt.engine.approvals.values()))
    assert approval.order.requested_price == pytest.approx(price) and approval.order.signal_price == pytest.approx(price)
    assert approval.order.submitted_at is None                       # a proposal is not sent
    tick(rt, "BTC/USD", price * 1.0001, minute, 30)                  # the price of the moment of approval
    order = rt.resolve_approval(approval.id, True, "admin")
    assert order.submitted_at == rt.now[0]                           # the wall clock at sending, not a bar time
    assert order.requested_price == pytest.approx(price * 1.0001) and order.signal_price == pytest.approx(price)
    for k in range(1, 4):
        tick(rt, "BTC/USD", price * 1.0002, minute + k)
    done = rt.engine.orders[order.id]
    assert done.filled_qty > 0 and done.first_fill_at is not None and done.first_fill_at >= done.submitted_at
    assert done.requested_price is not None and done.signal_price == pytest.approx(price)
    m = measure(done.model_dump(mode="json"))                        # what is stored in the orders table
    assert m["kind"] == "entry" and m["venue"] == "simulated" and m["latency_s"] >= 0
    assert m["slippage_bps"] == pytest.approx((done.avg_fill_price / done.requested_price - 1) * 10_000)
    out = report([done.model_dump(mode="json")])
    assert out["executed_orders"] == 1 and out["with_requested_price"] == 1 and out["groups"][0]["slippage_bps"]["n"] == 1


def test_orders_stored_before_the_execution_fields_load_and_are_counted_without_measurement():
    old = {"id": "o1", "broker_id": "b", "instrument_id": "STOCK:X", "side": "sell", "qty": 3, "filled_qty": 3, "avg_fill_price": 99.0,
           "status": "filled", "type": "market", "reduce_only": True, "is_simulated": False}
    assert Order.model_validate(old).requested_price is None
    out = report([old, {**old, "id": "o2", "filled_qty": 0, "avg_fill_price": None}])
    assert out["executed_orders"] == 1 and out["without_measurement"] == 1 and out["groups"][0]["slippage_bps"] is None
    sold = measure({**old, "requested_price": 100.0, "submitted_at": "2026-12-04T15:00:00+00:00", "first_fill_at": "2026-12-04T15:00:00.350000+00:00"})
    assert sold["slippage_bps"] == pytest.approx(100.0) and sold["latency_s"] == pytest.approx(0.35)   # sold 1% lower: a cost



def test_the_execution_quality_endpoint_reads_the_stored_orders(client, db):
    from datetime import datetime, timezone

    from app.database.models import OrderRow
    from tests.conftest import login

    now = datetime.now(timezone.utc)
    order = Order(broker_id="alpaca-paper", instrument_id="STOCK:X", side="buy", qty=10, filled_qty=10, avg_fill_price=100.2, status="filled",
                  is_simulated=False, requested_price=100.0, submitted_at=now, first_fill_at=now, created_at=now, updated_at=now)
    with db.session() as s:
        s.add(OrderRow(id=order.id, idempotency_key=order.client_order_id, broker_account_id=order.broker_id, is_simulated=False,
                       instrument_id=order.instrument_id, side="buy", qty=10, status="filled", payload=order.model_dump(mode="json"),
                       created_at=now, updated_at=now))
    out = client.get("/api/analytics/execution-quality?days=7", headers=login(client)).json()
    assert out["executed_orders"] == 1 and out["groups"][0]["venue"] == "broker"
    assert out["groups"][0]["slippage_bps"]["median"] == pytest.approx(20.0)        # bought 0.2% above the price it was sent on
    assert client.get("/api/analytics/execution-quality").status_code == 401
