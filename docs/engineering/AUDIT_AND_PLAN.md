# Technical audit and improvement plan, 30 November 2026

## Scope and method

- **What was read:**
  - the repository structure and all 73 commits;
  - the earlier audit (`docs/audit-2026-11-17.md`) and the crypto exit study;
  - the health report of the running platform (26 November);
  - the order, exit, reconciliation and measurement code paths.
- **What was searched:**
  - every `Order(` constructor;
  - every `except Exception`;
  - clock usage in the engines;
  - stop-fill assumptions in the backtest.
- **Tests:** the full suite was run after the fixes below.
- **Not available:** the user's database and broker account. Statements about the live system come only from the
  health report.

## Verdict: WARNING

| | |
|---|---|
| **Execution safety** | Good, and improving. Idempotency, lost answers, broker-side changes, reserved shares and lot rounding are handled at the choke point and pinned by tests. |
| **Observability** | Weak. That 489 of 500 orders were refused for days was found only because the user ran a manual report. |
| **Measurement** | Incomplete. Trades cannot be split by evidence level or into execution slippage versus strategy loss. So the question "is the platform losing because of bugs or because the strategies have no edge?" cannot yet be answered from data. |
| **Strategy edge** | Not demonstrated (see KNOWN_LIMITATIONS). This is a research finding, not a software defect. |

## Findings

### Verified

1. **The lot rounding of closes was enforced in only one path.** Fixed today; see BUG-2026-11-30. It covers the
   strategy exit, the chart close and rebalance sales.
2. **The 11-26 dust merge wrote the merged quantity to the fill journal**, so the journal disagreed with the broker.
   Fixed today.
3. **Repeated rejections never escalate.** The soft-stop loop retries a refused close every minute forever, with only a
   per-order record.
4. **Closed trades do not record the evidence level** (validated, candidate or exploration). Your current settings have
   exploration ON and candidates ON. An unknown share of the 175 trades are setups that failed or were not proven in
   validation, where negative expectancy is the expected result.
5. **Closed trades do not record the stop level at exit**, so live stop slippage cannot be measured.
6. **Backtest stops fill at the stop level** plus half the spread and 1 bp (`paper_trading/broker.py:230`). Live soft
   stops fill at market after a trigger seen on a polled or streamed price.
7. **Alpaca crypto is registered with a uniform lot and minimum of 0.00001** (`runtime.py:589`, `runtime.py:815`). Alpaca
   publishes per-asset `min_order_size` and `min_trade_increment`, and the adapter does not read them.
8. **`Autopilot._alpaca` and `IntradayService._client` treat any vault error as "no key".** The health report then says
   "no Alpaca key stored" when the key store is broken.
9. **Two oversized modules**: `execution/runtime.py` (about 1,700 lines) and `execution/engine.py` (about 1,060 lines).

### Hypotheses (to be checked with data, not assumed)

- **H1. The −1.31R average of stop-loss exits is mostly costs, not an execution defect.**
  - A clean stop costs −1R plus round-trip costs. The study measured about 0.45R of costs per trade on hourly crypto,
    so −1.31R is plausible with no bug at all.
  - The 11-26 lot bug, which held losing crypto positions past their stop, adds an unknown part.
  - Test: P1-3.
- **H2. Your manual exits beat the system's** (+8.56R against −21.61R on 31 trades), partly because those positions
  were stuck.
  - 31 trades is too few to conclude anything.
  - Re-measure after the fix.
- **H3. Some Alpaca crypto orders are or will be refused** for being below Alpaca's per-asset minimum or off its
  increment.
  - Test: P1-4, against the real asset list.

## Plan

Priorities:
- **P0**: wrong money or unsafe.
- **P1**: blocks trading or prevents knowing whether it works.
- **P2**: quality or performance.
- **P3**: structure.

Each item ends with a regression test and an update of BUG_HISTORY.

### Done today

- Closes in whole lots at the choke point.
- Fill journal equal to the broker's executions.
- Engineering memory (`docs/engineering/`).

### Done 30 November (second change)

P1-1 to P1-5. Details in BUG_HISTORY ("IMPROVEMENT-2026-11-30b"). The next items are P2-1 to P3-1 below.

### Done 2 December (second change)

P2-1, P2-2 and P2-3, plus BUG-2026-12-02d (validation costs), found while doing P2-1. See BUG_HISTORY. The remaining
item is P3-1 (split `runtime.py`).

### Next

| # | Prio | Item | Why | Acceptance |
|---|---|---|---|---|
| P1-1 | P1 | **Rejection-loop detector.** The same position or order intent refused N times (configurable, default 3) gives a critical alert, pauses retries for that slice, and surfaces in the health report and the dashboard. | Would have found BUG-2026-11-26 in minutes, not days (RC-5). | A test with a venue that refuses every close: exactly N attempts, one critical alert, no further sends until reset or condition change. |
| P1-2 | P1 | **Record the evidence level and setup on each trade**, and break down analytics by it. Additive fields; old trades show "unknown". | Separates "exploration loses, as expected" from "validated setups lose" (finding 4). | Analytics rows by evidence level; dashboard unchanged where fields are missing. |
| P1-3 | P1 | **Record the planned exit level on each trade.** Report execution slippage in R per exit reason (stop, target), and expected versus realised costs. | Tests H1; quantifies the backtest/live gap (finding 6). | `slippage_r` on new trades; an analytics column; a hand-calculated test. |
| P1-4 | P1 | **Read Alpaca's per-asset `min_order_size` and `min_trade_increment`** into the instrument (lot and min qty). Closes below the minimum follow the dust rule. | H3; Alpaca's own rules belong in the fake first (RC-3). | `FakeAlpaca` refuses below the minimum; entries are sized to the increment; closes never loop. |
| P1-5 | P1 | **Health report additions.** Repeated rejections grouped per instrument; positions whose stop is breached but still open; vault errors reported as vault errors (finding 8). | Observability. | Diagnose output covered by its test. |
| P2-1 | P2 | **Backtest stop-fill realism.** Optional configuration: fill soft stops at the next price after the trigger plus the measured slippage from P1-3. Off by default. | Validation should reflect how stops really fill at Alpaca crypto. | Walk-forward equality test unchanged when off; a documented difference when on. |
| P2-2 | P2 | **Static checks in the suite:** ruff (F, B, S110, S112, E722) and a type-check pass on `execution`, `risk` and `portfolio`. | Catch silent exception swallowing and late-binding bugs automatically. | A CI-style test that runs ruff; zero findings. |
| P2-3 | P2 | **Live-versus-validation drift monitor** (only after P1-2 and P1-3 give clean data). Flag setups whose live R falls below the lower bound of their out-of-sample R. Information only; it never changes risk settings. | Earlier detection of overfitted setups. | Report-only; tests with synthetic trades. |
| P3-1 | P3 | **Split `runtime.py`** into accounts, live data, operator actions and persistence modules, keeping the public methods. No behaviour change. | Lower the risk of each change. | Full suite unchanged; no API change. |

### Not recommended now

- Retraining ML models, or adding new strategies, before P1-2 and P1-3. Without them we cannot tell whether a change
  helps.
- Raising activity (more trades) while expectancy is negative. More trades multiply costs.

## Advice on your settings (not changed; your decision)

- **Exploration ON, on a 100,000 EUR virtual capital at 0.5% risk**, means about 500 EUR of risk per trade on setups that
  failed validation. That is a research setting. If the aim is to judge the platform, I suggest turning exploration off,
  or lowering the virtual capital, until P1-2 can separate the results.
- The agreed starting profile was 1,000 EUR, semi-automatic, 2%. The running system is in AUTO on paper accounts, which
  is allowed for paper. The test pinning the starting profile still passes.
