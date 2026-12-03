# AI engineering memory

Read this file, then [BUG_HISTORY.md](BUG_HISTORY.md) and [ROOT_CAUSE_ANALYSIS.md](ROOT_CAUSE_ANALYSIS.md), before changing
code. It records how this platform fails in practice and the rules that follow from it. Keep it short. Add a rule only
when a real defect earned it.

## Session checklist

**At the start:**
1. `git pull`, then read this file, the latest entries of BUG_HISTORY, and the plan in [AUDIT_AND_PLAN.md](AUDIT_AND_PLAN.md).
2. If the user pasted a health report (`docker compose exec api python -m app.scripts.diagnose`), triage it first. It is the
   only view we have of the running system; the code here never sees the user's database.

**At the end:**
1. Run the full suite (`cd backend && ../.venv/bin/python -m pytest -q -p no:warnings`, about 12–15 min).
2. Update BUG_HISTORY, ROOT_CAUSE_ANALYSIS (new patterns only), REGRESSION_TESTS and, if needed, KNOWN_LIMITATIONS.
3. Commit and push.
4. In the reply, separate **verified** from **hypothesis**.

## Non-negotiable constraints (from the user)

- Live trading is never enabled automatically. Real-money orders are approved one by one. AI and Autopilot never change
  the trading mode or the risk limits.
- Never print, change or revoke credentials. Never commit secrets. Never ask for a secret in chat.
- Never submit a real order in tests. Tests use fakes (`FakeAlpaca` in `tests/integration/test_semi_auto.py`, a
  `MockTransport`) or the simulated broker.
- The agreed starting profile is pinned by `test_the_agreed_starting_configuration_is_unchanged`:
  - 1,000 EUR;
  - SEMI-AUTOMATIC;
  - 2% risk per trade;
  - live trading off.
- New trading logic goes behind a configuration flag, off by default. No magic numbers in the code.
- Keep the trade log and the dashboard backward compatible.
- Stop and ask before anything destructive or irreversible: migrations that drop data, credential changes, infrastructure.

## Engineering rules learned from real defects

1. **Enforce venue rules at the single choke point, not in each path.** Every order leaves the engine through
   `TradingEngine._submit_inner`. Lot rounding, whole-share shorts and reserved-share release belong there or in
   `BrokerAdapter.validate`, never in one of several callers. (BUG-2026-11-26, BUG-2026-11-30.)
2. **The broker and the books are two sources of truth; expect them to disagree.** Fees taken in coins, closes in the
   broker's app, shares reserved by resting orders and partial fills all make them diverge. Every difference has an
   explicit owner: `_fee_in_kind`, `sync_with_broker`, `_free_reserved`, `residual_below_lot`. Nothing is silently
   tolerated beyond those rules.
3. **Fakes must be at least as strict as the real venue.** Several bugs passed tests because the fake accepted what
   Alpaca refuses. `FakeAlpaca.strict` reproduces reserved shares, flips and borrowability. When a new Alpaca refusal is
   seen in production, add it to the fake first, then reproduce, then fix.
4. **A repeated rejection is an incident, not noise.** 489 of 500 orders were refused for days and nobody noticed. Any
   loop that retries an order every minute must escalate. Implemented for automatic closes (`close_retry_limit`,
   `refused_closes()`); apply the same idea to any new retry loop.
5. **Denominators matter.**
   - Size on the equity of the account that trades, not on the sum of all accounts.
   - A change of capital basis is a flow, not a loss.
   - R is measured against the stop at entry.
6. **One threshold, one place.** "Too small to trade" is `Instrument.smallest_order` everywhere (closes, the books'
   remainder, reconciliation). Never compare with `lot_size` directly for that purpose.
7. **Journals record what happened at the broker; the books may add rules on top.** The fill table must equal the
   broker's executions (see the dust merge in `_apply_fill`).
8. **Every bug gets a test that fails on the old code.** Verify it by stashing the fix
   (`git stash push -- backend/app`) and running the test. A test with fallbacks (`a or b`) that passes either way does
   not count.
9. **Backtest, scan and live share one transformation path** (`strategies/profile.py`, `quant_ai/filters.py`
   `apply_entry_block`). A rule added to one must be added to all, or it is a source of look-ahead or of a live/backtest
   mismatch.
10. **Negative statistics are not automatically bugs.**
   - Exploration mode trades setups that failed validation, so its expectancy is expected to be negative.
   - Costs on hourly crypto are about 0.45R per trade (`docs/report-crypto-exits.md`), so a clean stop is about −1.3R
     net, not −1R.
   - Separate execution defects from strategy edge before acting.

## Validate the way it is traded (learned 2 December, second change)

Every input of a validation must come from the account that will trade it: shorts (`can_short`), costs
(`execution_model_for`), and filters and profile (same functions). When adding a validation input, record it on the
validation and add it to the retest trigger in `Autopilot._validate`.

Run `ruff check app --select F,B,E722,S110,S112 --ignore B008`, or `tests/test_static_checks.py`, before committing.

## Real venue and simulated venue (learned 2 December, evening)

Every rule that changes the books without an order (dust, crosses) must say what the SIMULATED venue does. The
backtest requires the books and the simulated venue to match exactly, and a rule written for Alpaca broke every crypto
validation. Reproduce validation problems on real bars with the validation's own spec (see the
`repro_real.py`-style script described in BUG-2026-12-02f) before guessing.

## When the code cannot produce what the report shows (learned 3 December)

Two days were spent looking for a code path that sends unrounded DOGE closes. When the running version provably cannot
produce an observed event, consider another producer before more code archaeology: a second installation, an old
container, or another process on the same account or database. The health report now looks for both.

## Test counts (learned 2 December)

Count tests with `pytest --collect-only -q` and sum the per-file counts. Never count progress dots: log lines interleave
with them, and that count gave 437 instead of 507. Check that a number is plausible before writing it anywhere.

## Anything that removes a position from the books needs a value bound (learned 2 December)

Dust write-offs, internal crosses and reconciliation tolerances act without an order. Each one must be bounded by
value (`risk.dust_max_value`), so that a wrong venue figure produces an alert, never a silent disappearance.

## Scoping a fix (learned 2 December)

- Before forbidding a behaviour, search the tests for one that documents it as intended (`grep -rn "<concept>" tests`).
- The first fix for opposite positions banned them at every netting venue. That broke the supported CCXT swap case,
  and only the full suite caught it. Scope a prohibition to the venue property that actually causes the defect (here:
  no flip in one order), not to a broader category.

## Reading a health report (learned 2 December)

- A count of rejections in the last 500 orders is not a live problem until you know WHEN they happened. Check the
  "last" time the report now prints before diagnosing.
- An average R is meaningless until the largest trades are checked: one manual close can carry a whole group.

## Where things are

See [ARCHITECTURE_MAP.md](ARCHITECTURE_MAP.md). The test interpreter is `/home/user/quant-ai-trader/.venv/bin/python`.
The system `python` has no project dependencies.
