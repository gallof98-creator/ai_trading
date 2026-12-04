# Regression tests

## How to run

The suite has 560 test cases and takes about 15 minutes:

```bash
cd backend && ../.venv/bin/python -m pytest -q -p no:warnings
```

To verify that a new test catches its bug, run it against the old code:

```bash
git stash push -- backend/app
../.venv/bin/python -m pytest -q tests/... -k <name>     # must FAIL
git stash pop
../.venv/bin/python -m pytest -q tests/... -k <name>     # must PASS
```

## Protected invariants

| Invariant | Tests |
|---|---|
| Starting profile (1,000 EUR, semi-automatic, 2%, live off) | `test_the_agreed_starting_configuration_is_unchanged` |
| No look-ahead in strategies, features, regime | `tests/unit/test_strategies.py`, `test_quant_ai.py` (causality tests) |
| One order per intent (idempotency, retries, lost answers) | `test_duplicate_signal_for_the_same_bar_cannot_create_a_second_order`, `test_transient_failures_are_retried_with_backoff_and_create_exactly_one_order`, `test_lost_response_is_reconciled_instead_of_resubmitted`, `test_an_order_whose_outcome_is_unknown_is_looked_up_and_blocks_new_entries_until_then`, `test_a_retry_refused_as_a_duplicate_finds_the_first_attempt_instead_of_losing_it` |
| Closes are always sendable (lots, reserved shares, holdings) | `test_every_close_goes_out_in_whole_lots_whatever_produced_it`, `test_a_crypto_close_at_alpaca_is_sent_in_whole_lots_and_the_remainder_closes_with_it`, `test_a_position_smaller_than_one_lot_is_written_off_without_sending_an_order`, `test_the_close_button_frees_the_shares_the_stop_reserves_and_alpaca_accepts_the_sale` |
| A repeating refusal escalates and stops hammering the broker | `test_a_close_refused_again_and_again_raises_one_critical_alert_and_is_then_retried_only_after_a_pause` |
| Each trade says its evidence level and exit slippage; old trades still load | `test_each_trade_records_its_evidence_level_and_the_slippage_of_its_exit_against_the_planned_level`, `test_a_take_profit_records_its_target_and_a_position_opened_by_hand_is_labelled_manual`, `test_trades_recorded_before_these_fields_existed_load_and_report_as_unknown` |
| Venue order minimums respected; a holding below them never loops | `test_alpacas_per_pair_minimum_order_is_adopted_and_a_holding_below_it_is_written_off_not_retried` |
| Two strategies never hold opposite positions at a one-net-position broker; existing overlaps close internally | `test_closing_one_of_two_opposite_positions_at_a_one_net_position_broker_crosses_them_in_the_books`, `test_closing_the_larger_side_crosses_the_overlap_and_sells_only_what_the_broker_holds`, `test_no_strategy_opens_a_position_opposite_to_another_ones_at_a_one_net_position_broker` |
| Shorts validated and proposed only where the trading account can open them | `test_shorts_are_validated_and_proposed_only_where_the_trading_account_can_open_them` |
| The health report separates live problems from history | `tests/unit/test_diagnose.py` |
| Validations use the costs of the account that trades, and are redone when they change | `test_validations_use_the_costs_of_the_account_that_trades_and_are_redone_when_they_change` |
| Extra stop slippage applies to stop fills only and is off by default | `test_extra_stop_slippage_worsens_stop_fills_only_and_is_off_by_default` |
| Live results are compared with the validation (drift) | `test_drift_flags_a_setup_whose_live_r_is_below_what_its_validation_explains_by_chance` |
| Static checks: no silent exception, no truncating zip, no unused names | `tests/test_static_checks.py` |
| A position below the smallest order is never refused in a loop, and never written off when it is worth more than dust | `test_a_strategy_exit_of_a_position_below_the_smallest_order_writes_it_off_instead_of_being_refused_every_bar`, `test_a_position_below_the_smallest_order_but_worth_more_than_dust_is_kept_and_alerted_never_written_off` |
| Alpaca's borrow_status decides short sales | `test_borrow_status_decides_short_sales_at_alpaca_and_the_deprecated_flag_is_only_a_fallback` |
| Dust leaves the books and the simulated venue together (backtests reconcile) | `test_dust_below_the_smallest_order_leaves_the_books_and_the_simulated_venue_together` |
| A close made at the broker never takes an unrelated or implausible price | `test_a_close_made_at_the_broker_never_takes_the_price_of_an_older_unrelated_order`, `test_a_fill_far_from_the_market_price_raises_a_critical_alert` |
| A second copy of the platform on the same account or database is detected | `test_orders_in_the_platforms_format_that_this_copy_never_sent_reveal_a_second_copy_trading_the_account`, `test_each_copy_of_the_platform_leaves_a_heartbeat_so_two_copies_on_one_database_are_seen` |
| External paper accounts reconnect by themselves after a restart; live accounts never do | `test_after_a_restart_a_paper_account_with_positions_is_connected_again_by_itself`, `test_a_live_account_is_never_reconnected_by_itself` |
| One broker symbol, one instrument | `test_one_alpaca_symbol_belongs_to_one_instrument_and_a_listing_is_never_added_twice` |
| Dust does not count as a position for the limits | `test_dust_left_at_a_broker_does_not_take_a_slot_of_the_maximum_concurrent_positions` |
| A stock split adjusts the books and never fires a stop or books fictitious trades | `test_a_stock_split_is_taken_into_the_books_and_never_read_as_trades_or_a_stop`, `test_a_short_through_a_split_and_a_reverse_split_are_both_recognised` |
| Stored trades are corrected only on an administrator's request, all or nothing, keeping the original | `test_closed_trades_are_corrected_only_on_request_all_or_nothing_and_keep_their_original`, `tests/unit/test_correct_split.py` |
| Lot rounding is exact at any quantity | `tests/unit/test_lot_rounding.py` |
| Journal equals broker executions | `test_the_fill_journal_keeps_what_the_broker_executed_while_the_books_close_the_remainder` |
| Books follow actions taken at the broker | `test_a_position_closed_in_alpacas_own_app_is_booked_at_its_price_and_never_sold_again`, `test_a_partial_close_in_alpacas_app_keeps_the_rest_protected_and_an_own_position_is_adopted` |
| Sizing on the trading account only | `test_positions_are_sized_on_the_capital_of_the_account_that_trades_not_on_all_accounts`, `test_position_size_keeps_the_loss_including_costs_within_the_risk_budget` |
| Capital flows are not P&L | `tests/integration/test_capital_flows.py` |
| Weaker evidence never on real money | `test_weaker_evidence_is_refused_by_the_engine_on_a_real_money_account_even_if_already_deployed`, `test_candidate_level_is_weaker_evidence_labelled_and_kept_to_paper_accounts` |
| Real-money orders always need approval | `test_real_money_orders_wait_for_approval_even_in_auto_mode` |
| Every endpoint requires authentication; viewers cannot mutate | `tests/security/test_auth.py` |
| Measurement (FX at close, R, costs, shadow exits) | `tests/unit/test_trade_measurement.py` |
| Strategy lifecycle: transitions only on evidence, approved by an admin, live only for approved when enforced | `tests/integration/test_lifecycle.py` |
| Session features are causal and shared by strategies and data hub | `tests/unit/test_session_features.py` |
| ORB: never overnight, entries only in the window, only US stocks/ETFs intraday | `tests/unit/test_orb.py` |
| Portfolio-factor limits (sector, beta, risk per strategy) off by default; when on, refuse and size down | `tests/unit/test_portfolio_factors.py`, `tests/integration/test_portfolio_factors_runtime.py` |
| Each order keeps signal price, requested price and timings; old orders still load | `tests/integration/test_execution_quality.py` |
| AI research: off by default, budget enforced, model output checked (strategy, parameters, timeframes), never promotes or trades; the request shape is pinned on the real SDK with a fake transport | `tests/integration/test_ai_research.py` |

The bug ↔ test map is in [BUG_HISTORY.md](BUG_HISTORY.md).
