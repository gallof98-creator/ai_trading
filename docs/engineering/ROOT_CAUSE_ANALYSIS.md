# Root-cause patterns

Defects in [BUG_HISTORY.md](BUG_HISTORY.md) group into a few recurring causes. Before fixing a new bug, find its pattern
here and check the pattern's "where else" list.

## RC-1 · A rule enforced in one path instead of at the choke point

**Instances:**
- lot rounding (11-26, 11-30);
- Alpaca symbol mapping done only at connect (11-17);
- whole-share shorts (11-17);
- the validation retest done only on some setting changes.

**Why it happens:** a fix is written where the symptom appeared. Other producers of the same object (orders, instruments,
validations) do not pass through that place.

**Prevention:**
- Orders: put venue rules in `TradingEngine._submit_inner` or `BrokerAdapter.validate`.
- Instruments: put them where instruments are registered.
- When fixing, grep every constructor of the object (`grep -n "Order(" app`) and list each producer in the bug entry.

**Where else to look:**
- the `Order(` constructors in `execution/engine.py`, `execution/runtime.py` and `global_markets/rebalance.py`;
- every `registry.register` call.

**Instances added on 2 December:** shortability decided in four places (BUG-2026-12-02b).

## RC-7 · Per-strategy books on a one-net-position venue

**Instances:** opposite slices of two strategies on CLS at Alpaca (BUG-2026-12-02a).

**Why it happens:**
- The books keep a slice per (account, instrument, strategy).
- Most real brokers keep one net position per instrument.
- Any rule that compares one slice with the broker's position, or sends an order sized on one slice, is judged by the
  broker against the net.

**Prevention:**
- At venues with `per_strategy_positions = False` that also refuse a flip in one order (`flips_in_one_order = False`,
  Alpaca), never let two strategies hold opposite positions. Netting venues that flip in one order handle them by
  dropping the native reduce-only flag.
- Compare a slice with its attributable share (the broker position minus the other slices).
- Close overlaps internally.

**Where else to look:**
- `sync_with_broker` (it compares the net, which is correct);
- `_free_reserved`: it cancels one slice's protections only. Verified: each strategy's exit reserves only its own shares, so a close frees exactly what it sells (`test_two_strategies_long_the_same_stock_at_alpaca_each_close_frees_only_its_own_reserved_shares`);
- OCO sizes when two strategies hold the same side.

## RC-2 · Books and broker diverge, and the divergence has no owner

**Instances:**
- fee in coins;
- closes made at the broker;
- reserved shares;
- lost order answers;
- dust below a lot.

**Why it happens:** the internal ledger assumes it is the only actor. Brokers charge in kind, users act directly, and
networks lose answers.

**Prevention:**
- Each kind of divergence has exactly one explicit handler, and is never tolerated by a widened threshold.
- An unexplained difference stops new risk (the reconciliation breaker) and is shown to the user.

## RC-3 · Test fakes more permissive than the real venue

**Instances:**
- reserved shares;
- fractional shorts;
- easy-to-borrow;
- the lot check on crypto holdings.

None was caught by tests until the fake learnt the rule.

**Prevention:** every refusal seen in production is first added to `FakeAlpaca` (`strict`), then reproduced.

## RC-4 · Wrong denominator or reference level

**Instances:**
- sizing on all accounts;
- a capital-basis change read as a loss;
- R measured on the wrong risk (avoided by storing `initial_stop_distance`).

**Prevention:** every ratio states its numerator and denominator in its docstring, and a test pins the arithmetic
against a hand calculation.

## RC-5 · Failures that repeat silently

**Instances:**
- the lot refusal repeated about 100 times per position (11-26);
- swallowed exceptions (audit 11-17);
- `Autopilot._alpaca` returning None on any vault error, so the health report says "no key" when the key store is broken.

**Prevention:**
- No `except Exception` without a log line or an alert.
- Retry loops escalate after N identical failures (plan P1-1).
- The health report counts repeated rejections per reason.

## RC-6 · Work counted or reported twice / state kept in memory only

**Instances:**
- the scan reported old orders as new;
- the `KeyError` on pruned order records;
- unfinished validations thrown away.

**Prevention:** idempotent identifiers. Any in-memory index that can be pruned must have a defined behaviour for a
missing entry.
