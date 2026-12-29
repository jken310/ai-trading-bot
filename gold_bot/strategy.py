"""The trading rules. The backtester and the live bot both use this file, so they cannot drift apart.
Input: 4-hour bars (open, high, low, close) indexed by bar OPEN time. Each row only uses data known at its close."""
import numpy as np
import pandas as pd


def atr(df, period):
    prev = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()


def daily_levels(df, s):
    """200-day average and 20-day high/low from COMPLETED days only, mapped onto the 4-hour bars."""
    day = df.index.normalize()
    weekday = df.index.day_of_week < 5  # some brokers have a short Sunday session; it is not a full day
    d = df[weekday].groupby(day[weekday]).agg({"high": "max", "low": "min", "close": "last"})
    levels = pd.DataFrame({"trend": d["close"].rolling(s["trend_days"]).mean(),
                           "hi": d["high"].rolling(s["breakout_days"]).max(),
                           "lo": d["low"].rolling(s["breakout_days"]).min()}).shift(1)
    out = levels.reindex(day, method="ffill")
    out.index = df.index
    return out


def signals(df, s):
    """DataFrame with 'signal' (1 buy, -1 sell, 0 nothing), 'kind' and 'atr' at each bar close."""
    lv, c, prev = daily_levels(df, s), df["close"], df["close"].shift()
    fast = c.ewm(span=s["pullback_fast"], min_periods=s["pullback_fast"], adjust=False).mean()
    slow = c.ewm(span=s["pullback_slow"], min_periods=s["pullback_slow"], adjust=False).mean()
    pf, ps = fast.shift(), slow.shift()

    up, down = c > lv["trend"], c < lv["trend"]
    brk_long = up & (c > lv["hi"]) & (prev <= lv["hi"])
    brk_short = down & (c < lv["lo"]) & (prev >= lv["lo"])
    pb_long = up & (fast > slow) & (prev <= pf) & (prev >= ps) & (c > fast)
    pb_short = down & (fast < slow) & (prev >= pf) & (prev <= ps) & (c < fast)
    if not s["use_breakout"]:
        brk_long, brk_short = brk_long & False, brk_short & False
    if not s["use_pullback"]:
        pb_long, pb_short = pb_long & False, pb_short & False

    sig = (brk_long | pb_long).astype(int)
    if s["allow_short"]:
        sig = sig - (brk_short | pb_short).astype(int)
    kind = np.where(brk_long | brk_short, "breakout", "pullback")
    return pd.DataFrame({"signal": sig, "kind": np.where(sig != 0, kind, ""), "atr": atr(df, s["atr_period"])},
                        index=df.index)


def initial_stop(side, entry, atr_value, s):
    return entry - side * s["stop_atr"] * atr_value


def trail_stop(side, stop, best_price, atr_value, s):
    """Trail behind the best price since entry. The stop only ever moves in the trade's favour."""
    new = best_price - side * s["trail_atr"] * atr_value
    return max(stop, new) if side == 1 else min(stop, new)
