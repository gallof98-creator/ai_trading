from app.scripts.trade_study import report, rows_of


def trade(r, reason="stop_loss", hours=0.5, tf="15m", cls="crypto", strategy="macd", **kw):
    return {"r_multiple": r, "exit_reason": reason, "entry_ts": "2026-12-01T10:00:00+00:00",
            "exit_ts": f"2026-12-01T{10 + int(hours):02d}:{int((hours % 1) * 60):02d}:00+00:00", "timeframe": tf, "asset_class": cls,
            "strategy": strategy, "instrument_id": "CRYPTO:DOGE/USD", "initial_stop_distance": 0.0006, "entry_price": 0.06, "commission": 3.0,
            "est_cost_quote": 0.6, "initial_risk_quote": 12.0, "pnl_base": r * 10, "evidence_level": "exploration", **kw}


def test_the_study_measures_how_fast_stops_are_hit_and_what_costs_weigh_in_r():
    trades = [trade(-1.3) for _ in range(8)] + [trade(1.6, "take_profit", hours=3) for _ in range(2)] + [trade(5.0, "closed_at_broker")]
    [row] = rows_of([t for t in trades if t["exit_reason"] != "closed_at_broker"], lambda t: t["timeframe"])
    assert row["trades"] == 10 and row["stop_share"] == 0.8 and row["tp_share"] == 0.2
    assert row["stops_within_1h"] == 1.0 and row["stop_hours_median"] == 0.5
    assert row["stop_distance_pct"] == 1.0 and row["cost_r"] == 0.3 and abs(row["mean_r"] - (-1.3 * 8 + 3.2) / 10) < 1e-12
    text = report(trades)
    assert "10 closed by a strategy's own rule" in text and "15m crypto" in text   # the manual exit is left out
