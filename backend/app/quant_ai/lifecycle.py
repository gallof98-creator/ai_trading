"""Strategy lifecycle: every strategy is an experiment that moves through explicit states, on evidence.

    research      a hypothesis from research, data or observation          -> experimental (formalised: a strategy implements it)
    experimental  code and first tests                                    -> validated (automatic, only with a validated setup)
    validated     passed the statistical validation and robustness checks -> paper (a person's decision)
    paper         followed on paper accounts, on real market prices       -> approved (an administrator, with enough paper
                                                                             trades, a positive average R and no setup below
                                                                             its validation)
    approved      admitted to the operating portfolio, with its risk limits -> retired
    rejected / retired  archived with the reason (reopened only as a new research hypothesis)

Nothing here trades, changes a risk limit or the trading mode. Every change of state is kept in the experiment's history
and in the audit trail; failed experiments stay in the register so that nothing is tested twice or chosen after the fact.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database.models import Experiment

STATES = ("research", "experimental", "validated", "paper", "approved", "rejected", "retired")
ALLOWED = {
    "research": {"experimental", "rejected"},
    "experimental": {"validated", "rejected"},
    "validated": {"paper", "rejected"},
    "paper": {"approved", "rejected"},
    "approved": {"retired"},
    "rejected": {"research"},
    "retired": {"research"},
}
NEEDS_REASON = {"rejected", "retired"}
ADMIN_ONLY = {"approved"}
OWN_RULE_EXITS = ("stop_loss", "take_profit", "take_profit_or_stop", "trailing_stop", "signal", "partial_take_profit")


class LifecycleError(ValueError):
    """A transition that is not allowed, or whose conditions are not met (the reason says which)."""


def to_dict(e: Experiment) -> dict:
    return {"id": e.id, "title": e.title, "strategy": e.strategy, "family": e.family, "hypothesis": e.hypothesis, "sources": e.sources or [],
            "spec": e.spec or {}, "status": e.status, "created_by": e.created_by, "created_at": e.created_at.isoformat() if e.created_at else None,
            "updated_at": e.updated_at.isoformat() if e.updated_at else None, "review_due": e.review_due.isoformat() if e.review_due else None,
            "history": e.history or [], "notes": e.notes or ""}


def create(session: Session, title: str, hypothesis: str, actor: str, now: datetime, strategy: str | None = None, family: str | None = None,
           sources: list | None = None, spec: dict | None = None, status: str = "research") -> Experiment:
    if status not in ("research", "experimental"):
        raise LifecycleError("an experiment starts as research (or experimental for code that already exists)")
    if not title.strip() or not hypothesis.strip():
        raise LifecycleError("a title and a hypothesis are required: what is expected, and why")
    e = Experiment(id=f"exp-{uuid.uuid4().hex[:10]}", title=title.strip()[:200], hypothesis=hypothesis.strip(), strategy=strategy, family=family,
                   sources=list(sources or []), spec=dict(spec or {}), status=status, created_by=actor, created_at=now, updated_at=now,
                   history=[{"ts": now.isoformat(), "from": None, "to": status, "by": actor, "reason": "registered"}], notes="")
    if status == "experimental":
        _check_formalised(e)
    session.add(e)
    return e


def _check_formalised(e: Experiment) -> None:
    from ..strategies.registry import UnknownStrategyError, get_strategy_class

    if not e.strategy:
        raise LifecycleError("experimental needs the registered strategy that implements the hypothesis (`strategy`)")
    try:
        get_strategy_class(e.strategy)
    except UnknownStrategyError:
        raise LifecycleError(f"no registered strategy named {e.strategy!r}") from None


def setups(e: Experiment, validations: list[dict]) -> list[dict]:
    """The latest validation of each setup of this experiment: its strategy, on the instruments and timeframes of its
    spec (all of them when the spec names none)."""
    instruments, timeframes = set((e.spec or {}).get("instruments") or []), set((e.spec or {}).get("timeframes") or [])
    return [v for v in validations if v.get("strategy") == e.strategy and (not instruments or v.get("instrument_id") in instruments)
            and (not timeframes or v.get("timeframe") in timeframes)]


def live_trades(e: Experiment, trades: list[dict]) -> list[dict]:
    """Trades the strategy closed by its own rule (manual exits, crosses, dust and corrections say nothing about it)."""
    instruments = set((e.spec or {}).get("instruments") or [])
    return [t for t in trades if t.get("strategy") == e.strategy and t.get("exit_reason") in OWN_RULE_EXITS
            and (not instruments or t.get("instrument_id") in instruments)]


def gate(e: Experiment, to: str, validations: list[dict], trades: list[dict], drift_rows: list[dict], min_paper_trades: int) -> dict:
    """The evidence a transition rests on; raises LifecycleError when its conditions are not met."""
    if to == "experimental":
        _check_formalised(e)
        return {}
    if to == "validated":
        passed = [f"{v['instrument_id']} {v['timeframe']}" for v in setups(e, validations) if v.get("status") == "validated"]
        if not passed:
            raise LifecycleError("no setup of this strategy passed the validation (status 'validated'); candidates are not enough")
        return {"validated_setups": passed}
    if to == "approved":
        mine = [t for t in live_trades(e, trades) if t.get("r_multiple") is not None]
        if len(mine) < min_paper_trades:
            raise LifecycleError(f"{len(mine)} live trades with a known R; at least {min_paper_trades} are needed on paper first")
        mean_r = sum(t["r_multiple"] for t in mine) / len(mine)
        if mean_r <= 0:
            raise LifecycleError(f"average R on paper is {mean_r:+.2f}: not approved")
        below = [f"{r['instrument_id']} {r['timeframe']}" for r in drift_rows if r.get("strategy") == e.strategy and r.get("status") == "below"]
        if below:
            raise LifecycleError("live results below what the validation explains on: " + ", ".join(below))
        return {"paper_trades": len(mine), "paper_mean_r": mean_r}
    return {}


def transition(session: Session, exp_id: str, to: str, actor: str, is_admin: bool, reason: str, now: datetime, evidence_source,
               review_days: int, min_paper_trades: int) -> Experiment:
    """Move an experiment to `to`. `evidence_source()` returns (validations, trades, drift rows), read only when needed."""
    e = session.get(Experiment, exp_id)
    if e is None:
        raise LifecycleError(f"no experiment {exp_id}")
    if to not in STATES or to not in ALLOWED[e.status]:
        raise LifecycleError(f"{e.status} -> {to} is not an allowed transition (from {e.status}: {', '.join(sorted(ALLOWED[e.status])) or 'none'})")
    if to in ADMIN_ONLY and not is_admin:
        raise LifecycleError("only an administrator approves a strategy")
    if to in NEEDS_REASON and not reason.strip():
        raise LifecycleError(f"{to} needs a reason, kept with the experiment")
    validations, trades, drift_rows = evidence_source() if to in ("validated", "approved") else ([], [], [])
    evidence = gate(e, to, validations, trades, drift_rows, min_paper_trades)
    e.history = [*(e.history or []), {"ts": now.isoformat(), "from": e.status, "to": to, "by": actor, "reason": reason.strip(), "evidence": evidence}]
    e.status = to
    e.updated_at = now
    e.review_due = now + timedelta(days=review_days) if to in ("paper", "approved") else None
    return e


def ensure_builtin(session: Session, now: datetime) -> list[str]:
    """Every registered strategy has an experiment (created as experimental: the code exists, the hypothesis is its
    description). Returns the strategies registered now."""
    from ..strategies.registry import list_strategies

    have = {s for (s,) in session.execute(select(Experiment.strategy).where(Experiment.strategy.is_not(None)))}
    added = []
    for spec in list_strategies():
        name = spec["name"]
        if name in have:
            continue
        create(session, name.replace("_", " "), spec.get("description") or f"built-in strategy {name}", "system", now, strategy=name,
               family=spec.get("category"), sources=["built-in strategy library (registered before the lifecycle existed)"], status="experimental")
        added.append(name)
    return added


def promote_on_evidence(session: Session, validations: list[dict], now: datetime) -> list[str]:
    """experimental -> validated where the evidence exists (the only automatic step; every other one is a person's)."""
    moved = []
    for e in session.scalars(select(Experiment).where(Experiment.status == "experimental")):
        try:
            evidence = gate(e, "validated", validations, [], [], 0)
        except LifecycleError:
            continue
        e.history = [*(e.history or []), {"ts": now.isoformat(), "from": e.status, "to": "validated", "by": "system",
                                          "reason": "a setup passed the validation", "evidence": evidence}]
        e.status, e.updated_at = "validated", now
        moved.append(e.id)
    return moved


def card(e: Experiment, validations: list[dict], trades: list[dict], drift_rows: list[dict], metrics, min_sample: int, now: datetime) -> dict:
    """The strategy card of the integration plan (section 4): identity, hypothesis and sources; setups and their
    out-of-sample results; live results (trades, win rate, profit factor, expectancy, drawdown); live against validation;
    status, review date and the full history."""
    mine = setups(e, validations)
    levels: dict[str, int] = {}
    for v in mine:
        levels[v.get("status") or "?"] = levels.get(v.get("status") or "?", 0) + 1
    rows = [{"instrument_id": v.get("instrument_id"), "timeframe": v.get("timeframe"), "status": v.get("status"), "tested_at": v.get("tested_at"),
             "oos_return": (v.get("out_of_sample") or {}).get("total_return"), "oos_trades": (v.get("out_of_sample") or {}).get("number_of_trades"),
             "oos_mean_r": (v.get("out_of_sample_r") or {}).get("mean"), "profitable_folds": v.get("profitable_folds")}
            for v in sorted(mine, key=lambda v: ({"validated": 0, "candidate": 1}.get(v.get("status"), 2), str(v.get("instrument_id"))))]
    live = live_trades(e, trades)
    return {**to_dict(e), "setups": {"total": len(mine), "by_status": levels, "rows": rows[:100]},
            "live": metrics(live, min_sample) if live else None,
            "drift": [r for r in drift_rows if r.get("strategy") == e.strategy],
            "review_overdue": bool(e.review_due and e.review_due.replace(tzinfo=e.review_due.tzinfo or now.tzinfo) < now),
            "allowed_next": sorted(ALLOWED[e.status])}
