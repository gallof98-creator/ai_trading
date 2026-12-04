"""Session and volume features (integration plan, section 3.2): session VWAP, relative volume by time of day, opening
range. One implementation, used by the strategies (re-exported by strategies/indicators.py) and by the research data hub
(datahub/features.py), so research and trading can never compute them differently. All causal: the value at a bar uses
that bar and earlier ones only (bars are indexed by their open time)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _bar_delta(index: pd.DatetimeIndex) -> pd.Timedelta:
    spacing = index.to_series().diff().dropna()
    return spacing.min() if len(spacing) else pd.Timedelta(minutes=1)


def session_vwap(df: pd.DataFrame, tz: str = "UTC") -> pd.Series:
    """Volume-weighted average price since the start of each session day (local date in `tz`), up to and including the
    bar. The vendor's bar VWAP is used where present, else the typical price (high + low + close) / 3."""
    local = df.index.tz_convert(tz)
    session = pd.Series(local.date, index=df.index)
    typical = (df["high"] + df["low"] + df["close"]) / 3
    price = df["vwap"].astype(float).fillna(typical) if "vwap" in df.columns else typical
    volume = df["volume"].astype(float)
    return (price * volume).groupby(session).cumsum() / volume.groupby(session).cumsum().replace(0, np.nan)


def rvol_time_of_day(df: pd.DataFrame, tz: str = "UTC", sessions: int = 20, min_sessions: int = 5) -> pd.Series:
    """Volume divided by the average volume of the same time of day over the previous `sessions` sessions (at least
    `min_sessions` of them): volume that is unusual for that moment of the day, not for the day as a whole."""
    local = df.index.tz_convert(tz)
    volume = df["volume"].astype(float)
    time_of_day = pd.Series(local.hour * 60 + local.minute, index=df.index)
    usual = volume.groupby(time_of_day).transform(lambda v: v.shift(1).rolling(sessions, min_periods=min(min_sessions, sessions)).mean())
    return volume / usual.replace(0, np.nan)


def opening_range(df: pd.DataFrame, minutes: int, tz: str = "America/New_York", session_open: str = "09:30") -> pd.DataFrame:
    """High and low of the first `minutes` of each session (bars indexed by their OPEN time). They are known only once
    the window has closed: before that, and on bars of a session without bars in the window, they are NaN.
    Also returns `minutes_since_open` measured at each bar's close."""
    delta = _bar_delta(df.index)
    local = df.index.tz_convert(tz)
    hh, mm = (int(x) for x in session_open.split(":"))
    opens = pd.DatetimeIndex([pd.Timestamp(d).tz_localize(tz) + pd.Timedelta(hours=hh, minutes=mm) for d in local.date]).tz_convert(df.index.tz)
    window_end = opens + pd.Timedelta(minutes=minutes)
    in_window = (df.index >= opens) & (df.index + delta <= window_end)
    session = pd.Series(local.date, index=df.index)
    hi = df["high"].where(in_window).groupby(session).transform("max")
    lo = df["low"].where(in_window).groupby(session).transform("min")
    known = (df.index + delta) >= window_end
    since = (df.index + delta - opens).total_seconds() / 60
    return pd.DataFrame({"or_high": hi.where(known), "or_low": lo.where(known), "minutes_since_open": since}, index=df.index)


def range_width_atr(or_high: pd.Series, or_low: pd.Series, atr: pd.Series) -> pd.Series:
    """Width of the opening range in ATRs: a narrow range breaks out more easily, a wide one has spent its move."""
    return (or_high - or_low) / atr.replace(0, np.nan)


def breakout_strength(close: pd.Series, or_high: pd.Series, or_low: pd.Series) -> pd.Series:
    """How far the close is beyond the opening range, in range widths: > 0 above the high, < 0 below the low, 0 inside."""
    width = (or_high - or_low).replace(0, np.nan)
    above, below = (close - or_high) / width, (close - or_low) / width
    return above.where(close > or_high, below.where(close < or_low, 0.0)).where(or_high.notna() & or_low.notna())
