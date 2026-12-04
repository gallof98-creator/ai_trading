# Known limitations

These are accepted or not yet fixed. Each states its consequence and whether a fix is planned
([AUDIT_AND_PLAN.md](AUDIT_AND_PLAN.md)).

## Data and research

- **Survivorship bias.** The stock universe is today's most active stocks. Backtests exclude companies that disappeared,
  so results are optimistic to an unknown degree. A fix needs a delisted-securities source; none is planned.
- **No demonstrated edge.** Most setups fail walk-forward validation.
  - The crypto exit study (`docs/report-crypto-exits.md`) shows gross about −0.10R and costs about 0.45R per trade on
    hourly crypto.
  - No exit rule changes that by more than 0.08R.
- **News filter is live only.** It is not in backtests, so validated results do not include it.
- **Fundamentals** come from SEC XBRL (point in time). There is no Finnhub fundamentals source.

## Execution

- **Soft exits depend on the platform running.**
  - Crypto at Alpaca and fractional shares have no resting stop at the broker.
  - Stops are watched on live prices: streamed, or polled every 0.75–4 s.
  - If the platform is down, those positions are unprotected. A critical alert is raised when no price arrives.
- **Gaps.** A stop can fill far beyond its level, both in backtest (at the open) and live.
- **Backtest stop fills are idealised.** A stop fills at its level plus half the spread and 1 bp. Live soft stops fill at
  market after the trigger price was seen. Live slippage against the planned level is now measured on each trade
  (`slippage_r`), but the backtest does not yet use it (plan P2-1).
- **Order lookups.** An order with an unknown outcome blocks new entries on its instrument until the broker answers.
- **Dust.** Coins below the smallest order (one lot, or Alpaca's per-pair minimum when larger) stay at the broker after a
  close. They are written off from the books, not sold.

## Measurement

- Evidence level and exit slippage are recorded only on trades closed from 30 November 2026. Earlier trades show
  "unknown" and cannot be reclassified reliably.
- Exit slippage is measured for stop and take-profit exits only. Strategy-signal exits have no planned level.
- The count of refused closes (P1-1) is kept in memory. A restart starts it over.
- The persisted state keeps the last 5,000 trades in the runtime blob. The `fills` table keeps all fills.

- Execution quality (requested price, signal price, send and first-fill times) is recorded only on orders from 4 December
  2026. The send time is the platform's wall clock when the order leaves; the first-fill time is the broker's fill
  timestamp, so the latency includes any clock difference between the two.

## Portfolio factors

- Sectors come from the SEC industry code (SIC), US stocks only, mapped to broad sectors by an approximate table
  (`risk/factors.py`). ETFs, crypto and non-US stocks have no sector and are not counted by the sector limit.
- Betas need stored daily bars of the stock and of each benchmark (ETF:SPY, ETF:QQQ). Without them the stock counts with
  `beta_default` (1.0), and the Autopilot report says which benchmark has no bars.
- Backtests and the validation do not apply the portfolio-factor limits (they judge one setup at a time).

## AI research engine

- The budget is checked before a call starts: one call can overshoot it by at most its own cost (input of the source plus
  `max_tokens` of output). Prices per token are settings, not read from Anthropic: update them if the model's price changes.
- A hypothesis that no registered strategy expresses stays in research with a description of the code to build. The
  platform never generates and runs strategy code.
- Links are not fetched (no scraping): the AI reads only the notes written with the link.
- Validation of a hypothesis tunes the strategy's parameters with the usual grid; the paper's parameters are kept in the
  experiment's spec for comparison, not imposed.

## Corporate actions

- Stock splits are recognised from the broker's position (whole ratio on the quantity and the average price), not from
  a corporate-actions feed. A split on an instrument the platform does not hold changes nothing in the books, but the
  stored price history must be split-adjusted by the data source (Alpaca bars are requested with `adjustment=all`).
- Dividends, spin-offs, mergers and symbol changes are not modelled.

## Venue rules not modelled

- **Alpaca's minimum order value for crypto** ("cost basis must be >= minimal amount of order 10", seen 6 times on
  DOGE entries). It is not checked locally: the order check has no price. Entries below it are refused by Alpaca, and
  a position worth less than it cannot be closed there. That case is escalated by `close_retry_limit`, and the dust
  rule applies only up to `dust_max_value`.

## Validation costs

- **Spread and slippage are flat.** The validation uses the risk settings' spread and slippage for every instrument
  (default 5 + 5 bps). Real spreads differ by instrument: a small crypto pair can be much wider than BTC. A
  per-instrument spread estimate (for example from live quotes) is not implemented.
- **Sizing assumes a different commission.** Position sizing still assumes `est_commission_bps` (risk settings),
  not the venue's fee schedule.
- **The drift check assumes a single regime.** It assumes that live trades come from the same distribution as the
  validation's unseen-data trades. A regime change shows up as "below", and the check cannot tell it apart from
  overfitting.

## Architecture

- `execution/runtime.py` (about 1,700 lines) and `execution/engine.py` (about 1,060 lines) concentrate many
  responsibilities behind one lock. There are no correctness defects known from this, but it makes changes riskier
  (plan P3-1).
- The ECB rate feed is parsed with the standard XML parser (low risk: expat does not resolve external entities).
