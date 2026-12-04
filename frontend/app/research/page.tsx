"use client";
import { useState } from "react";
import { Shell } from "@/components/Shell";
import { Badge, Button, Field, type Json, Msg, Notice, num, Panel, pct, post, Stat, Table, tone, useAction, useApi, when } from "@/components/ui";
import type { User } from "@/services/api";

const KIND: Record<string, "up" | "down" | "warn" | "accent" | "dim"> = {
  research: "dim", experimental: "accent", validated: "up", paper: "warn", approved: "up", rejected: "down", retired: "dim" };
const r2 = (v: number | null | undefined) => (v === null || v === undefined ? "—" : `${v > 0 ? "+" : ""}${v.toFixed(2)}R`);

function Card({ id, user, onChange }: { id: string; user: User; onChange: () => void }) {
  const c = useApi(`/api/lifecycle/experiments/${id}`, 60_000);
  const act = useAction();
  const [reason, setReason] = useState("");
  if (c.error) return <Notice kind="down">{c.error}</Notice>;
  if (!c.data) return <p className="text-sm text-dim">Loading…</p>;
  const e = c.data, live = e.live;
  const move = (to: string) => act.run(() => post(`/api/lifecycle/experiments/${id}/transition`, { to, reason }), `Moved to ${to}.`).then((ok) => ok && (c.reload(), onChange()));
  return (
    <Panel title={e.title} right={<Badge kind={KIND[e.status]}>{e.status.toUpperCase()}</Badge>}>
      <div className="space-y-3 text-sm">
        <p><span className="text-dim">Hypothesis.</span> {e.hypothesis}</p>
        <p className="text-xs text-dim">Strategy {e.strategy ?? "— (not implemented yet)"} · family {e.family ?? "—"} · registered by {e.created_by} on {when(e.created_at)}
          {e.review_due && <> · review due {when(e.review_due)}</>} {e.review_overdue && <Badge kind="warn">REVIEW OVERDUE</Badge>}</p>
        {e.sources.length > 0 && <p className="text-xs text-dim">Sources: {e.sources.join(" · ")}</p>}
        <div className="grid grid-cols-2 gap-3 md:grid-cols-6">
          <Stat label="Setups tested" value={e.setups.total} hint={Object.entries(e.setups.by_status).map(([k, v]) => `${v} ${k}`).join(" · ")} />
          <Stat label="Live trades" value={live?.trades ?? 0} hint="closed by the strategy's own rule" />
          <Stat label="Live expectancy" value={r2(live?.expectancy_r)} cls={tone(live?.expectancy_r)} />
          <Stat label="Win rate" value={live ? (live.insufficient_sample ? "insufficient sample" : pct(live.win_rate, 0)) : "—"} />
          <Stat label="Profit factor" value={live?.profit_factor === null || !live ? "—" : num(live.profit_factor)} />
          <Stat label="Max drawdown" value={r2(live?.max_drawdown_r)} />
        </div>
        <Table max="max-h-60" empty="No validation of this strategy yet." head={["Instrument", "Timeframe", "Validation", "Unseen return", "Unseen trades", "Unseen R/trade", "Profitable periods"]}
          rows={e.setups.rows.map((v: Json) => [v.instrument_id, v.timeframe, <Badge key="s" kind={v.status === "validated" ? "up" : v.status === "candidate" ? "warn" : "dim"}>{v.status}</Badge>,
            pct(v.oos_return, 1), v.oos_trades ?? "—", r2(v.oos_mean_r), v.profitable_folds ?? "—"])} />
        {e.drift.length > 0 && <p className="text-xs text-dim">Live against validation: {e.drift.map((d: Json) => `${d.instrument_id} ${d.timeframe} ${d.status}`).join(" · ")}</p>}
        <div>
          <h3 className="mb-1 text-xs text-dim">History (every step, who and why)</h3>
          <ul className="space-y-0.5 text-xs">{e.history.map((h: Json, i: number) => <li key={i}>{when(h.ts)} · {h.from ?? "—"} → <b>{h.to}</b> · {h.by}{h.reason ? ` · ${h.reason}` : ""}
            {h.evidence && Object.keys(h.evidence).length > 0 && <span className="text-dim"> · {JSON.stringify(h.evidence)}</span>}</li>)}</ul>
        </div>
        {user.role !== "viewer" && e.allowed_next.length > 0 && (
          <div className="flex flex-wrap items-end gap-2 border-t border-line pt-3">
            <Field label="Reason (required to reject or retire)"><input className="w-80" value={reason} onChange={(ev) => setReason(ev.target.value)} /></Field>
            {e.allowed_next.map((to: string) => <Button key={to} kind={to === "rejected" || to === "retired" ? "ghost" : "primary"} disabled={act.busy || (to === "approved" && user.role !== "admin")}
              title={to === "approved" ? "administrators only; needs enough paper trades, a positive average R and no setup below its validation" : undefined}
              onClick={() => move(to)}>{`→ ${to}`}</Button>)}
            <Msg msg={act.msg} />
          </div>)}
      </div>
    </Panel>
  );
}

function NewExperiment({ onDone }: { onDone: () => void }) {
  const act = useAction();
  const [f, setF] = useState({ title: "", hypothesis: "", strategy: "", sources: "", timeframes: "" });
  const set = (k: string, v: string) => setF({ ...f, [k]: v });
  const submit = () => act.run(() => post("/api/lifecycle/experiments", {
    title: f.title, hypothesis: f.hypothesis, strategy: f.strategy || null, sources: f.sources.split("\n").map((s) => s.trim()).filter(Boolean),
    spec: f.timeframes ? { timeframes: f.timeframes.split(",").map((s) => s.trim()).filter(Boolean) } : {} }), "Registered as research.").then((ok) => ok && onDone());
  return (
    <Panel title="Register a hypothesis">
      <div className="grid gap-2 text-sm md:grid-cols-2">
        <Field label="Title"><input className="w-full" value={f.title} onChange={(e) => set("title", e.target.value)} /></Field>
        <Field label="Strategy that implements it (optional, needed for experimental)"><input className="w-full" value={f.strategy} onChange={(e) => set("strategy", e.target.value)} /></Field>
        <Field label="Hypothesis: what is expected, and why" className="md:col-span-2"><textarea className="w-full" rows={3} value={f.hypothesis} onChange={(e) => set("hypothesis", e.target.value)} /></Field>
        <Field label="Sources (one per line: paper, link, observation)"><textarea className="w-full" rows={2} value={f.sources} onChange={(e) => set("sources", e.target.value)} /></Field>
        <Field label="Timeframes (comma separated, optional)"><input className="w-full" value={f.timeframes} onChange={(e) => set("timeframes", e.target.value)} /></Field>
      </div>
      <div className="mt-2 flex items-center gap-3"><Button disabled={act.busy || !f.title || !f.hypothesis} onClick={submit}>Register</Button><Msg msg={act.msg} /></div>
    </Panel>
  );
}

function Research({ user }: { user: User }) {
  const d = useApi("/api/lifecycle/experiments", 60_000);
  const [open, setOpen] = useState<string | null>(null);
  const [filter, setFilter] = useState("");
  if (d.error) return <Notice kind="down">{d.error}</Notice>;
  if (!d.data) return <p className="text-sm text-dim">Loading…</p>;
  const rows = d.data.experiments.filter((e: Json) => !filter || e.status === filter);
  return (
    <div className="space-y-4">
      <p className="text-sm text-dim">Every strategy is an experiment: research → experimental → validated (only with a validated setup) → paper → approved (an administrator,
        with enough paper trades, a positive average R and no setup below its validation); rejected or retired with a reason. Failed experiments stay in the register.</p>
      <div className="flex flex-wrap gap-2 text-sm">
        <button className={!filter ? "text-ink" : "text-dim"} onClick={() => setFilter("")}>all ({d.data.experiments.length})</button>
        {d.data.states.map((s: string) => <button key={s} className={filter === s ? "text-ink" : "text-dim"} onClick={() => setFilter(s)}><Badge kind={KIND[s]}>{s} {d.data.by_status[s] ?? 0}</Badge></button>)}
      </div>
      <Panel title="Experiments">
        <Table max="max-h-[28rem]" head={["Title", "Strategy", "Status", "Updated", ""]}
          rows={rows.map((e: Json) => [e.title, e.strategy ?? "—", <Badge key="s" kind={KIND[e.status]}>{e.status}</Badge>, when(e.updated_at),
            <button key="o" className="text-accent" onClick={() => setOpen(open === e.id ? null : e.id)}>{open === e.id ? "close" : "card"}</button>])} />
      </Panel>
      {open && <Card id={open} user={user} onChange={d.reload} />}
      {user.role !== "viewer" && <NewExperiment onDone={d.reload} />}
    </div>
  );
}

export default function Page() {
  return <Shell>{(user) => <Research user={user} />}</Shell>;
}
