# Bug history

Significant defects, newest first. Each entry gives:
- the symptom as the user saw it;
- the module;
- the root cause;
- the fix;
- the regression test (all tests are under `backend/tests/`).

Severity:
- **P0**: wrong money, wrong position or unsafe order.
- **P1**: trading blocked or misleading figures.
- **P2**: performance or usability.


## BUG-2026-12-04c · P2 · The ORB study stopped on long minute histories

- **Symptom (user's system):** `orb_study` raised "54541 bars exceed the limit of 30000 per run".
- **Cause (verified):** the study loaded each series with the backtest loader, which refuses more than 30,000 bars per
  run. One stock had 54,541 one-minute bars stored. The synthetic data of my smoke test was below the limit.
- **Fix:** the study reads the most recent `--days` (default 365) of each series through the bar index, without the
  backtest loader's limit, then aggregates to 5 minutes.
- **Regression test:** `test_the_orb_study_reads_recent_minute_history_longer_than_a_backtest_run_allows`
  (fails on the old code, passes now). End-to-end check: 35,100 synthetic minute bars, 12 configurations, no error.

## BUG-2026-12-02f · P1 · Crypto validations failed: "Backtest books do not reconcile" (my P1-4 + dust write-off)

- **Symptom:** health report of 2 December 20:49, dozens of crypto validations failing, for example
  "internal 7.24612 vs broker 7.35735".
- **Reproduced** on real Alpaca UNI/USD 15-minute bars (20,000 bars, the validation's walk-forward and costs) with a
  minimum order of 1 UNI: "internal 720.453 vs broker 720.564". It passes with the old minimum of 0.00001. I did not
  verify that the other pairs failed before the fix.
- **Root cause:**
  - The simulated venue fills partially (at most a share of each bar's volume), which leaves remainders below the
    instrument's smallest order.
  - The engine wrote those off from its books as dust, but the simulated venue kept them. The books and the venue
    diverged, and later fills of the kept remainder even flipped the books short.
  - The dust rule (11-26 and 12-02) was designed for real venues and never considered the simulated one, which must
    match the books exactly.
- **Fix:** `SimulatedBroker.write_off` drops the same dust at the same price. The engine calls it (`_venue_write_off`)
  wherever its books drop dust: `_write_off_dust`, and the remainder merged with a close in `_apply_fill`. Real venues
  are unchanged: they keep the coins, and the reconciliation tolerates them.
- **Verified after the fix:** UNI ema_crossover (min 1), LINK macd (min 1), AAVE ema_crossover (min 0.1), BCH macd
  (min 0.1), BTC ema_crossover (min 0.0001) and ETH ema_crossover (min 0.001) all complete on real bars.
- **Test:** `test_dust_below_the_smallest_order_leaves_the_books_and_the_simulated_venue_together` (fails on the
  previous code).

## BUG-2026-12-02g · P0 (data integrity) · Exit price of a close made at the broker could come from an unrelated order

- **Symptom:** health report of 2 December 20:49.
  - Two mirror-image SNDK trades: long 89.18 to 775.63 (closed_at_broker, +30,860 EUR, +132R), and an entry at 775.63
    exited at 89.00 (+4,410 EUR).
  - Together they carry more than the whole reported net profit (+31,186 EUR).
- **What is verified in the code:** `AlpacaAdapter.closed_outside` took the most recent filled order on the symbol not
  sent by the platform, **with no time bound**. A forgotten order weeks old, at a very different price, could become
  today's exit.
- **NOT verified:** which SNDK price is wrong (market data or broker fill). The user's data is needed: the broker's
  order history for SNDK and the stored daily bars.
- **Fix:**
  - Only fills at or after the opening of the position count.
  - A broker price more than `risk.max_price_deviation` (default 50%) from the market price is not used for a close
    made at the broker. The market price is used instead, with a critical alert.
  - Any fill that far from the market price raises a critical alert (it is still booked as the broker reported it).
  - The health report lists trades whose exit is 3x or more away from their entry, with the P&L they carry.
- **Consequence for the user:** the reported totals (net P&L, exploration R, closed_at_broker R, and "your exits vs
  the system's") must not be trusted until SNDK is checked.
- **Tests:**
  - `test_a_close_made_at_the_broker_never_takes_the_price_of_an_older_unrelated_order`;
  - `test_a_fill_far_from_the_market_price_raises_a_critical_alert`;
  - the extended `test_diagnose`.

## BUG-2026-12-04a · P1 · Lot rounding lost a lot, and rejected exact multiples, at large quantities

- **Found by:** the timeframe study. A DOGE daily backtest ended "internal -1e-05 vs broker 0".
- **Root cause:** `Instrument.round_qty` and `is_lot_multiple` used a fixed tolerance of 1e-6 lots. The
  floating-point error of `qty / lot` grows with the number of lots, to about 2e-5 at 1e11 lots (100,000+ coins in
  lots of 0.00001).
- **Measured on 200,000 random exact multiples of 1e6 to 1e11 lots:**
  - `round_qty` dropped a lot in 8,532 cases (4%);
  - `is_lot_multiple` called 19,803 (10%) "not a multiple of the lot", which the order check refuses.
  - Large DOGE positions were exposed to both.
- **Fix:** the tolerance is relative, `max(1e-6, lots × 1e-13)`. After the fix: 0 errors in either function, none
  rounded up.
- **Test:** `tests/unit/test_lot_rounding.py`.

## Research 2026-12-04 · Timeframe study (docs/report-timeframes.md)

- The platform's own validation, with Alpaca's real crypto costs, on 10 pairs × 8 strategies.
- 15 minutes: −1.19R per trade (costs 1.04R).
- 1 hour: −0.30R (costs 0.36R).
- 1 day: +0.08R (costs 0.06R); 13 candidates and 0 validated out of 80 setups.
- The user's live timeframes (15m, 1h) cannot pay Alpaca's crypto fees.
- Stocks were not studied: Alpaca's stock bars need the user's key.

## BUG-2026-12-03g · P3 · The "two copies of the platform" check fired on a restart

- **Symptom:** after the user's restart at 19:05, the health report said "2 copies of the platform wrote to this
  database". The old container's last heartbeat (19:05) and the new one's (19:07) were both within 15 minutes.
- **Fix:** each heartbeat records its copy's start time. Copies count as concurrent only when each was still writing
  more than a minute after the other started. A restart is now a detail, not a problem.
- **Test:** `test_each_copy_of_the_platform_leaves_a_heartbeat_so_two_copies_on_one_database_are_seen` (restart and
  concurrent cases).

## SNDK correction applied (3 December, by the user)

After the correction the totals are true for the first time:
- net −3,502 EUR;
- expectancy −0.32R over 359 trades (exploration −0.57R over 57, candidates −0.07R over 42);
- stop losses −1.28R over 192 trades;
- the user's manual exits against the system's: +3.6R against −29.9R.

## BUG-2026-12-03f · P0 · Stock splits not handled (SNDK 8-for-1): fictitious +35,270 EUR, and stops exposed

- **Found by the user:** "SNDK did a stock split". The numbers confirm 8-for-1 exactly:
  - the platform was short 7 at 775.63 (19 November); the broker, after the split, held −56 at 96.954;
  - on 30 November the platform covered 7 at 89.004 and bought 62.0849 at 89.18, so the broker held
    −56 + 7 + 62.0849 = 13.0849;
  - the books held 62.0849, and the difference of 49 (= 56 − 7) was booked as "closed at the broker" at 775.63.
- **Recorded:** +4,410 EUR (cover) and +30,860 EUR (the 49).
- **Actual:** 7 × (96.954 − 89.004) = +55.65 USD, plus 49 × (96.954 − 89.18) = +380.93 USD, about +436.6 USD in
  total. The account equity was always right, because it comes from the broker. Only the trade records and the
  statistics built on them are wrong.
- **Root cause:**
  - The books have no notion of corporate actions.
  - A split changes the broker's quantity and price by the same whole ratio, and the platform read the change as
    trades.
  - Worse: a stop watched by the platform on a long position would have sold at the first post-split price.
- **Fix:**
  - `sync_with_broker` recognises a split immediately: the quantity changes by a whole ratio (2–100, or the inverse)
    and the broker's average price by the same ratio within 3%.
    It adjusts the quantities, average prices, initial stop distances, stops, targets and trailing distances, places
    the resting protections again, and raises a warning.
  - `_split_guard`: before a platform-watched stop or target acts on a price more than `max_price_deviation` from the
    entry, the broker position is read again. A split is applied and the stop does not fire; a real crash still
    closes.
- **Tests:**
  - `test_a_stock_split_is_taken_into_the_books_and_never_read_as_trades_or_a_stop`;
  - `test_a_short_through_a_split_and_a_reverse_split_are_both_recognised`.
- **Correction of the two stored SNDK trades:** authorised by the user on 3 December.
  - It is made through the running platform: `POST /api/analytics/trades/correct` (administrators only, audited,
    all or nothing, the original record kept on each trade as `correction`).
  - Script: `python -m app.scripts.correct_split --instrument STOCK:SNDK --ratio 8` (preview), then `--apply`.
  - Expected: A becomes +55.65 USD; B becomes a short remainder of 49 covered at 89.18 (`split_netted`), +380.91 USD.
  - Tests: `tests/unit/test_correct_split.py` (hand-checked figures) and
    `test_closed_trades_are_corrected_only_on_request_all_or_nothing_and_keep_their_original`.
- **Lesson:** I explained the 775/89 gap with two wrong hypotheses (a stale broker price, then a second copy of the
  platform) before the user supplied the domain fact. Check corporate actions first whenever a price jumps by a near
  whole ratio.

## BUG-2026-12-03c · P0 · External accounts were not reconnected after a restart: stops had no route

- **Symptom:** health report of 3 December 16:33. NVDA stops were refused 5 times between 13:04 and 14:15 with
  "Unknown broker account alpaca-paper". The same message appeared after earlier restarts.
- **Root cause:**
  - `TradingRuntime.start` attaches paper accounts only. An external account was connected solely by
    `POST /api/brokers/{id}/connect`, that is, by a person pressing Connect.
  - After every restart, including every update the user was asked to install, positions at Alpaca had no route for
    their stops, targets or closes until someone noticed.
  - The broker monitor watches only connected adapters, so nothing alerted.
- **Fix:** `TradingRuntime.ensure_brokers`, run at start and every minute by the Autopilot housekeeping (which runs even
  with the Autopilot switched off).
  - Every external **paper** account the books need (positions, or a saved account state) is connected again, with
    one attempt per minute while it fails and one critical alert per outage.
  - A **live** account is never reconnected by itself: a critical alert asks a person to connect it (the user's rule:
    nothing real-money happens automatically).
  - The test-suite turns it off (`QAT_BROKER_AUTOCONNECT=false`), so no test can reach a real broker.
- **Tests:**
  - `test_after_a_restart_a_paper_account_with_positions_is_connected_again_by_itself`;
  - `test_a_live_account_is_never_reconnected_by_itself`.
- **Lesson:** every update I asked the user to install opened an unprotected window. A deployment step is part of the
  system under test.

## BUG-2026-12-03d · P1 · One Alpaca symbol mapped to two instruments (STOCK:TQQQ and ETF:TQQQ)

- **Root cause:**
  - Alpaca keeps one position per symbol, and its positions were matched to instruments through a reverse dictionary
    in which the last instrument wins.
  - The universe could add the same listing as a stock and as an ETF.
  - The mapping (RC-1) had no single-owner rule.
- **Fix:**
  - `one_instrument_per_symbol`, run on every connection: the instrument holding positions keeps the symbol (else the
    ETF); if both hold positions, a critical alert is raised.
  - `AlpacaAdapter.map_instruments` never maps a symbol another instrument holds.
  - `add_instruments` treats the twin listing as already known.
- **Test:** `test_one_alpaca_symbol_belongs_to_one_instrument_and_a_listing_is_never_added_twice`.

## BUG-2026-12-03e · P2 · Dust counted as positions toward the concurrent-position limit, and health report false alarms

- The risk engine counted every non-zero exposure, so dust took slots: 33 "positions" for a limit of 30, and entries
  refused. Exposures worth at most `dust_max_value` no longer count.
  Test: `test_dust_left_at_a_broker_does_not_take_a_slot_of_the_maximum_concurrent_positions`.
- The health report listed risk-limit refusals as problems, and a resting stop older than a day as a stuck order.
  Both are now details (`test_diagnose`).

## RESOLVED 2026-12-03 · The DOGE "lot size" refusals of 2–3 December never existed: my health report merged two reasons

- **Evidence:** `diagnose --instrument CRYPTO:DOGE/USD` lists no "lot size" refusal among the 40 newest DOGE orders.
  The report grouped refusals by instrument and side only. It printed the most frequent reason ("lot size", which
  ended on 30 November) next to the newest time of a different reason ("no longer held", 3 December 05:21).
- **Cost:** two days of searching for a code path, plus a wrong hypothesis (a second copy of the platform) presented to
  the user as likely.
- **Fix:** refusals are grouped by instrument, side and reason. Test: `test_diagnose` (two reasons on one instrument).
- **Lesson:** a diagnostic tool is code too. When its output contradicts verified code behaviour, test the tool
  before hunting in the code.

## BUG-2026-12-03a · P1 · Two stops in the same minute: the second was held back 30 minutes

- **What happened (3 December 05:21):** the rsi_reversion and bollinger_reversion stops on DOGE fired together.
  Alpaca showed the rsi sale before the books did, so bollinger's attributable share looked gone. It was refused 3
  times as "no longer held", then held back by the refusal back-off (P1-1). The stop went out at 05:57.
- **Fix:**
  - The holding check is skipped while another platform order on the instrument is on its way.
  - "No longer held" refusals do not count toward the back-off; `sync_with_broker` handles them.
- **Tests:**
  - `test_two_stops_in_the_same_minute_do_not_block_each_other_for_half_an_hour`;
  - `test_a_no_longer_held_refusal_is_not_counted_toward_the_back_off`.

## BUG-2026-12-03b · P2 · DOGE dust adopted as "positions opened outside the platform"

- **What happened:** once the books held one piece of dust, the next close's dust was compared with a non-zero book
  and adopted as a manual position (4 warnings, about 0.000006 DOGE each).
- **Fix:** `residual_below_lot` tolerates a broker holding that exceeds the books by less than the smallest order,
  within `dust_max_value`, whatever the books hold. The books holding more stays the fee-in-kind path.
- **Test:** `test_dust_left_by_successive_closes_is_never_adopted_as_a_position_opened_outside_the_platform`.

## VERIFIED 2026-12-03 · SNDK +30,860 EUR is fictitious

- The 1 December "closed_at_broker" exit price, 775.63, equals exactly the fill price of the platform's own short entry
  of 19 November (o0014831). The old `closed_outside` (no time bound) took it as the exit of a different position,
  opened on 30 November around 89.
- Its client id was no longer in the 20,000 kept client ids: the engine counter was at about 211,000.
- Fixed on 2 December (fills after the opening only, plus the price-deviation guard).
- **Still open:**
  - why the 19 November fill itself is at 775.63, while the 30 November fills are about 89;
  - who sold 49 SNDK at the broker before 1 December 08:19 UTC;
  - whether to correct or exclude the stored trade. Correcting stored results needs the user's decision.

## HYPOTHESIS 2026-12-03 · P0 · A second, older copy of the platform trading the same Alpaca account

**REFUTED on the user's Mac (3 December):**
- `docker ps -a` shows one compose project only.
- The api container runs one uvicorn process (no `--workers`).
- The Celery worker creates no trading runtime (only `app.core.tasks` ping and the datahub tasks).
- No other installation folder exists.

Only another computer or program using the same Alpaca paper keys remains possible; the detector below would show it.
The DOGE refusals are therefore produced by the running version itself, by a path not yet identified.
`python -m app.scripts.diagnose --instrument CRYPTO:DOGE/USD` prints every order field (client id, created and
updated times as stored in the order and in the database, type, reduce-only flag, strategy) and the saved positions,
to identify it. Lesson: present a hypothesis as a hypothesis, and ask for the cheap check (`docker ps`) BEFORE building
on it.

- **Evidence (health report of 3 December):**
  - DOGE close refusals with an unrounded quantity are still being created (95 different orders, first 26/11, last
    05:21 on 3/12; `[signal market reduce_only=True bollinger_reversion]`). The running version rounds every close at
    the choke point, and reproducing the scenario on it produces only rounded quantities.
  - "Position opened outside the platform: DOGE" ×4.
  - CLS "closed outside the platform" 37 times.
  - 39 closes "made at the broker", far more than the user's manual exits.
  - An SNDK close "at the broker" at 08:19 UTC (03:19 New York).
  - "Unknown broker account alpaca-paper" and "Order status unavailable" ×10.
- **Consequence if true:**
  - Each copy books the other's orders as changes "outside the platform", at prices that may not match.
  - If they share a database, they overwrite each other's orders (same id sequence) and saved state.
  - Positions, P&L and every statistic are unreliable.
- **Detection added:**
  - When a position changes outside this copy, Alpaca's recent orders are checked for client ids in this platform's
    format that this copy never sent. If found, one critical alert is raised: "Another copy of the platform is
    trading ...".
  - Each copy writes a heartbeat (`instance:<host>:<pid>`). `/api/system/instances` and the health report flag more
    than one copy on a database.
- **Tests:**
  - `test_orders_in_the_platforms_format_that_this_copy_never_sent_reveal_a_second_copy_trading_the_account`;
  - `test_each_copy_of_the_platform_leaves_a_heartbeat_so_two_copies_on_one_database_are_seen`;
  - the extended `test_diagnose`.
- **The open question below (DOGE refusals) is very likely explained by this.**

## Open question 2026-12-02 · DOGE "not a multiple of lot size" refusals until 14:30

- The user's 12:40 version already rounded every close at the choke point (verified with `git show`).
- Reproduced with a DOGE position of 98718.6890721485 at a strict fake Alpaca: the stop, the strategy exit in
  automatic mode and the Close button all send 98718.68907. No current path sends the unrounded quantity, and the
  refusals stopped around the update at 14:30.
- **Cause not found.** The health report now prints, for repeated refusals, the first and last time, the exit kind, the
  order type, the reduce-only flag and the strategy. If it happens again, that identifies the producer.

## BUG-2026-12-02e · P1 · Regressions of my own P1-4 change (venue minimums), found while hunting the user's "many refusals"

- **Context:** after the update the user reported many refused operations but sent no report. The causes below were
  found by reviewing my own recent changes, not by observing the running system; whether they explain what the user
  saw is **not verified**.
- **Defects:**
  - **Refusal loop.** Once Alpaca's per-pair minimum was adopted (P1-4), positions opened earlier below it could not
    be closed by the strategy's exit. That exit builds its order directly, not through `_close_slice`, and was refused
    at every bar ("less than the smallest order").
  - **Silent loss risk.** Had a minimum been misread (for example in USD instead of coins), real positions below it
    would have been written off as dust, and the reconciliation would have tolerated them at the broker.
- **Fix:**
  - At the choke point, a close of a slice that is itself below the smallest order writes it off as dust, instead of
    refusing.
  - A partial take profit below the smallest order is skipped.
  - Write-off and reconciliation tolerance apply only up to `risk.dust_max_value` (default 5, base currency). Above
    that, the position is kept, one critical alert is raised, and the reconciliation reports it.
  - The reconciliation values dust at the time of the instrument's last price, not the wall clock (determinism).
- **Also fixed (verified in alpaca-py 0.45):** `easy_to_borrow` is deprecated in favour of `borrow_status`.
  `can_short` and the order check now read `borrow_status` first.
- **Not verified:** the unit of `min_order_size`. docs.alpaca.markets is not reachable from this environment, and
  alpaca-py does not document it. The value guard above limits the damage if it is wrong.
- **Tests:**
  - `test_a_strategy_exit_of_a_position_below_the_smallest_order_writes_it_off_instead_of_being_refused_every_bar`;
  - `test_a_position_below_the_smallest_order_but_worth_more_than_dust_is_kept_and_alerted_never_written_off`;
  - `test_borrow_status_decides_short_sales_at_alpaca_and_the_deprecated_flag_is_only_a_fallback`.
- **Lesson:** a new threshold (`smallest_order`) was applied in the close paths I knew, not in every producer of
  closes (RC-1 again). Any rule that can make the books drop a position needs a value bound.

## BUG-2026-12-02d · P1 · Validations ran with built-in costs, not those of the account that trades

- **Found by:** self-audit while implementing P2-1 (stop slippage in the backtest).
- **Root cause:** RC-1.
  - `opportunities.prepare()` built `WalkForwardSpec` without `execution=`, so every validation used
    `ExecutionModel()`: spread 2 bps, slippage 1 bp, commissions `DEFAULT_COMMISSIONS`.
  - That means 0.1% per side on crypto, while Alpaca charges 0.25% taker.
  - It also means $0.005/share with a $1 minimum on stocks, while Alpaca charges nothing. On a 200 EUR position that
    is about 1% per round trip.
  - Position sizing meanwhile used the risk settings' spread and slippage (5 + 5 bps).
- **Consequence:** crypto setups were validated as too cheap to trade, roughly 0.24% instead of about 0.70% per round
  trip. Small stock setups were validated as too expensive.
- **Fix:**
  - `TradingRuntime.execution_model_for(instrument)` builds the validation's costs: the Autopilot account's fee
    schedule (`BrokerAdapter.fee_schedule`; Alpaca: stocks 0, crypto 0.25%/0.15%), and the risk settings' spread and
    slippage (the same figures sizing assumes).
  - The costs are recorded on each validation (`costs`). A validation run with other costs is retested.
- **Effect:** every existing validation is retested over the next cycles. Expect fewer crypto setups to pass and
  possibly more small-stock setups.
- **Test:** `test_validations_use_the_costs_of_the_account_that_trades_and_are_redone_when_they_change`; the
  assertions added to `test_validation_needs_several_unseen_periods_and_is_recorded`.

## IMPROVEMENT-2026-12-02 · P2-1, P2-2, P2-3

**P2-1 · Stop slippage in the validation.**
- `ExecutionModel.stop_slippage_bps` is adverse slippage on STOP fills only. It is stressed with the other costs.
- It is set by `autopilot.validation_stop_slippage_bps`, default 0 (off), and appears on the Autonomous page.
- The measured value is shown in Analytics as `slippage_bps` per exit reason, for the user to copy. It is never set by
  itself.
- Test: `test_extra_stop_slippage_worsens_stop_fills_only_and_is_off_by_default`.

**P2-2 · Static checks in the suite.**
- `tests/test_static_checks.py` runs ruff with F, B, E722, S110 and S112. B008 is ignored, because `Depends()` is the
  FastAPI idiom. ruff 0.17.6 is pinned in requirements-dev.
- Findings fixed:
  - 17 `zip()` calls without `strict=` now raise on a length mismatch instead of silently dropping data. All were
    equal-length by construction.
  - 4 unused loop variables. One of them, `n_linked`, is a catalog statistic computed and never shown; it is kept and
    marked unused.

**P2-3 · Live against validation (drift).**
- `analytics/report.drift` compares each setup's live mean R (manual exits, crosses and dust excluded) with its
  validation's out-of-sample mean R, now recorded as `out_of_sample_r`.
- A setup is flagged "below" when live mean < validation mean − z × validation std / √n, with z = 1.645 and n ≥ 10,
  both configurable in AnalyticsSettings.
- It is shown in `/api/analytics/drift`, the Analytics page and the health report (a flagged setup is a problem).
  Information only.
- Validations recorded before this change have no R reference until they are retested.
- Test: `test_drift_flags_a_setup_whose_live_r_is_below_what_its_validation_explains_by_chance` (threshold checked by
  hand).

## BUG-2026-12-02a · P0 · Opposite positions of two strategies at a one-net-position broker: closes refused forever

- **Symptom:** health report of 2 December.
  - The close of STOCK:CLS (`rate_of_change`) was refused 32 times: "the position is no longer held at the broker".
  - The close of `rsi_momentum` on the same stock was refused by Alpaca: "insufficient qty available, requested 25.258,
    available 23.258".
- **Module:** `execution/engine.py` (`_broker_holding`, entries).
- **Root cause:**
  - The books kept `rsi_momentum` long 25.258 and `rate_of_change` short 2.
  - Alpaca keeps ONE net position per symbol: it took the "short" as a sale and holds long 23.258.
  - The holding check compared each close with the broker's whole net position. A cover of the short saw no short at
    the broker; the long's full sale exceeded what Alpaca holds.
  - Nothing prevented two strategies from holding opposite positions there in the first place.
- **Fix:**
  - **Internal cross:** before a close at a netting venue, the overlap with other strategies' opposite slices is closed
    in the books, both sides at the current price, with no order (exit `internal_cross`). The books' net, which is what
    the broker holds, does not change. Only the rest goes to the broker.
  - **Attributable holding:** the holding check now uses this slice's share, i.e. the broker position minus the other
    slices.
  - **Prevention:** at such venues, an entry opposite to another strategy's position is not taken (engine and scan) and
    is refused at the choke point.
  - **Scope:** "such venues" means one net position AND no flip in one order (`BrokerAdapter.flips_in_one_order = False`:
    Alpaca).
    - A netting venue that flips in one order (CCXT perpetual swaps) keeps supporting opposite positions, as before: the
      native reduce-only flag is dropped (`test_netting_venue_drops_native_reduce_only_when_strategies_share_an_instrument`).
      A first version of this fix forbade them everywhere and broke that test; the scope was narrowed.
    - The internal paper account keeps per-strategy books, so it is unchanged.
- **Tests:**
  - `test_closing_one_of_two_opposite_positions_at_a_one_net_position_broker_crosses_them_in_the_books`;
  - `test_closing_the_larger_side_crosses_the_overlap_and_sells_only_what_the_broker_holds`;
  - `test_no_strategy_opens_a_position_opposite_to_another_ones_at_a_one_net_position_broker`.
- **Pattern:** RC-7 (new).

## BUG-2026-12-02b · P1 · Crypto short sales attempted at Alpaca ("DOGE/USD cannot be sold short", 35 times)

- **Root cause:** RC-1. Shortability was decided in four places with different rules:
  - `BrokerAdapter.validate` and `engine.on_signal` used the account capability and `inst.shortable`;
  - the scan used the same;
  - the Autopilot validated with the settings switch only;
  - only `AlpacaAdapter.instrument_reasons` knew that Alpaca never shorts crypto.

  Setups were therefore validated long/short and traded long-only, which is a different rule from the one tested.
- **Fix:** one method, `BrokerAdapter.can_short(inst)` (Alpaca: no crypto; stocks only if shortable and easy to borrow),
  used by validation (`Autopilot.shorts_for`), retest triggers, scan, engine and order check.
- **Effect on research:**
  - Crypto setups validated with shorts are retested long-only. Expect a burst of crypto revalidations in the first
    cycles.
  - Results of former long/short crypto validations no longer apply.
- **Test:** `test_shorts_are_validated_and_proposed_only_where_the_trading_account_can_open_them`.

## BUG-2026-12-02c · P2 · Health report could not tell old refusals from live ones

- **Symptom:** the 2 December report listed DOGE, AAVE, ETH and AVAX "not a multiple of lot size" refusals as
  problems. They are very likely from before the 26 November fix, still inside the last 500 orders. Since that fix,
  `_submit_inner` is the only path to the broker and it rounds every close (verified by grep: one `brokers.submit` call).
- **Fix:**
  - Each repeated refusal shows its last time and main reason. Only those within 24 h are problems; older ones are
    labelled "old, not repeating now".
  - The report also shows slippage per exit reason and the 8 largest trades, so that outliers behind an average are
    visible.
- **Test:** `tests/unit/test_diagnose.py`.

## IMPROVEMENT-2026-11-30b · P1 · Repeated refusals escalate; trades record evidence and exit slippage; Alpaca order minimums

This entry covers plan items P1-1 to P1-5 (see AUDIT_AND_PLAN.md).

**P1-1 · Repeated refusals escalate.**
- An automatic close (stop, target, strategy exit) refused `close_retry_limit` times in a row (default 3) raises one
  critical alert. It is then retried only every `close_retry_backoff_minutes` (default 30), instead of at every price.
- A person's close is never held back and is not counted.
- An accepted close or any fill on the slice resets the count.
- Stuck closes appear in `/api/risk` (`refused_closes`) and in the health report.
- The count is kept in memory only: after a restart, the alert comes again after N refusals.
- Test: `test_a_close_refused_again_and_again_raises_one_critical_alert_and_is_then_retried_only_after_a_pause`.

**P1-2 · Evidence level on trades.** Each closed trade records `evidence_level`:
- validated, candidate or exploration, from the opportunity scan;
- `deployment` for a strategy a person deployed (not claimed to be validated);
- `manual` for a position opened by hand.

It is available as an analytics grouping. Older trades show "unknown". Tests:
- `test_each_trade_records_its_evidence_level_and_the_slippage_of_its_exit_against_the_planned_level`;
- `test_trades_recorded_before_these_fields_existed_load_and_report_as_unknown`.

**P1-3 · Exit slippage.**
- Each stop or take-profit exit records `planned_exit` (the stop when it fired, or the target) and
  `slippage_r = (fill − planned) × direction / initial stop distance`. Negative means worse than planned.
- The analytics show the average and the worst.
- Hand-checked: stop 67,000, fill 66,800, 1R = 1,000 gives −0.2R; the trade's R is −1.2.
- Test: `test_a_take_profit_records_its_target_and_a_position_opened_by_hand_is_labelled_manual`.

**P1-4 · Alpaca's per-pair order rules.**
- `min_order_size` and `min_trade_increment` are read from Alpaca's asset list. The stricter of each is adopted.
- The lot is never made finer: a lot like 1e-9 on quantities like 215,914 would exceed float precision in
  `is_lot_multiple`.
- `Instrument.smallest_order` = max(lot, minimum) is now the single "dust" threshold for closes, the books' remainder and
  reconciliation.
- `FakeAlpaca` refuses orders below the minimum.
- Test: `test_alpacas_per_pair_minimum_order_is_adopted_and_a_holding_below_it_is_written_off_not_retried`.

**P1-5 · Health report.**
- Repeated refusals are grouped per instrument and side.
- Stuck closes and the trade split by evidence level are shown, with exit slippage.
- A vault error is logged as `alpaca_credentials_unreadable` (exception type only) instead of passing for "no key".

All new tests fail on the previous code (verified).

## BUG-2026-11-30 · P1 · Lot rounding enforced in only one exit path (follow-up of BUG-2026-11-26)

- **Found by:** a self-audit after the 11-26 fix, searching for the same pattern.
- **Symptom:** none reported yet.
  - The strategy's own exit (`engine.py`, reason `signal`), the chart's close and rebalance sales built their order from
    the unrounded holding.
  - At Alpaca they were saved by the holding check. At any venue that enforces reduce-only, or at the simulated venue,
    they would have been refused like the 11-26 closes.
- **Root cause:** the rule was placed in `_close_slice`, one caller, instead of the choke point.
- **Fix:**
  - `_submit_inner` rounds every reduce-only order down to whole lots.
  - It refuses one below a lot, with a clear reason.
  - It rounds the broker holding too, and treats a holding below a lot as "nothing to sell".
- **Second defect fixed in the same change:** the 11-26 dust merge wrote the merged quantity to the fill journal. The fill
  table then disagreed with the broker's execution. The journal now records the broker's fill; only the books absorb the
  remainder.
- **Tests:**
  - `test_every_close_goes_out_in_whole_lots_whatever_produced_it` (signal, manual and rebalance);
  - `test_the_fill_journal_keeps_what_the_broker_executed_while_the_books_close_the_remainder`.
  - Both fail on the previous code (verified).

## BUG-2026-11-26 · P0 · Crypto closes at Alpaca refused every minute ("not a multiple of lot size 1e-05")

- **Symptom:** health report, 489 of the last 500 orders rejected.
  - About 100 attempts each for AAVE, AVAX, ETH and DOGE.
  - Stops and targets could not close those positions.
  - The likely contribution to the −1.31R average of stop-loss exits is a hypothesis; it was not measured.
- **Module:** `execution/engine.py` (`_submit_inner`, `_close_slice`) and `portfolio/engine.py` (`_fee_in_kind`).
- **Root cause:**
  - Alpaca takes its crypto fee in coins, so holdings are not lot multiples.
  - The close quantity was the exact holding, and `BrokerAdapter.validate` refused it before sending.
  - The soft stop retried every minute with no escalation.
- **Fix:**
  - Closes go out in whole lots.
  - The remainder below a lot closes in the books with the fill.
  - A position already below a lot is written off (exit `dust`).
  - Coins below a lot at the broker are not a reconciliation discrepancy (`PortfolioEngine.residual_below_lot`).
- **Tests:**
  - `test_a_crypto_close_at_alpaca_is_sent_in_whole_lots_and_the_remainder_closes_with_it`;
  - `test_a_position_smaller_than_one_lot_is_written_off_without_sending_an_order`.
- **Lesson:**
  - Rule 1 (choke point).
  - Rule 4 (repeated rejections must escalate; not yet implemented, plan P1-1).

## Earlier defects (from the commit history and docs/audit-2026-11-17.md)

| Date | Sev | Symptom | Root cause | Test |
|---|---|---|---|---|
| 11-19 | P1 | `KeyError: 'o0006075'` in the scan | An old entry signalled again referenced an order record pruned from memory | `test_an_entry_whose_old_order_record_was_pruned_is_reported_as_handled_never_resent_or_crashing` |
| 11-19 | P2 | Scan reported "2 orders sent" every cycle for the same entries | Counted orders found, not orders newly created | `test_an_entry_signalled_again_is_not_reported_as_a_new_order_sent` |
| 11-18 | P0 | Closes and short sales at Alpaca refused ("insufficient qty available") | A resting stop reserves the shares at Alpaca; the close did not free them first | `test_the_close_button_frees_the_shares_the_stop_reserves_and_alpaca_accepts_the_sale`, `test_a_reversal_at_alpaca_closes_first_and_opens_the_short_once_the_long_is_gone` |
| 11-18 | P1 | Take profit not placed at Alpaca | Stop and target could not both rest on the same shares; now one OCO order | `test_whole_shares_at_alpaca_rest_take_profit_and_stop_as_one_order_and_either_closes_the_position` |
| 11-17 | P0 | Very large positions | Sized on the equity of all accounts together | `test_positions_are_sized_on_the_capital_of_the_account_that_trades_not_on_all_accounts` |
| 11-17 | P0 | Fractional short sales refused at Alpaca; the short switch had no effect for 30 days | Alpaca shorts whole shares only; validations were not redone on a switch change | `test_short_sales_at_alpaca_are_whole_shares_because_alpaca_does_not_short_fractions` |
| 11-17 | P0 | Positions closed in Alpaca's app were sold again by the platform (a possible accidental short) | Books not synchronised with actions taken at the broker | `test_a_position_closed_in_alpacas_own_app_is_booked_at_its_price_and_never_sold_again` |
| 11-17 | P1 | Candidates never traded at Alpaca | Instruments were mapped to Alpaca symbols only at connect | `test_instruments_added_after_alpaca_was_connected_are_tradable_there_at_once` |
| 11-17 | P0 | Order outcome lost when the broker was unreachable: possible duplicate order | Marked rejected locally and never looked up again | `test_an_order_whose_outcome_is_unknown_is_looked_up_and_blocks_new_entries_until_then` |
| 11-17 | P0 | Fill of an order found after a lost answer never booked | Adopted as already filled, so the fill path was skipped | `test_an_order_found_already_filled_after_a_lost_answer_has_its_fill_booked` |
| 11-17 | P1 | Validation discarded unfinished work, then ran only 12 per cycle | Batch per cycle instead of a continuous, budgeted loop | `test_validations_still_running_when_time_is_up_are_collected_next_time_not_restarted`, `test_the_validation_keeps_every_core_busy_until_its_time_is_up_not_one_batch_per_cycle` |
| 11-16 | P0 | Breakers at −99% (daily loss, drawdown) | A change of capital basis (broker balance replaced by the virtual capital) read as a loss | `test_connecting_a_large_account_then_switching_it_to_a_small_virtual_capital_is_not_a_loss` |
| 11-16 | P1 | Reconciliation breaker after every crypto buy | Alpaca's fee taken in coins | `test_a_crypto_fee_taken_in_coins_is_booked_as_commission_not_a_discrepancy` |
| 11-16 | P2 | Pages slow (3.7 MB dashboard, broker calls under the lock) | Payload size; I/O under the engine lock | `bench_api.py` figures in docs/audit-2026-11-17.md |
| 11-16 | P1 | Paper orders on live instruments never filled; strategy exits never fired | Live minutes did not drive fills and stops | `test_a_daily_position_on_an_instrument_with_live_prices_fills_is_protected_and_exits_on_its_strategy` |
