"""AI research engine: sources archive, AI reading into hypotheses, registration as research experiments and validation
on stored data. Reading is open to viewers; adding, analysing, registering and validating to traders. Nothing here trades."""
from __future__ import annotations

import base64
import binascii
import logging
import threading

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..database.models import Experiment, ResearchSource, User
from ..execution.runtime import TradingRuntime
from ..monitoring import audit
from ..quant_ai import research_engine as engine
from ..security.roles import Role
from .deps import get_runtime, require_role

router = APIRouter(prefix="/api/ai-research", tags=["AI research"])
viewer = require_role(Role.VIEWER)
trader = require_role(Role.TRADER)
log = logging.getLogger(__name__)


class NewSource(BaseModel):
    title: str = Field(..., min_length=3, max_length=300)
    kind: str = Field(..., pattern="^(pdf|text|link)$")
    pdf_base64: str | None = Field(None, max_length=50_000_000)
    filename: str | None = Field(None, max_length=300)
    text: str = Field("", max_length=400_000)
    url: str | None = Field(None, max_length=2000)


class Validate(BaseModel):
    instruments: list[str] = Field(..., min_length=1, max_length=50)
    timeframes: list[str] | None = Field(None, max_length=10)


def _cfg(rt: TradingRuntime):
    return rt.user_settings.research_ai


def _has_key(rt: TradingRuntime) -> bool:
    return bool(rt.settings.anthropic_api_key)


def _client(rt: TradingRuntime):
    """The Anthropic client; replaced in tests. The key comes only from the environment."""
    factory = getattr(rt, "research_client_factory", None)
    if factory is not None:
        return factory()
    import anthropic

    return anthropic.Anthropic(api_key=rt.settings.anthropic_api_key)


def _background(rt: TradingRuntime, name: str, fn) -> None:
    """Long work (an AI reading takes minutes; a validation too) runs outside the request. Tests run it inline."""
    if getattr(rt, "research_inline", False):
        fn()
    else:
        threading.Thread(target=fn, name=name, daemon=True).start()


@router.get("/status")
def research_status(_: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    with rt.db.session() as session:
        return engine.readiness(session, _cfg(rt), _has_key(rt), rt.clock())


@router.get("/sources")
def sources(_: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    with rt.db.session() as session:
        return {"sources": [engine.to_dict(s) for s in session.scalars(select(ResearchSource).order_by(ResearchSource.created_at.desc()))]}


@router.get("/sources/{source_id}")
def source(source_id: str, _: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    with rt.db.session() as session:
        s = session.get(ResearchSource, source_id)
        if s is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such source")
        return engine.to_dict(s, with_content=True)


@router.post("/sources", status_code=201)
def add(body: NewSource, user: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    pdf = None
    if body.kind == "pdf":
        try:
            pdf = base64.b64decode(body.pdf_base64 or "", validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "the PDF could not be decoded") from None
    with rt.db.session() as session:
        try:
            s = engine.add_source(session, _cfg(rt), body.title, body.kind, user.email, rt.clock(), pdf=pdf, text=body.text, url=body.url,
                                  filename=body.filename)
        except engine.ResearchError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        audit.record(session, user.email, "research.source_added", source=s.id, title=s.title, kind=s.kind)
        session.flush()
        return engine.to_dict(s)


@router.post("/sources/{source_id}/analyze", status_code=202)
def analyze(source_id: str, user: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Starts the AI reading of a source (minutes); the source's status says when it is done."""
    cfg = _cfg(rt)
    with rt.db.session() as session:
        s = session.get(ResearchSource, source_id)
        if s is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such source")
        if s.status == "analyzing":
            raise HTTPException(status.HTTP_409_CONFLICT, "this source is being analysed already")
        ready = engine.readiness(session, cfg, _has_key(rt), rt.clock())
        if not ready["ready"]:
            raise HTTPException(status.HTTP_409_CONFLICT, ready["reason"])
        s.status = "analyzing"
        audit.record(session, user.email, "research.analysis_started", source=s.id, model=cfg.model)

    def run() -> None:
        try:
            with rt.db.session() as session:
                out = engine.analyze(session, _client(rt), cfg, source_id, user.email, rt.clock(), _has_key(rt))
                if out.get("outcome") == "ok" and cfg.auto_register:
                    src = session.get(ResearchSource, source_id)
                    for h in list(src.hypotheses or []):
                        e = engine.register(session, source_id, h["index"], user.email, rt.clock())
                        audit.record(session, user.email, "experiment.registered", experiment=e.id, title=e.title, status=e.status, source=source_id)
                audit.record(session, user.email, "research.analysis_done", source=source_id, outcome=out.get("outcome"),
                             cost_usd=round(out.get("cost_usd") or 0.0, 4))
        except Exception as exc:  # whatever happened, the source must not stay "analyzing" forever
            log.exception("research analysis failed")
            with rt.db.session() as session:
                s = session.get(ResearchSource, source_id)
                if s is not None:
                    s.status, s.error = "error", f"{type(exc).__name__}: {str(exc)[:300]}"

    _background(rt, "research-analysis", run)
    return {"source_id": source_id, "status": "analyzing", "model": cfg.model}


@router.post("/sources/{source_id}/hypotheses/{index}/register", status_code=201)
def register(source_id: str, index: int, user: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    from ..quant_ai import lifecycle

    with rt.db.session() as session:
        try:
            e = engine.register(session, source_id, index, user.email, rt.clock())
        except (engine.ResearchError, lifecycle.LifecycleError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        audit.record(session, user.email, "experiment.registered", experiment=e.id, title=e.title, status=e.status, source=source_id)
        session.flush()
        return lifecycle.to_dict(e)


@router.post("/sources/{source_id}/hypotheses/{index}/validate", status_code=202)
def validate(source_id: str, index: int, body: Validate, user: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Validates a registered, testable hypothesis on stored data: the platform's walk-forward, criteria and stress test,
    on the chosen instruments x timeframes. Results are kept like every validation and appear on the experiment's card."""
    from ..quant_ai import opportunities as opp

    cfg = _cfg(rt)
    with rt.db.session() as session:
        s = session.get(ResearchSource, source_id)
        if s is None or not 0 <= index < len(s.hypotheses or []):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such hypothesis")
        h = s.hypotheses[index]
        if not h.get("experiment_id"):
            raise HTTPException(status.HTTP_409_CONFLICT, "register the hypothesis as an experiment first, so its results are kept with it")
        unknown = [i for i in body.instruments if not _known(rt, i)]
        if unknown:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"unknown instruments: {', '.join(unknown[:10])}")
        try:
            plan = engine.validation_plan(h, body.instruments, body.timeframes, cfg.max_validations_per_hypothesis)
        except engine.ResearchError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
        e = session.get(Experiment, h["experiment_id"])
        spec = dict(e.spec or {})
        spec["instruments"] = sorted({*(spec.get("instruments") or []), *(i for i, _ in plan)})
        spec["timeframes"] = sorted({*(spec.get("timeframes") or []), *(t for _, t in plan)})
        e.spec = spec  # the card's setups are this strategy on these instruments and timeframes
        audit.record(session, user.email, "research.validation_started", experiment=e.id, setups=[f"{i} {t}" for i, t in plan])
    strategy, allow_short = h["closest_strategy"], bool(h.get("allow_short"))

    def run() -> None:
        for iid, tf in plan:
            try:
                with rt.db.session() as session:
                    opp.validate(session, rt, strategy, iid, tf, user.email, allow_short=allow_short)
            except Exception as exc:  # e.g. no stored bars: logged, the next setup still runs
                log.warning("research validation of %s %s %s failed: %s", strategy, iid, tf, exc)

    _background(rt, "research-validation", run)
    return {"experiment_id": h["experiment_id"], "strategy": strategy, "setups": [{"instrument_id": i, "timeframe": t} for i, t in plan]}


def _known(rt: TradingRuntime, instrument_id: str) -> bool:
    try:
        rt.registry.get(instrument_id)
    except KeyError:
        return False
    return True
