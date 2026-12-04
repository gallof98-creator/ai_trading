"""Strategy lifecycle and experiment register: research -> experimental -> validated -> paper -> approved (rejected /
retired). Reading is open to viewers; registering and moving experiments to traders; approving to administrators."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..analytics import report
from ..database.models import Experiment, User
from ..execution.runtime import TradingRuntime
from ..monitoring import audit
from ..quant_ai import lifecycle
from ..quant_ai import opportunities as opp
from ..security.roles import Role
from .deps import get_runtime, require_role

router = APIRouter(prefix="/api/lifecycle", tags=["strategy lifecycle"])
viewer = require_role(Role.VIEWER)
trader = require_role(Role.TRADER)


class NewExperiment(BaseModel):
    title: str = Field(..., min_length=3, max_length=200)
    hypothesis: str = Field(..., min_length=10, max_length=20_000)
    strategy: str | None = Field(None, max_length=64)
    family: str | None = Field(None, max_length=32)
    sources: list[str] = Field(default_factory=list, max_length=50)
    spec: dict = Field(default_factory=dict)
    status: str = Field("research", pattern="^(research|experimental)$")


class Transition(BaseModel):
    to: str = Field(..., pattern="^(research|experimental|validated|paper|approved|rejected|retired)$")
    reason: str = Field("", max_length=2000)


def _evidence(rt: TradingRuntime):
    def read():
        with rt.db.session() as session:
            validations = opp.validations(session, rt.clock())
        with rt.lock:
            trades = [t.to_dict() for t in rt.portfolio.trades]
            drift = rt.analytics.drift()["rows"]
        return validations, trades, drift
    return read


@router.get("/experiments")
def experiments(_: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    with rt.db.session() as session:
        rows = [lifecycle.to_dict(e) for e in session.scalars(select(Experiment).order_by(Experiment.updated_at.desc()))]
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"experiments": rows, "by_status": counts, "states": list(lifecycle.STATES)}


@router.get("/experiments/{exp_id}")
def experiment_card(exp_id: str, _: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    validations, trades, drift = _evidence(rt)()
    with rt.db.session() as session:
        e = session.get(Experiment, exp_id)
        if e is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such experiment")
        return lifecycle.card(e, validations, trades, drift, report.metrics, rt.user_settings.analytics.min_sample, rt.clock())


@router.post("/experiments", status_code=201)
def register(body: NewExperiment, user: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    with rt.db.session() as session:
        try:
            e = lifecycle.create(session, body.title, body.hypothesis, user.email, rt.clock(), strategy=body.strategy, family=body.family,
                                 sources=body.sources, spec=body.spec, status=body.status)
        except lifecycle.LifecycleError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        audit.record(session, user.email, "experiment.registered", experiment=e.id, title=e.title, status=e.status)
        session.flush()
        return lifecycle.to_dict(e)


@router.post("/experiments/{exp_id}/transition")
def move(exp_id: str, body: Transition, user: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    cfg = rt.user_settings.lifecycle
    with rt.db.session() as session:
        try:
            e = lifecycle.transition(session, exp_id, body.to, user.email, user.role == Role.ADMIN.value, body.reason, rt.clock(), _evidence(rt),
                                     cfg.review_days, cfg.min_paper_trades)
        except lifecycle.LifecycleError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        audit.record(session, user.email, "experiment.transition", experiment=e.id, to=e.status, reason=body.reason)
        session.flush()
        return lifecycle.to_dict(e)


@router.post("/refresh")
def refresh(_: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Register the strategies that have no experiment yet, and promote experimental ones that have a validated setup."""
    return rt.lifecycle_refresh()
