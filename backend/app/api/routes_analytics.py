"""Trade analytics: performance by asset class x strategy x exit reason, in the base currency and in R; shadow exits."""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ..database.models import User
from ..execution.runtime import TradingRuntime
from ..security.roles import Role
from .deps import get_runtime, require_role

router = APIRouter(prefix="/api/analytics", tags=["trade analytics"])
viewer = require_role(Role.VIEWER)
trader = require_role(Role.TRADER)
GROUPS = {"asset_class", "strategy", "exit_reason", "instrument_id", "broker_id", "timeframe", "evidence_level"}


@router.get("/trades")
def trades(by: str = Query("asset_class,strategy,exit_reason", max_length=200), days: int | None = Query(None, ge=1, le=3650),
           _: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Expectancy, profit factor, average win/loss, drawdown, P&L without the best 3 trades, share of manual exits and cost
    per trade, per group, in the base currency and in R; manual exits against their shadow exits."""
    keys = tuple(k.strip() for k in by.split(",") if k.strip())
    if not keys or any(k not in GROUPS for k in keys):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"group by any of: {', '.join(sorted(GROUPS))}")
    with rt.lock:
        return rt.analytics.report(keys, since=rt.clock() - timedelta(days=days) if days else None)


@router.get("/drift")
def drift(_: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Each traded setup's live R against its validation's out-of-sample R; flags setups doing worse than chance explains."""
    with rt.lock:
        return rt.analytics.drift()


@router.get("/execution-quality")
def execution_quality(days: int = Query(30, ge=1, le=3650), _: User = Depends(viewer), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Slippage of every executed order against the price it was sent on and the signal's price, and the latency from
    sending to the first execution, by venue, account, asset class, entry or exit, and order type."""
    from sqlalchemy import select

    from ..analytics.execution_quality import report
    from ..database.models import OrderRow

    since = rt.clock() - timedelta(days=days)
    with rt.db.session() as session:
        orders = [p for (p,) in session.execute(select(OrderRow.payload).where(OrderRow.updated_at >= since))]
    return {"days": days, **report(orders)}


admin = require_role(Role.ADMIN)


@router.post("/trades/correct")
def correct_trades(body: dict, user: User = Depends(admin), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Correct stored closed trades (administrators only; audited; the original record is kept on each trade). Body:
    {"corrections": [{"match": {...}, "set": {...}}], "note": "...", "apply": false}. Without "apply": true only the
    preview is returned. Trading, positions and the account are not touched."""
    from ..monitoring.audit import record as audit_record

    note = str(body.get("note") or "").strip()
    if not note or not isinstance(body.get("corrections"), list) or not body["corrections"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "a note and at least one correction are required")
    with rt.lock:
        try:
            out = rt.analytics.correct(body["corrections"], note, user.email, bool(body.get("apply")))
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    if out["applied"]:
        with rt.db.session() as session:
            audit_record(session, user.email, "trades.corrected", note=note, trades=len(out["trades"]))
    return out


@router.post("/refresh")
def refresh(_: User = Depends(trader), rt: TradingRuntime = Depends(get_runtime)) -> dict:
    """Fill in what older trades lack (base P&L, initial risk, shadows) and follow the open shadow exits on the stored prices."""
    with rt.lock:
        out = {"backfill": rt.analytics.backfill(), "shadows": rt.analytics.update_shadows()}
        rt.persist()
    return out
