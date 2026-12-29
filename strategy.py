"""The trading rules. The backtester and the live bot both call this file, so they cannot drift apart.

Signal at a bar's close: +1 if the close is above both the trend average and the N-day high, -1 for the
mirror image, else 0. Daily values come from COMPLETED days only, so nothing here can see the future."""
import numpy as np
import pandas as pd


def daily_bars(df):
    """Build daily bars from intraday ones. Short Sunday sessions are merged into Monday."""
    day = df.index.normalize()
    day = day.where(day.dayofweek != 6, day + pd.Timedelta(days=1))
    return df.groupby(day).agg({"open": "first", "high": "max", "low": "min", "close": "last"}), day


def atr(d, n):
    pc = d["close"].shift(1)
    tr = pd.concat([d["high"] - d["low"], (d["high"] - pc).abs(), (d["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def compute(df, s):
    """df: open/high/low/close with a datetime index of closed bars. Returns columns: signal, atr."""
    d, day = daily_bars(df)
    known = pd.DataFrame({"trend": d["close"].rolling(s["trend_days"]).mean(),
                          "hi": d["high"].rolling(s["breakout_days"]).max(),
                          "lo": d["low"].rolling(s["breakout_days"]).min(),
                          "atr": atr(d, s["atr_days"])}).shift(1)  # yesterday's values
    k = known.reindex(day).set_axis(df.index)
    c = df["close"]
    sig = np.where((c > k["trend"]) & (c > k["hi"]), 1, 0)
    if s["allow_short"]:
        sig = np.where((c < k["trend"]) & (c < k["lo"]), -1, sig)
    return pd.DataFrame({"signal": sig, "atr": k["atr"]}, index=df.index)


def trail_stop(side, best, atr_now, old_stop, s):
    """New stop, which may only ever move in the trade's favour."""
    new = best - side * s["trail_atr"] * atr_now
    return max(old_stop, new) if side == 1 else min(old_stop, new)


def entry_time_ok(ts, s):
    return not (ts.dayofweek == 4 and ts.hour >= s["no_new_trades_friday_hour"])


def bars_needed(s, tf_seconds):
    """History the live bot must load: enough days for the averages plus warm-up."""
    return int((s["trend_days"] + 150) * 86400 / tf_seconds)
