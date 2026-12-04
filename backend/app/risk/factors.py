"""Portfolio factors for the risk engine (integration plan 3.5): the sector of a US stock from its SEC industry code (SIC),
and its beta to market benchmarks from stored daily bars.

The SIC is the free sector source the SEC publishes with every company's filing index. It predates the sector schemes
used by index providers, so the mapping below to broad sectors is an approximation, kept as data and documented: a
semiconductor maker (3674) and a software house (7372) both land in Technology, which the 2-digit SIC groups would split.
An industry code outside every range below is reported as its 2-digit SIC major group, never guessed.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

# (first SIC, last SIC, sector). The first matching range wins, so narrower ranges come before the wider ones they cut.
SIC_SECTORS: tuple[tuple[int, int, str], ...] = (
    (1200, 1399, "Energy"), (2900, 2999, "Energy"), (4610, 4619, "Energy"),
    (2830, 2836, "Health Care"), (3840, 3851, "Health Care"), (5047, 5047, "Health Care"), (5122, 5122, "Health Care"),
    (8000, 8099, "Health Care"),
    (2840, 2844, "Consumer Staples"), (2000, 2199, "Consumer Staples"), (5140, 5149, "Consumer Staples"),
    (5400, 5499, "Consumer Staples"), (5900, 5912, "Consumer Staples"),
    (3570, 3579, "Technology"), (3660, 3679, "Technology"), (3820, 3829, "Technology"), (7370, 7379, "Technology"),
    (3600, 3629, "Technology"), (3690, 3699, "Technology"),
    (4800, 4899, "Communication"), (2710, 2799, "Communication"), (7810, 7819, "Communication"),
    (4900, 4999, "Utilities"),
    (6500, 6599, "Real Estate"), (6798, 6798, "Real Estate"),
    (6000, 6799, "Financials"),
    (3710, 3716, "Consumer Discretionary"), (2300, 2399, "Consumer Discretionary"), (3140, 3149, "Consumer Discretionary"),
    (3630, 3659, "Consumer Discretionary"), (5200, 5999, "Consumer Discretionary"), (7000, 7099, "Consumer Discretionary"),
    (7900, 7999, "Consumer Discretionary"), (2510, 2599, "Consumer Discretionary"), (3940, 3949, "Consumer Discretionary"),
    (1000, 1099, "Materials"), (1400, 1499, "Materials"), (2600, 2699, "Materials"), (2800, 2899, "Materials"),
    (3200, 3399, "Materials"),
    (1500, 1799, "Industrials"), (3400, 3569, "Industrials"), (3580, 3599, "Industrials"), (3700, 3799, "Industrials"),
    (4000, 4799, "Industrials"), (8700, 8748, "Industrials"), (7380, 7389, "Industrials"),
)


def sector_from_sic(sic: str | int | None) -> str | None:
    """Broad sector of an SEC industry code; None when there is no code."""
    try:
        code = int(str(sic).strip())
    except (TypeError, ValueError):
        return None
    for lo, hi, name in SIC_SECTORS:
        if lo <= code <= hi:
            return name
    return f"SIC {code // 100:02d}"


def beta(asset_close: pd.Series, bench_close: pd.Series, lookback: int, min_points: int) -> float | None:
    """Beta of daily returns to a benchmark's, over the last `lookback` common days; None with fewer than `min_points`
    common returns or a flat benchmark. Only closes up to the last common date are used (nothing from the future)."""
    joined = pd.concat([asset_close.rename("a"), bench_close.rename("b")], axis=1, join="inner").sort_index()
    returns = joined.pct_change().dropna().tail(lookback)
    if len(returns) < min_points:
        return None
    var = float(np.var(returns["b"].to_numpy(), ddof=1))
    if not np.isfinite(var) or var <= 0:
        return None
    return float(np.cov(returns["a"].to_numpy(), returns["b"].to_numpy(), ddof=1)[0, 1] / var)
