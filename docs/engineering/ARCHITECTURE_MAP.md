# Architecture map (as of 2026-11-30)

Complements [../architecture.md](../architecture.md), which gives the package list and the design rules. This page gives
the paths an order actually takes and the places where state lives.

## Size

- Backend: about 22,000 lines of Python in `backend/app`, and 560 test cases in `backend/tests`.
- Frontend: about 4,200 lines of TypeScript.
- The two largest modules are `execution/runtime.py` (about 1,700 lines) and `execution/engine.py` (about 1,060 lines).

## Signal → order → exit → P&L

```
bars / live ticks ── market_data (store, live hub, intraday) ──┐
                                                              ▼
strategy (strategies/library) ─► profile transform (strategies/profile) ─► entry filters (quant_ai/filters)
        │ same functions in: backtest (backtesting) · validation (quant_ai/opportunities walk-forward) · live (engine)
        ▼
TradingEngine.on_signal ─► position_size (risk/sizing, per-account equity) ─► RiskEngine.evaluate (scoped state)
        │ portfolio factors (risk/factors: SEC sector, beta) set by runtime.factors_refresh on PortfolioEngine.sectors/betas
        │ lifecycle gate (quant_ai/lifecycle): live only for approved strategies when lifecycle.enforce_for_live
        ▼                                     mode SEMI ─► approvals ─► resolve_approval ─┐
TradingEngine._route ───────────────────────────────────────────────────────────────────┴─► _submit ─► _submit_inner
        _submit_inner = THE CHOKE POINT:
          stamps submitted_at (requested_price/signal_price set in _route and resolve_approval; first_fill_at in _handle_fills)
          idempotency (_client_ids, _acted_on) · whole lots for closes · free reserved shares (Alpaca)
          · broker-holding check for venues without reduce-only · retries with lookup (_adopt, _unconfirmed)
        ▼
BrokerManager.submit ─► BrokerAdapter.validate (lot, min qty, order types, shortability, instrument_reasons) ─► adapter
        ▼
fills: poll_orders / _handle_fills ─► _apply_fill ─► PortfolioEngine.on_fill (slices, ClosedTrade with R, FX, costs)
        ▼                               └─► journal (orders, fills: what the BROKER executed)
protection: _place_protection (stop / OCO at the broker) or soft exits (check_soft_exits on every live price)
        ▼
analytics (analytics/report, shadow exits, analytics/execution_quality) · returns (PortfolioEngine.returns) · health report (scripts/diagnose)
```

## Where state lives

| State | In memory | Persisted |
|---|---|---|
| Positions (slices), trades, equity curve | `PortfolioEngine` | `AppSetting runtime:portfolio` (JSON, last 5,000 trades) |
| Orders, approvals, protections, unconfirmed orders | `TradingEngine` (`_client_ids` keeps 20,000 entries; the saved state keeps the last 1,000 orders plus open ones) | `runtime:engine`; also `orders` and `fills` tables |
| Breakers, kill switch | `RiskEngine` | `runtime:risk` |
| Simulated accounts | `SimulatedBroker` | `paper:<id>` |
| Validations | — | `research` rows (latest per setup, index migration 0008) |

## Reconciliation owners (see ROOT_CAUSE_ANALYSIS RC-2)

| Difference between books and broker | Owner |
|---|---|
| Crypto fee taken in coins (≤1%) | `PortfolioEngine._fee_in_kind` |
| Coins below one lot left after a close | `PortfolioEngine.residual_below_lot`, `_apply_fill` dust merge, `_write_off_dust` |
| Position closed or opened in the broker's app | `TradingEngine.sync_with_broker` (confirmed after 20 s) |
| Shares reserved by resting orders | `TradingEngine._free_reserved` |
| Order answer lost | `_unconfirmed`, `_resolve_unconfirmed`, `_adopt` |

## Concurrency

- There is one `TradingRuntime` per process and one engine lock.
- Broker I/O for the overview is done before taking the lock.
- Validation runs in a process pool (`quant_ai/parallel.run_keyed`) and never touches the engine.

## AI research engine

```
research_sources (PDF / text / link) ─► quant_ai/research_engine.analyze (Claude, structured output, budget)
        ─► check_hypothesis (registered strategy, valid params, supported timeframes)
        ─► register ─► experiments (status research) ─► opportunities.validate on stored data ─► lifecycle card
API: /api/ai-research (routes_ai_research.py). Never trades, promotes or executes generated code.
```

