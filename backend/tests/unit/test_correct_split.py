"""Correction of the two SNDK trades a missed 8-for-1 split turned into +35,270 EUR (BUG-2026-12-03f)."""
import pytest

from app.scripts.correct_split import plan

FX = 0.92  # quote -> base factor of both trades (any value: it is read from each trade)


def sndk_trades():
    """The two records as the user's platform stored them (2 December report), with an illustrative stop distance."""
    a_net = 7 * (775.63 - 89.004286)
    b_net = 49 * (775.63 - 89.18)
    return [
        {"instrument_id": "STOCK:SNDK", "direction": -1, "qty": 7.0, "entry_ts": "2026-11-19T17:48:01+00:00", "exit_ts": "2026-11-30T15:16:04+00:00",
         "entry_price": 775.63, "exit_price": 89.004286, "commission": 0.0, "exit_reason": "signal", "pnl_quote": a_net, "pnl_net_quote": a_net,
         "pnl_base": a_net * FX, "initial_stop_distance": 40.0, "correction": None},
        {"instrument_id": "STOCK:SNDK", "direction": 1, "qty": 49.0, "entry_ts": "2026-11-30T15:16:14+00:00", "exit_ts": "2026-12-01T08:19:50+00:00",
         "entry_price": 89.18, "exit_price": 775.63, "commission": 0.0, "exit_reason": "closed_at_broker", "pnl_quote": b_net, "pnl_net_quote": b_net,
         "pnl_base": b_net * FX, "shadow": {"status": "done"}, "correction": None},
        {"instrument_id": "STOCK:OTHER", "direction": 1, "qty": 1.0, "entry_ts": "2026-11-30T15:16:14+00:00", "exit_ts": "2026-12-01T08:19:50+00:00",
         "entry_price": 10.0, "exit_price": 11.0, "commission": 0.0, "exit_reason": "signal", "correction": None},
    ]


def test_the_split_trades_are_recomputed_on_split_adjusted_figures_checked_by_hand():
    corrections, why = plan(sndk_trades(), "STOCK:SNDK", 8)
    assert why == [] and len(corrections) == 2
    a, b = (c["set"] for c in corrections)
    # A: 7 post-split shares short at 775.63 / 8 = 96.95375, covered at 89.004286: 7 x 7.949464 = +55.65 USD
    assert a["entry_price"] == pytest.approx(96.95375) and a["pnl_quote"] == pytest.approx(55.646248, abs=1e-6)
    assert a["pnl_base"] == pytest.approx(55.646248 * FX, abs=1e-6)
    assert a["initial_stop_distance"] == pytest.approx(5.0) and a["r_multiple"] == pytest.approx(55.646248 / 35.0, abs=1e-6)
    # B: the other 49 short shares, netted against the purchase at 89.18: 49 x 7.77375 = +380.92 USD
    assert (b["direction"], b["qty"], b["exit_price"], b["exit_reason"]) == (-1, 49.0, 89.18, "split_netted")
    assert b["pnl_quote"] == pytest.approx(380.91375) and b["entry_ts"] == "2026-11-19T17:48:01+00:00" and b["exit_ts"] == "2026-11-30T15:16:14+00:00"
    assert b["shadow"] is None
    # Together: about +436.56 USD instead of the +35,270 EUR recorded.
    assert a["pnl_quote"] + b["pnl_quote"] == pytest.approx(436.56, abs=0.01)


def test_nothing_is_planned_when_the_trades_do_not_match_the_split_pattern_exactly():
    trades = sndk_trades()
    trades[1]["qty"] = 48.0
    corrections, why = plan(trades, "STOCK:SNDK", 8)
    assert corrections == [] and "closed at the broker" in why[0]
    trades = sndk_trades()
    trades[0]["correction"] = {"note": "done before"}                # already corrected: never twice
    assert plan(trades, "STOCK:SNDK", 8)[0] == []
