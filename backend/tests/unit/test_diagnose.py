"""The health report is our only view of the running system: its classification of what is a live problem is tested."""
from datetime import datetime, timedelta, timezone

import httpx

from app.scripts import diagnose


def run(monkeypatch, capsys, routes: dict) -> str:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        for prefix, body in routes.items():
            if path.startswith(prefix):
                return httpx.Response(200, json=body)
        return httpx.Response(200, json={})

    real = httpx.Client
    monkeypatch.setattr(diagnose, "_token", lambda: "t")
    monkeypatch.setattr(diagnose.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), base_url=kw["base_url"]))
    diagnose.main()
    return capsys.readouterr().out


def iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def test_repeated_refusals_say_when_they_last_happened_and_only_recent_ones_are_problems(monkeypatch, capsys):
    old = [{"status": "rejected", "instrument_id": "CRYPTO:DOGE/USD", "side": "sell", "updated_at": iso(3 * 24 * 60 + k),
            "reason": "stop_loss | rejected: quantity 215914.76521755 is not a multiple of lot size 1e-05"} for k in range(30)]
    recent = [{"status": "rejected", "instrument_id": "STOCK:CLS", "side": "buy", "updated_at": iso(10 + k),
               "reason": "signal | rejected: the position is no longer held at the broker"} for k in range(6)]
    trades = [{"exit_ts": iso(60), "instrument_id": "CRYPTO:BTC/USD", "strategy": "s", "exit_reason": "closed_at_broker", "evidence_level": "exploration",
               "qty": 1.0, "entry_price": 1.0, "exit_price": 2.0, "pnl_base": 30_000.0, "r_multiple": 40.0},
              {"exit_ts": iso(30), "entry_ts": iso(3000), "instrument_id": "STOCK:SNDK", "broker_id": "alpaca-paper", "strategy": "ema_crossover",
               "exit_reason": "closed_at_broker", "qty": 49.0, "entry_price": 89.18, "exit_price": 775.63, "pnl_base": 30_860.32, "r_multiple": 132.4}]
    # The same instrument and side, another reason, recent: must not lend its time to the old reason (3 December).
    doge_now = [{"status": "rejected", "instrument_id": "CRYPTO:DOGE/USD", "side": "sell", "updated_at": iso(20 + k), "created_at": iso(20 + k),
                 "reason": "stop_loss | rejected: the position is no longer held at the broker"} for k in range(5)]
    # A risk limit at work and a resting stop waiting for days (3 December): neither is a defect.
    limit = [{"status": "rejected", "instrument_id": "ETF:TQQQ", "side": "buy", "updated_at": iso(5 + k), "created_at": iso(5 + k),
              "reason": "signal | rejected: maximum of 30 concurrent positions reached"} for k in range(6)]
    resting = [{"status": "submitted", "instrument_id": "CRYPTO:DOGE/USD", "side": "buy", "type": "stop", "updated_at": iso(3 * 24 * 60),
                "created_at": iso(3 * 24 * 60), "reason": "stop_loss"}]
    out = run(monkeypatch, capsys, {"/health": {"status": "ok"}, "/api/orders": old + recent + doge_now + limit + resting, "/api/trades": trades, "/api/system/instances": {"minutes": 15, "concurrent": ["abc:1", "old:7"], "recent": [
                                         {"instance": "abc:1", "seen": iso(1)}, {"instance": "old:7", "seen": iso(2)}]}, "/api/analytics/drift": {"rows": [
                                         {"strategy": "s", "instrument_id": "I", "timeframe": "1h", "status": "below", "live_trades": 12,
                                          "live_mean_r": -0.8, "validation_mean_r": 0.3, "threshold_r": -0.18}]},
                                     "/api/analytics/trades?by=exit_reason": {"total": {"trades": 1}, "rows": [
                                         {"exit_reason": "stop_loss", "with_slippage": 3, "avg_slippage_r": -0.3, "avg_slippage_bps": -25.0, "worst_slippage_r": -1.4}]}})
    problems, details = out.split("DETAILS")
    assert "buy STOCK:CLS rejected 6 times" in problems and "no longer held" in problems
    assert "not a multiple of lot size" not in problems, "a refusal that stopped three days ago is history, not a live problem"
    assert "sell CRYPTO:DOGE/USD rejected 5 times" in problems and "no longer held" in problems
    assert "(old, not repeating now) sell CRYPTO:DOGE/USD rejected 30 times" in details and "not a multiple of lot size" in details
    assert "slippage at stop_loss: 3 trades, average -0.3 R (-25.0 bps), worst -1.4 R" in details
    assert "largest: " in details and "closed_at_broker evidence exploration" in details and "R 40.0" in details
    assert "setup below its validation: s I 1h: 12 live trades average -0.80 R, validation 0.30 R (threshold -0.18)" in problems
    assert "TQQQ" not in problems and "(a risk limit at work) buy ETF:TQQQ rejected 6 times" in details
    assert "working for more than a day" not in problems
    assert "1 trade(s) with an implausible price move" in problems and "30,860.32" in problems and "SNDK alpaca-paper closed_at_broker" in problems
    assert "[stop_loss None reduce_only=None None]" in details    # which exit, order type, reduce-only flag, strategy
    assert "2 copies of the platform writing to this database AT THE SAME TIME" in problems and "old:7" in problems


def test_the_instrument_detail_prints_every_order_field_that_says_where_an_order_came_from(tmp_path, monkeypatch, capsys):
    from app.database.base import Database
    from app.database.models import AppSetting, OrderRow

    url = f"sqlite:///{tmp_path}/d.db"
    db = Database(url)
    db.create_all()
    t = datetime(2026, 11, 26, 19, 6, tzinfo=timezone.utc)
    with db.session() as s:
        s.add(OrderRow(id="o0000777", idempotency_key="dep9|x|close", broker_account_id="alpaca-paper", is_simulated=False, instrument_id="CRYPTO:DOGE/USD",
                       side="sell", qty=98718.6890721485, status="rejected", payload={"client_order_id": "dep9|x|close", "created_at": t.isoformat(),
                       "updated_at": t.isoformat(), "side": "sell", "qty": 98718.6890721485, "type": "market", "reduce_only": True, "status": "rejected",
                       "strategy": "bollinger_reversion", "reason": "signal | rejected: quantity 98718.6890721485 is not a multiple of lot size 1e-05"},
                       created_at=t, updated_at=t))
        s.add(AppSetting(key="runtime:portfolio", value={"slices": [["alpaca-paper", "CRYPTO:DOGE/USD", "bollinger_reversion", 98718.6890721485, 0.18, t.isoformat()]]}))
        s.add(AppSetting(key="runtime:engine", value={"n": 700, "protections": []}))
    monkeypatch.setattr(diagnose, "get_settings", lambda: type("S", (), {"database_url": url})())
    diagnose.instrument_detail("CRYPTO:DOGE/USD")
    out = capsys.readouterr().out
    assert "o0000777 client=dep9|x|close created=2026-11-26T19:06:00" in out and "reduce_only=True status=rejected strategy=bollinger_reversion" in out
    assert "bollinger_reversion qty=98718.6890721485" in out
    assert "Engine order counter (next id): 700; highest order id in the database: o0000777" in out


def test_the_report_shows_execution_quality_and_whether_the_portfolio_factor_limits_are_on(monkeypatch, capsys):
    eq = {"with_requested_price": 12, "without_measurement": 40, "groups": [
        {"venue": "broker", "broker_id": "alpaca-paper", "asset_class": "stock", "kind": "entry", "type": "market",
         "slippage_bps": {"n": 12, "mean": 3.0, "median": 2.5, "p90": 9.0, "worst": 15.0}, "latency_s": {"n": 12, "mean": 0.6, "median": 0.4, "p90": 1.2, "worst": 2.0}}]}
    out = run(monkeypatch, capsys, {"/api/analytics/execution-quality": eq, "/api/settings": {"risk": {"max_sector_exposure": 0.3}}})
    assert "12 executed orders measured (40 older without the data)" in out
    assert "alpaca-paper stock entry market: 12 orders, slippage median 2.5 bps, p90 9.0 bps, latency median 0.4 s" in out
    assert "portfolio-factor limits: max_sector_exposure 0.3" in out
