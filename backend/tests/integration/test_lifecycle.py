"""Strategy lifecycle (integration plan, section 4): research -> experimental -> validated -> paper -> approved, on
evidence, with every step recorded; rejected / retired with a reason."""
from datetime import datetime, timedelta, timezone

import pytest

from app.database.models import Experiment
from app.quant_ai import lifecycle
from app.security.roles import Role
from app.security.users import create_user
from tests.conftest import login

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
TRADER = ("trader@example.com", "trader-password-123")


def validation(status, iid="STOCK:AAPL", tf="1d", strategy="macd"):
    return {"strategy": strategy, "instrument_id": iid, "timeframe": tf, "status": status, "tested_at": NOW.isoformat(),
            "out_of_sample": {"total_return": 0.04, "number_of_trades": 25}, "out_of_sample_r": {"mean": 0.3, "std": 1.0, "trades": 25}}


def trade(r, strategy="macd", reason="take_profit"):
    return {"strategy": strategy, "instrument_id": "STOCK:AAPL", "exit_reason": reason, "r_multiple": r, "exit_ts": NOW.isoformat(),
            "pnl_base": r * 10, "commission": 0.0}


def test_transitions_follow_the_states_and_rest_on_evidence(db):
    with db.session() as s:
        e = lifecycle.create(s, "Breakout above the opening range with high relative volume", "RVOL > 2 and close above VWAP make the "
                             "breakout continue more often than not", "researcher", NOW, sources=["paper: volume and continuation"])
        s.flush()
        eid = e.id

    def move(to, admin=False, reason="", evidence=([], [], [])):
        with db.session() as s:
            return lifecycle.transition(s, eid, to, "trader", admin, reason, NOW, lambda: evidence, 90, 30).status

    with pytest.raises(lifecycle.LifecycleError, match="not an allowed transition"):
        move("paper")                                                  # no skipping states
    with pytest.raises(lifecycle.LifecycleError, match="registered strategy"):
        move("experimental")                                           # a hypothesis needs code before it is experimental
    with db.session() as s:
        s.get(Experiment, eid).strategy = "macd"
    assert move("experimental") == "experimental"
    with pytest.raises(lifecycle.LifecycleError, match="candidates are not enough"):
        move("validated", evidence=([validation("candidate")], [], []))
    assert move("validated", evidence=([validation("validated")], [], [])) == "validated"
    assert move("paper") == "paper"
    with pytest.raises(lifecycle.LifecycleError, match="only an administrator"):
        move("approved")
    with pytest.raises(lifecycle.LifecycleError, match="at least 30"):
        move("approved", admin=True, evidence=([], [trade(1.0)] * 29, []))
    with pytest.raises(lifecycle.LifecycleError, match="average R"):
        move("approved", admin=True, evidence=([], [trade(-0.2)] * 30, []))
    drift_below = [{"strategy": "macd", "instrument_id": "STOCK:AAPL", "timeframe": "1d", "status": "below"}]
    with pytest.raises(lifecycle.LifecycleError, match="below what the validation explains"):
        move("approved", admin=True, evidence=([], [trade(0.4)] * 30, drift_below))
    # Manual exits do not count as the strategy's trades.
    with pytest.raises(lifecycle.LifecycleError, match="at least 30"):
        move("approved", admin=True, evidence=([], [trade(0.4)] * 20 + [trade(5.0, reason="closed_at_broker")] * 10, []))
    assert move("approved", admin=True, evidence=([], [trade(0.4)] * 30, [])) == "approved"
    with pytest.raises(lifecycle.LifecycleError, match="needs a reason"):
        move("retired")
    assert move("retired", reason="edge gone after the regime change") == "retired"
    with db.session() as s:
        e = s.get(Experiment, eid)
        steps = [(h["from"], h["to"]) for h in e.history]
        assert steps == [(None, "research"), ("research", "experimental"), ("experimental", "validated"), ("validated", "paper"),
                         ("paper", "approved"), ("approved", "retired")]
        assert e.history[2]["evidence"] == {"validated_setups": ["STOCK:AAPL 1d"]} and e.history[4]["evidence"]["paper_trades"] == 30
        assert e.review_due is None


def test_existing_strategies_are_registered_and_promoted_only_on_validated_evidence(db):
    with db.session() as s:
        added = lifecycle.ensure_builtin(s, NOW)
        s.flush()
        assert "macd" in added and len(added) >= 17 and lifecycle.ensure_builtin(s, NOW) == []   # once
        moved = lifecycle.promote_on_evidence(s, [validation("validated", strategy="macd"), validation("candidate", strategy="ema_crossover")], NOW)
        s.flush()
        status = {e.strategy: e.status for e in s.query(Experiment)}
    assert len(moved) == 1 and status["macd"] == "validated" and status["ema_crossover"] == "experimental"


def test_the_api_registers_moves_and_shows_the_strategy_card_with_roles_enforced(client, db):
    with db.session() as s:
        create_user(s, *TRADER, Role.TRADER)
    admin, trader, viewer = login(client), login(client, TRADER), login(client, ("viewer@example.com", "viewer-password-123"))
    body = {"title": "MACD on daily stocks", "hypothesis": "Trend persistence on daily bars survives zero-commission costs", "strategy": "macd",
            "sources": ["timeframe study 2026-12-04"], "spec": {"timeframes": ["1d"]}, "status": "experimental"}
    assert client.post("/api/lifecycle/experiments", json=body, headers=viewer).status_code == 403
    r = client.post("/api/lifecycle/experiments", json=body, headers=trader)
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    refused = client.post(f"/api/lifecycle/experiments/{eid}/transition", json={"to": "validated"}, headers=trader)
    assert refused.status_code == 400 and "no setup" in refused.json()["detail"]
    card = client.get(f"/api/lifecycle/experiments/{eid}", headers=viewer).json()
    assert card["status"] == "experimental" and card["allowed_next"] == ["rejected", "validated"] and card["setups"]["total"] == 0
    assert card["history"][0]["by"] == TRADER[0]
    listed = client.get("/api/lifecycle/experiments", headers=viewer).json()
    assert listed["by_status"]["experimental"] >= 1 and "approved" in listed["states"]
    assert client.post(f"/api/lifecycle/experiments/{eid}/transition", json={"to": "rejected", "reason": "x" * 3}, headers=admin).status_code == 200


def test_real_money_entries_can_be_limited_to_approved_strategies_and_paper_is_never_affected(tmp_path, monkeypatch):
    from app.domain.models import Order, Side
    from app.execution import runtime as runtime_module
    from tests.integration.test_semi_auto import make_rt

    rt = make_rt(tmp_path)
    order = Order(broker_id="paper-main", instrument_id="STOCK:AAPL", side=Side.BUY, qty=1, strategy="macd")
    with rt.db.session() as s:
        lifecycle.create(s, "macd", "trend persistence", "t", NOW, strategy="macd", status="experimental")
    assert rt.experiment_status("macd") == "experimental"
    rt.user_settings = rt.user_settings.model_copy(update={"lifecycle": rt.user_settings.lifecycle.model_copy(update={"enforce_for_live": True})})
    assert rt.entry_block(order) is None                                     # paper account: the lifecycle never blocks it
    monkeypatch.setattr(runtime_module, "is_paper_account", lambda adapter: False)   # as if the account were real money
    assert "not approved" in rt.entry_block(order)
    rt.user_settings = rt.user_settings.model_copy(update={"lifecycle": rt.user_settings.lifecycle.model_copy(update={"enforce_for_live": False})})
    assert rt.entry_block(order) is None                                     # off by default: nothing changes
