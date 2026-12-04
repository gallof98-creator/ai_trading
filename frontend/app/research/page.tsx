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

const TESTABLE: Record<string, "up" | "warn" | "down" | "dim"> = { testable_now: "up", needs_new_strategy: "warn", needs_new_data: "warn", not_testable: "down" };

function readFile(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",", 2)[1] ?? "");
    r.onerror = () => reject(new Error("the file could not be read"));
    r.readAsDataURL(file);
  });
}

function Hypothesis({ src, h, user, onChange }: { src: string; h: Json; user: User; onChange: () => void }) {
  const act = useAction();
  const [instruments, setInstruments] = useState("");
  const register = () => act.run(() => post(`/api/ai-research/sources/${src}/hypotheses/${h.index}/register`), "Registered as a research experiment.").then((ok) => ok && onChange());
  const validate = () => act.run(() => post(`/api/ai-research/sources/${src}/hypotheses/${h.index}/validate`,
    { instruments: instruments.split(",").map((x) => x.trim()).filter(Boolean) }), "Validation started on stored data; results appear on the experiment's card.");
  return (
    <div className="space-y-1 rounded border border-line p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2"><b>{h.title}</b><Badge kind={TESTABLE[h.testability] ?? "dim"}>{h.testability}</Badge>
        {h.testable_on_platform ? <Badge kind="up">testable here: {h.closest_strategy} ({h.fit})</Badge> : <Badge kind="dim">not testable with a registered strategy</Badge>}
        {h.experiment_id && <Badge kind="accent">experiment {h.experiment_id}</Badge>}</div>
      <p>{h.hypothesis}</p>
      <p className="text-xs text-dim">Mechanism: {h.mechanism}</p>
      <p className="text-xs text-dim">Evidence in the source: {h.evidence_in_source} · reported: {h.reported_effect}</p>
      <p className="text-xs text-dim">Entry: {h.entry_rules.join("; ")} · Exit: {h.exit_rules.join("; ")} · {h.asset_classes.join(", ")} · {h.timeframes.join(", ") || "no supported timeframe"}</p>
      {h.closest_strategy && <p className="text-xs text-dim">Parameters: {JSON.stringify(h.params)}</p>}
      {h.missing_data.length > 0 && <p className="text-xs text-warn">Missing data: {h.missing_data.join(", ")}</p>}
      {h.new_code_needed && <p className="text-xs text-dim">To build: {h.new_code_needed}</p>}
      <p className="text-xs text-dim">Biases and risks: {h.biases_and_risks.join("; ")}</p>
      {h.platform_notes.length > 0 && <p className="text-xs text-warn">Platform checks: {h.platform_notes.join("; ")}</p>}
      {user.role !== "viewer" && <div className="flex flex-wrap items-end gap-2 pt-1">
        {!h.experiment_id && <Button disabled={act.busy} onClick={register}>Register as research</Button>}
        {h.experiment_id && h.testable_on_platform && <>
          <Field label="Validate on instruments (ids, comma separated)"><input className="w-80" placeholder="STOCK:AAPL, STOCK:MSFT" value={instruments} onChange={(e) => setInstruments(e.target.value)} /></Field>
          <Button disabled={act.busy || !instruments} onClick={validate}>Validate on stored data</Button></>}
        <Msg msg={act.msg} />
      </div>}
    </div>
  );
}

function Source({ id, user, onChange }: { id: string; user: User; onChange: () => void }) {
  const d = useApi(`/api/ai-research/sources/${id}`, 15_000);
  const act = useAction();
  if (d.error) return <Notice kind="down">{d.error}</Notice>;
  if (!d.data) return <p className="text-sm text-dim">Loading…</p>;
  const s = d.data;
  const analyze = () => act.run(() => post(`/api/ai-research/sources/${id}/analyze`), "Reading started; it takes a few minutes.").then((ok) => ok && (d.reload(), onChange()));
  return (
    <Panel title={s.title} right={<Badge kind={s.status === "analyzed" ? "up" : s.status === "error" ? "down" : "dim"}>{s.status}</Badge>}>
      <div className="space-y-3 text-sm">
        <p className="text-xs text-dim">{s.kind}{s.filename ? ` · ${s.filename}` : ""}{s.url ? ` · ${s.url} (not fetched)` : ""} · added by {s.created_by} on {when(s.created_at)}</p>
        {s.error && <Notice kind="down">{s.error}</Notice>}
        {s.summary && <p><span className="text-dim">Summary.</span> {s.summary}</p>}
        {s.key_claims.length > 0 && <ul className="list-disc pl-5 text-xs">{s.key_claims.map((c: Json, i: number) => <li key={i}>{c.claim} <span className="text-dim">({c.where || "?"}, {c.evidence})</span></li>)}</ul>}
        {s.caveats.length > 0 && <p className="text-xs text-dim">Caveats: {s.caveats.join("; ")}</p>}
        {s.hypotheses.map((h: Json) => <Hypothesis key={h.index} src={id} h={h} user={user} onChange={() => { d.reload(); onChange(); }} />)}
        {s.analyses.length > 0 && <p className="text-xs text-dim">Readings: {s.analyses.map((a: Json) => `${when(a.ts)} ${a.model} ${a.outcome} ${num(a.cost_usd, 3)} USD`).join(" · ")}</p>}
        {user.role !== "viewer" && <div className="flex items-center gap-2"><Button disabled={act.busy || s.status === "analyzing"} onClick={analyze}>
          {s.analyses.length ? "Read again with AI" : "Read with AI"}</Button><Msg msg={act.msg} /></div>}
      </div>
    </Panel>
  );
}

function AiResearch({ user }: { user: User }) {
  const st = useApi("/api/ai-research/status", 30_000);
  const list = useApi("/api/ai-research/sources", 30_000);
  const act = useAction();
  const [open, setOpen] = useState<string | null>(null);
  const [f, setF] = useState<{ title: string; kind: string; text: string; url: string; file: File | null }>({ title: "", kind: "pdf", text: "", url: "", file: null });
  const add = () => act.run(async () => {
    const body: Json = { title: f.title, kind: f.kind, text: f.text, url: f.url || null };
    if (f.kind === "pdf") { if (!f.file) throw new Error("choose a PDF"); body.pdf_base64 = await readFile(f.file); body.filename = f.file.name; }
    const r = await post("/api/ai-research/sources", body);
    setOpen(r.id);
  }, "Added to the archive.").then((ok) => ok && (list.reload(), setF({ title: "", kind: "pdf", text: "", url: "", file: null })));
  const s = st.data;
  return (
    <div className="space-y-4">
      <Panel title="AI research" right={s && <Badge kind={s.ready ? "up" : "dim"}>{s.ready ? "READY" : "OFF"}</Badge>}>
        <div className="space-y-2 text-sm">
          <p className="text-dim">Upload a paper or paste a text: the AI ({s?.model ?? "…"}) reads it into testable hypotheses, maps them onto the registered strategies and names
            the biases. It never trades, never promotes anything and never runs code: a hypothesis becomes a research experiment, and only the platform's validation moves it on.
            Links are kept as references and never fetched.</p>
          {s && <p className="text-xs text-dim">This month: {num(s.spent_this_month_usd, 2)} of {num(s.monthly_budget_usd, 2)} USD · key {s.key_configured ? "configured" : "missing"}
            {s.reason ? ` · ${s.reason}` : ""}</p>}
          {user.role !== "viewer" && <div className="grid gap-2 md:grid-cols-2">
            <Field label="Title"><input className="w-full" value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} /></Field>
            <Field label="Kind"><select value={f.kind} onChange={(e) => setF({ ...f, kind: e.target.value })}>
              <option value="pdf">PDF (paper, report)</option><option value="text">Text (pasted)</option><option value="link">Link (reference only, with your notes)</option></select></Field>
            {f.kind === "pdf" && <Field label="PDF file"><input type="file" accept="application/pdf" onChange={(e) => setF({ ...f, file: e.target.files?.[0] ?? null })} /></Field>}
            {f.kind === "link" && <Field label="URL"><input className="w-full" value={f.url} onChange={(e) => setF({ ...f, url: e.target.value })} /></Field>}
            {f.kind !== "pdf" && <Field label={f.kind === "text" ? "Text" : "Your notes on it"} className="md:col-span-2">
              <textarea className="w-full" rows={4} value={f.text} onChange={(e) => setF({ ...f, text: e.target.value })} /></Field>}
            <div className="flex items-center gap-2"><Button disabled={act.busy || f.title.length < 3} onClick={add}>Add to archive</Button><Msg msg={act.msg} /></div>
          </div>}
          <Table max="max-h-60" empty="No source yet." head={["Title", "Kind", "Status", "Hypotheses", "Added", ""]}
            rows={(list.data?.sources ?? []).map((x: Json) => [x.title, x.kind, x.status, x.hypotheses.length, when(x.created_at),
              <button key="o" className="text-accent" onClick={() => setOpen(open === x.id ? null : x.id)}>{open === x.id ? "close" : "open"}</button>])} />
        </div>
      </Panel>
      {open && <Source id={open} user={user} onChange={list.reload} />}
    </div>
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
      <AiResearch user={user} />
    </div>
  );
}

export default function Page() {
  return <Shell>{(user) => <Research user={user} />}</Shell>;
}
