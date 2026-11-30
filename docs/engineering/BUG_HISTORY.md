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
