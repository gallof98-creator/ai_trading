"""Health report of the RUNNING platform, read-only.

    docker compose exec api python -m app.scripts.diagnose

Reads the same API the pages use (GET requests only, from inside the container, with a short-lived token for an
existing administrator) and prints what looks wrong first, then the details. It sends no order, changes no setting and
prints no key, password or e-mail address.
"""
from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime, timezone

import httpx
from sqlalchemy import func, select

from ..core.config import get_settings
from ..database.base import Database
from ..database.models import User
from ..security.tokens import TokenService

BASE = "http://localhost:8000"


def _token() -> str:
    settings = get_settings()
    db = Database(settings.database_url)
    with db.session() as s:
        user = s.scalar(select(User).where(User.role == "admin", User.is_active.is_(True)).order_by(User.id))
        if user is None:
            sys.exit("No active administrator found: create one first.")
        return TokenService(settings.jwt_secret, 10).issue(user.id, user.role, user.token_version)


def _age_minutes(iso: str | None) -> float | None:
    if not iso:
        return None
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60


def main() -> None:
    client = httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {_token()}"}, timeout=60)
    problems: list[str] = []
    notes: list[str] = []

    def get(path: str):
        try:
            r = client.get(path)
            if r.status_code >= 400:
                problems.append(f"{path} answered {r.status_code}: {r.text[:200]}")
                return None
            return r.json()
        except httpx.HTTPError as exc:
            problems.append(f"{path} did not answer: {type(exc).__name__}: {exc}")
            return None

    health = get("/health")
    if health and health.get("status") != "ok":
        problems.append(f"health: {health}")

    inst = get("/api/system/instances") or {}
    if inst.get("concurrent"):
        problems.append(f"{len(inst['concurrent'])} copies of the platform writing to this database AT THE SAME TIME: {', '.join(inst['concurrent'])}: "
                        "stop every installation but one (docker ps -a)")
    elif len(inst.get("recent") or []) > 1:
        notes.append("platform restarted recently: " + ", ".join(f"{i['instance']} (last seen {i['seen'][:16]})" for i in inst["recent"]))

    settings = get("/api/settings") or {}
    risk_cfg = settings.get("risk", {})
    ap_cfg = settings.get("autopilot", {})
    notes.append(f"mode {settings.get('trading_mode')}, risk per trade {risk_cfg.get('risk_per_trade')}, per instrument {risk_cfg.get('max_exposure_per_asset')}, "
                 f"max positions {risk_cfg.get('max_concurrent_positions')}, timeframes {ap_cfg.get('timeframes')}, short {ap_cfg.get('allow_short')}, "
                 f"exploration {ap_cfg.get('exploration')}, candidates {ap_cfg.get('paper_candidates')}, crypto profile {settings.get('crypto_profile', {}).get('enabled')}, "
                 f"crypto cap {risk_cfg.get('crypto_factor_cap')}")

    # ---- autopilot
    ap = get("/api/quant/autopilot") or {}
    if ap:
        if not ap.get("enabled"):
            problems.append("Autopilot is OFF")
        cur = ap.get("current")
        if cur and cur.get("minutes", 0) > 60:
            problems.append(f"Autopilot stuck? step '{cur['step']}' running for {cur['minutes']} min ({cur.get('detail')})")
        age = _age_minutes(ap.get("last_cycle"))
        cycle = (ap.get("settings") or {}).get("cycle_minutes", 15)
        if ap.get("enabled") and age is not None and age > 3 * cycle + 60 and not ap.get("running"):
            problems.append(f"last Autopilot cycle {age:.0f} min ago (cycle every {cycle} min)")
        last = ap.get("last_result") or {}
        for step, out in last.items():
            if isinstance(out, dict) and out.get("error"):
                problems.append(f"Autopilot step '{step}' failed: {out['error'][:300]}")
        val = last.get("validation") or {}
        scan = last.get("scan") or {}
        notes.append(f"validation: run {val.get('run')}, running in background {val.get('running_in_background')}, still to do {val.get('remaining')}, "
                     f"failed {val.get('could_not_run')}")
        notes.append(f"scan: validated {scan.get('validated_setups')}, candidates {scan.get('candidate_setups')}, proposed {scan.get('proposed')}, "
                     f"sent {scan.get('sent')}, funnel {scan.get('funnel')}")
        if scan.get("blockers"):
            notes.append("scan blockers: " + "; ".join(f"{n} x {r}" for r, n in scan["blockers"][:6]))
        tradable = scan.get("tradable_setups") or []
        if tradable:
            notes.append("setups that may trade, last outcome: " + ", ".join(f"{k} {v}" for k, v in Counter(t["outcome"] for t in tradable).most_common()))
        warn = [a for a in (ap.get("activity") or []) if a.get("level") != "info"][:15]
        for a in warn:
            notes.append(f"autopilot warning {a.get('ts', '')[:16]} {a.get('step')}: {a.get('text', '')[:200]}")
        if not ap.get("alpaca_key"):
            problems.append("no Alpaca key stored: no data downloads, no live prices")

    # ---- risk
    risk = get("/api/risk") or {}
    st = risk.get("status") or {}
    if st.get("kill_switch"):
        problems.append(f"KILL SWITCH engaged: {st['kill_switch']}")
    for name, b in (st.get("breakers") or {}).items():
        problems.append(f"circuit breaker '{name}' tripped since {b.get('since')}: {b}")
    for c in risk.get("refused_closes") or []:
        (problems if c.get("held_back") else notes).append(
            f"close of {c['instrument_id']} ({c['strategy']}, {c['broker_id']}) refused {c['refusals']} time(s) in a row"
            f"{', now retried only after a pause' if c.get('held_back') else ''}: {c.get('last_reason', '')[:160]}")

    # ---- portfolio and brokers
    ov = get("/api/overview") or {}
    if ov:
        if ov.get("reconciled") is False:
            problems.append("positions do NOT reconcile with the broker: " + "; ".join(ov.get("discrepancies") or [])[:500])
        for b, why in (ov.get("valuation_problems") or {}).items():
            problems.append(f"account {b} cannot be valued: {why}")
        notes.append(f"equity {ov.get('equity')} {ov.get('base_currency')}, open positions {len(ov.get('positions') or [])}, "
                     f"available {ov.get('available_capital')}")
    for b in get("/api/brokers/status") or []:
        if not b.get("connected"):
            problems.append(f"broker {b.get('id')} NOT connected")
        acct = b.get("broker_account") or {}
        if b.get("broker_account_error"):
            problems.append(f"broker {b.get('id')}: {b['broker_account_error'][:200]}")
        if acct.get("stale"):
            problems.append(f"broker {b.get('id')}: figures are stale ({acct.get('error')})")
        if b.get("environment") in ("paper", "live") and acct and not b.get("virtual"):
            problems.append(f"broker {b.get('id')}: NO virtual capital set: positions are sized on the broker's own balance ({acct.get('equity')} {acct.get('currency')})")
        notes.append(f"broker {b.get('id')}: connected {b.get('connected')}, environment {b.get('environment')}, "
                     f"virtual {(b.get('virtual') or {}).get('virtual_capital_base')}, broker equity {acct.get('equity')} {acct.get('currency', '')}")

    # ---- live data
    live = get("/api/live/status") or {}
    for name, p in (live.get("providers") or {}).items():
        if p.get("state") not in ("streaming", "polling"):
            problems.append(f"live feed {name}: {p.get('state')} ({p.get('detail')})")
    fresh = get("/api/live/freshness")
    if isinstance(fresh, dict) and fresh.get("stale"):
        notes.append(f"stale live prices: {len(fresh['stale'])} instruments")

    # ---- orders
    orders = get("/api/orders?limit=500") or []
    by_status = Counter(o.get("status") for o in orders)
    notes.append(f"last {len(orders)} orders: {dict(by_status)}")
    rejected = Counter((o.get("reason") or "").split(" | ")[-1][:120] for o in orders if o.get("status") == "rejected")
    for reason, n in rejected.most_common(6):
        notes.append(f"rejected {n} x {reason}")
    # The same instrument refused again and again is a loop, whatever the reason (see BUG-2026-11-26).
    # With WHEN it last happened and WHY: a refusal that stopped days ago (e.g. before an update) is history, not a live problem.
    # Grouped by instrument, side AND reason: grouping by instrument only joined the newest time of one reason with the
    # most frequent (older) reason of another, and showed a problem that had ended days before (3 December).
    def why_of(o):
        return (o.get("reason") or "").split(" | ")[-1][:110]

    per_instrument = Counter((o.get("instrument_id"), o.get("side"), why_of(o)) for o in orders if o.get("status") == "rejected")
    for (iid, side, _why), n in per_instrument.most_common(12):
        if n < 5:
            continue
        mine = [o for o in orders if o.get("status") == "rejected" and (o.get("instrument_id"), o.get("side"), why_of(o)) == (iid, side, _why)]
        last = max(mine, key=lambda o: o.get("updated_at") or "")
        age = _age_minutes(last.get("updated_at"))
        why = Counter((o.get("reason") or "").split(" | ")[-1][:110] for o in mine).most_common(1)[0][0]
        first = min(mine, key=lambda o: o.get("created_at") or "")
        kind = Counter(f"{(o.get('reason') or '').split(' | ')[0]} {o.get('type')} reduce_only={o.get('reduce_only')} {o.get('strategy')}" for o in mine).most_common(1)[0][0]
        # A risk limit doing its job (maximum positions, exposure) is information, not a defect.
        by_rule = any(w in _why for w in ("maximum of", "exposure", "kill switch", "circuit breaker", "drawdown", "daily loss"))
        text = (f"{side} {iid} rejected {n} times, first {first.get('created_at', '')[:16]}, last {last.get('updated_at', '')[:16]} "
                f"({'%.0f h ago' % (age / 60) if age is not None else 'time unknown'}) [{kind}]: {why}")
        recent = age is not None and age < 24 * 60
        label = "" if recent else "(old, not repeating now) "
        if by_rule:
            label = "(a risk limit at work) " + label
        (problems if recent and not by_rule else notes).append(f"{label}{text}")
    if orders and by_status.get("rejected", 0) > 0.5 * len(orders):
        problems.append(f"{by_status['rejected']} of the last {len(orders)} orders were rejected (reasons below)")
    # A resting stop or target is meant to wait as long as its position lasts: only other orders are "stuck".
    resting = ("stop_loss", "trailing_stop", "take_profit", "take_profit_or_stop")
    old_open = [o for o in orders if o.get("status") in ("submitted", "partially_filled") and (_age_minutes(o.get("updated_at")) or 0) > 24 * 60
                and (o.get("reason") or "").split(" | ")[0] not in resting]
    if old_open:
        problems.append(f"{len(old_open)} orders working for more than a day: " + ", ".join(f"{o['instrument_id']} {o['side']} {o.get('reason', '')[:40]}" for o in old_open[:5]))

    lv = get("/api/analytics/trades?by=evidence_level") or {}
    for r in lv.get("rows", []):
        notes.append(f"  evidence {r.get('evidence_level')}: {r.get('trades')} trades, net {round(r.get('pnl_base') or 0, 2)}, R {r.get('expectancy_r')}")

    dr = get("/api/analytics/drift") or {}
    for r in dr.get("rows", []):
        if r.get("status") == "below":
            problems.append(f"setup below its validation: {r['strategy']} {r['instrument_id']} {r['timeframe']}: {r['live_trades']} live trades "
                            f"average {r['live_mean_r']:.2f} R, validation {r['validation_mean_r']:.2f} R (threshold {r['threshold_r']:.2f})")
    counts = Counter(r.get("status") for r in dr.get("rows", []))
    if counts:
        notes.append("live against validation: " + ", ".join(f"{n} {k}" for k, n in counts.most_common()))

    # ---- notifications
    notes_raw = (get("/api/notifications?limit=200") or {}).get("items", [])
    crit = Counter(n["title"][:90] for n in notes_raw if n.get("severity") == "critical")
    for title, n in crit.most_common(8):
        problems.append(f"critical alert x{n}: {title}")
    warns = Counter(n["title"][:90] for n in notes_raw if n.get("severity") == "warning")
    for title, n in warns.most_common(8):
        notes.append(f"warning x{n}: {title}")

    # ---- trades
    an = get("/api/analytics/trades?by=exit_reason") or {}
    if an:
        t = an.get("total") or {}
        notes.append(f"closed trades {t.get('trades')}, net {t.get('pnl_base')} {an.get('base_currency')}, expectancy R {t.get('expectancy_r')}, "
                     f"manual exits {t.get('manual_close_share')}, without FX {t.get('without_fx')}")
        for r in an.get("rows", []):
            notes.append(f"  exit {r.get('exit_reason')}: {r.get('trades')} trades, net {round(r.get('pnl_base') or 0, 2)}, R {r.get('expectancy_r')}")
        t_all = an.get("total") or {}
        if t_all.get("with_slippage"):
            notes.append(f"exits against their planned level: {t_all['with_slippage']} trades, average {t_all.get('avg_slippage_r')} R, "
                         f"worst {t_all.get('worst_slippage_r')} R")
        for r in an.get("rows", []):
            if r.get("with_slippage"):
                notes.append(f"  slippage at {r.get('exit_reason')}: {r['with_slippage']} trades, average {r.get('avg_slippage_r')} R "
                             f"({r.get('avg_slippage_bps')} bps), worst {r.get('worst_slippage_r')} R")
        # The largest results: a few trades can make a whole group look good (or bad). Check them before trusting an average.
        trades = get("/api/trades?limit=2000") or []
        big = sorted([t for t in trades if t.get("pnl_base") is not None], key=lambda t: abs(t["pnl_base"]), reverse=True)[:8]
        # A trade whose exit is more than 3x or less than 1/3 of its entry is almost always a price error (market data or a
        # wrongly matched broker fill), not a result: listed as a problem with the P&L it carries.
        suspect = [t for t in trades if t.get("entry_price") and t.get("exit_price")
                   and max(t["exit_price"] / t["entry_price"], t["entry_price"] / t["exit_price"]) > 3]
        if suspect:
            carried = sum(t.get("pnl_base") or 0 for t in suspect)
            problems.append(f"{len(suspect)} trade(s) with an implausible price move (x3 or more between entry and exit), carrying {carried:,.2f} of "
                            f"the P&L: check their prices before trusting any total: "
                            + "; ".join(f"{t.get('instrument_id')} {t.get('broker_id')} {t.get('exit_reason')} entry {t.get('entry_price')} "
                                        f"({t.get('entry_ts', '')[:16]}) exit {t.get('exit_price')} ({t.get('exit_ts', '')[:16]})" for t in suspect[:6]))
        for t in big:
            notes.append(f"  largest: {t.get('exit_ts', '')[:16]} {t.get('broker_id')} {t.get('instrument_id')} {t.get('strategy')} {t.get('exit_reason')} "
                         f"evidence {t.get('evidence_level')} qty {t.get('qty')} entry {t.get('entry_price')} exit {t.get('exit_price')} "
                         f"net {round(t['pnl_base'], 2)} R {t.get('r_multiple')}")
        sh = an.get("shadow") or {}
        if sh.get("manual_trades"):
            notes.append(f"shadow exits: {sh.get('status')}; your exits total R {sh.get('actual_total_r')}, system's {sh.get('shadow_total_r')}")

    # ---- execution quality (orders sent from 4 December 2026 on carry their requested price and timings)
    eq = get("/api/analytics/execution-quality?days=30") or {}
    if eq.get("with_requested_price"):
        notes.append(f"execution quality, last 30 days: {eq['with_requested_price']} executed orders measured "
                     f"({eq.get('without_measurement', 0)} older without the data)")
        for g in eq.get("groups", []):
            sl, lat = g.get("slippage_bps") or {}, g.get("latency_s") or {}
            if sl:
                notes.append(f"  {g.get('venue')} {g.get('broker_id')} {g.get('asset_class')} {g.get('kind')} {g.get('type')}: {sl['n']} orders, "
                             f"slippage median {sl['median']:.1f} bps, p90 {sl['p90']:.1f} bps"
                             + (f", latency median {lat['median']:.1f} s, p90 {lat['p90']:.1f} s" if lat else ""))

    # ---- AI research engine (the key is never printed: only whether one is configured)
    ai = get("/api/ai-research/status") or {}
    if ai:
        notes.append(f"AI research: {'on' if ai.get('enabled') else 'off'}, key {'configured' if ai.get('key_configured') else 'missing'}, "
                     f"spent this month {ai.get('spent_this_month_usd')} of {ai.get('monthly_budget_usd')} USD"
                     + (f" ({ai['reason']})" if ai.get("reason") and ai.get("enabled") else ""))

    # ---- portfolio-factor limits (off unless set)
    factors = {k: risk_cfg.get(k) for k in ("max_sector_exposure", "max_beta_exposure", "max_risk_per_strategy") if risk_cfg.get(k) is not None}
    notes.append("portfolio-factor limits: " + (", ".join(f"{k} {v}" for k, v in factors.items()) if factors else "off"))

    print("=" * 80)
    print(f"QUANT AI TRADER health report {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC  (version {(health or {}).get('version')})")
    print("=" * 80)
    print(f"\nPROBLEMS ({len(problems)})" if problems else "\nPROBLEMS: none found")
    for p in problems:
        print(f"  ! {p}")
    print("\nDETAILS")
    for n in notes:
        print(f"  - {n}")


def instrument_detail(instrument_id: str, limit: int = 40) -> None:
    """Everything the books hold about one instrument, read-only from the database: the newest orders with every field
    that tells where an order came from (no key or credential is stored there), and the saved positions."""
    from ..database.models import AppSetting, OrderRow

    db = Database(get_settings().database_url)
    with db.session() as s:
        rows = s.scalars(select(OrderRow).where(OrderRow.instrument_id == instrument_id).order_by(OrderRow.updated_at.desc()).limit(limit)).all()
        state = s.get(AppSetting, "runtime:portfolio")
        max_id = s.scalar(select(func.max(OrderRow.id)).where(OrderRow.id.like("o%")))
        engine = s.get(AppSetting, "runtime:engine")
    print("=" * 80)
    print(f"{instrument_id}: newest {len(rows)} orders (newest first)")
    print("=" * 80)
    for r in rows:
        p = r.payload or {}
        print(f"{r.id} client={p.get('client_order_id')} created={str(p.get('created_at'))[:19]} updated={str(p.get('updated_at'))[:19]} "
              f"{p.get('side')} qty={p.get('qty')} type={p.get('type')} reduce_only={p.get('reduce_only')} status={p.get('status')} "
              f"strategy={p.get('strategy')} broker_order={p.get('broker_order_id')} filled={p.get('filled_qty')} "
              f"db_created={str(r.created_at)[:19]} db_updated={str(r.updated_at)[:19]}")
        print(f"    reason: {p.get('reason')}")
    slices = [x for x in ((state.value or {}).get("slices", []) if state else []) if x[1] == instrument_id]
    print("\nPositions in the books (broker, instrument, strategy, qty, avg price, opened):")
    for x in slices:
        print(f"  {x[0]} {x[2]} qty={x[3]} avg={x[4]} opened={x[5]}")
    if engine:
        print(f"Engine order counter (next id): {(engine.value or {}).get('n')}; highest order id in the database: {max_id}")
    prots = [p for p in ((engine.value or {}).get("protections", []) if engine else []) if p[0][1] == instrument_id]
    print("Protections (key, direction, stop distance, take profit distance, trailing, stop price, stop order, target order, soft):")
    for p in prots:
        print(f"  {p[:9]}")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--instrument":
        instrument_detail(sys.argv[2])
    else:
        main()
