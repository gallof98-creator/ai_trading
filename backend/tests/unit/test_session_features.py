"""Session and volume features (integration plan 3.2): hand-checked values and causality (no look-ahead)."""
import numpy as np
import pandas as pd
import pytest

from app.market_data.session_features import opening_range, rvol_time_of_day, session_vwap

NY = "America/New_York"


def minute_bars(days=8, start="2026-11-02 09:30", minutes=60, seed=1):
    """One hour of 1-minute regular-session bars per weekday, from 09:30 New York time."""
    rng = np.random.default_rng(seed)
    frames = []
    for d in pd.bdate_range(start[:10], periods=days):
        idx = pd.date_range(pd.Timestamp(f"{d.date()} 09:30", tz=NY), periods=minutes, freq="1min").tz_convert("UTC")
        close = 100 + np.cumsum(rng.normal(0, 0.1, minutes))
        frames.append(pd.DataFrame({"open": close, "high": close + 0.05, "low": close - 0.05, "close": close,
                                    "volume": rng.integers(100, 1000, minutes).astype(float)}, index=idx))
    return pd.concat(frames)


def test_opening_range_is_the_first_minutes_high_and_low_known_only_once_the_window_closed():
    df = minute_bars()
    out = opening_range(df, 15, tz=NY)
    day = df.index.tz_convert(NY).date == df.index.tz_convert(NY).date[0]
    first = df[day]
    assert out[day]["or_high"].iloc[:14].isna().all()                       # bars closing before 09:45: not known yet
    assert out[day]["or_high"].iloc[14] == pytest.approx(first["high"].iloc[:15].max())   # the 09:44 bar closes at 09:45
    assert out[day]["or_low"].iloc[30] == pytest.approx(first["low"].iloc[:15].min())
    assert out[day]["minutes_since_open"].iloc[0] == 1.0 and out[day]["minutes_since_open"].iloc[14] == 15.0


def test_session_vwap_and_relative_volume_by_time_of_day_by_hand():
    df = minute_bars(days=7)
    vwap = session_vwap(df, NY)
    typical = (df["high"] + df["low"] + df["close"]) / 3
    first3 = df.iloc[:3]
    assert vwap.iloc[2] == pytest.approx((typical.iloc[:3] * first3["volume"]).sum() / first3["volume"].sum())
    assert vwap.iloc[60] == pytest.approx(typical.iloc[60])                  # a new session starts again
    rvol = rvol_time_of_day(df, NY, sessions=20, min_sessions=5)
    assert rvol.iloc[: 5 * 60].isna().all()                                  # fewer than 5 earlier sessions: unknown
    same_minute = df["volume"].iloc[[0, 60, 120, 180, 240]]
    assert rvol.iloc[300] == pytest.approx(df["volume"].iloc[300] / same_minute.mean())


@pytest.mark.parametrize("feature", ["opening_range", "session_vwap", "rvol_time_of_day"])
def test_no_value_changes_when_later_bars_are_removed_or_altered(feature):
    df = minute_bars(days=8)
    fn = {"opening_range": lambda d: opening_range(d, 15, tz=NY), "session_vwap": lambda d: session_vwap(d, NY).to_frame(),
          "rvol_time_of_day": lambda d: rvol_time_of_day(d, NY).to_frame()}[feature]
    full = fn(df)
    for cut in (7 * 60 + 5, 7 * 60 + 20, 5 * 60 + 59):
        altered = df.copy()
        altered.iloc[cut:, :] *= 3.0                                         # the future is anything at all
        pd.testing.assert_frame_equal(fn(df.iloc[:cut]), full.iloc[:cut], check_freq=False)
        pd.testing.assert_frame_equal(fn(altered).iloc[:cut], full.iloc[:cut], check_freq=False)


def test_breakout_strength_and_range_width_in_atrs():
    from app.market_data.session_features import breakout_strength, range_width_atr

    hi, lo = pd.Series([10.0, 10.0, 10.0, np.nan]), pd.Series([8.0, 8.0, 8.0, np.nan])
    close = pd.Series([11.0, 9.0, 7.0, 12.0])
    assert breakout_strength(close, hi, lo).tolist()[:3] == [0.5, 0.0, -0.5] and np.isnan(breakout_strength(close, hi, lo).iloc[3])
    assert range_width_atr(hi, lo, pd.Series([1.0, 2.0, 0.0, 1.0])).tolist()[:2] == [2.0, 1.0]
