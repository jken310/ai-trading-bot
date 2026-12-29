"""Backtest the strategy and decide whether the bot may send orders.
  python backtest.py --mt5              history from your broker via MetaTrader 5 (Windows)
  python backtest.py --csv data/x.csv   MT5 bar export, or columns time,open,high,low,close
  python backtest.py --synthetic        random prices: checks the code runs, says nothing about gold

Deliberately pessimistic: signals fill at the NEXT bar's open; a gap through the stop fills at the worse
opening price; a stop is checked before the trailing stop is improved; spread, slippage, commission and
overnight financing are all charged. Prices are treated as bid prices, as in MT5 charts."""
import argparse
import datetime as dt
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd

import strategy
from risk import RiskManager
from settings import TF_SECONDS, load_config, validated_params

COLS = ["entry_time", "exit_time", "side", "entry", "exit", "lots", "R", "pnl"]


def simulate(df, cfg, cost_mult=1.0):
    """Returns (trades, equity). Trades too small to size at this balance get lots=0 but still count in R."""
    s, b = cfg["strategy"], cfg["backtest"]
    spread, slip = b["spread_price"] * cost_mult, b["slippage_price"] * cost_mult
    comm = b["commission_per_lot"] / b["contract_oz"] * cost_mult  # $ per oz
    swap = {1: b["swap_long_pct_year"], -1: b["swap_short_pct_year"]}
    swap = {k: v / 100 / 365 * (cost_mult if v > 0 else 1) for k, v in swap.items()}
    rm = RiskManager(cfg["risk"])
    info = SimpleNamespace(trade_tick_size=1.0, trade_tick_value=b["contract_oz"], volume_step=b["volume_step"],
                           volume_min=b["volume_min"], volume_max=1e9)
    ind = strategy.compute(df, s)
    sig, atr = ind["signal"].to_numpy(), ind["atr"].to_numpy()
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    days = df.index.normalize()
    balance, n, i, rows = float(b["initial_balance"]), len(df), 0, []
    equity = np.full(n, balance)

    while i < n - 1:
        side, k = int(sig[i]), i + 1
        if side == 0 or not atr[i] > 0 or not strategy.entry_time_ok(df.index[k], s):
            equity[i] = balance
            i += 1
            continue
        equity[i] = balance
        ask = spread if side == 1 else 0.0       # buys pay the spread on entry...
        exit_ask = spread if side == -1 else 0.0  # ...shorts pay it on exit
        entry = o[k] + ask + side * slip
        risk = s["stop_atr"] * atr[i]
        stop = entry - side * risk
        best, lots, exit_px = o[k], rm.lots(balance, risk, info), None
        oz = lots * b["contract_oz"]

        def net(px, j):  # result in $ per oz after all costs
            return side * (px - entry) - comm - entry * swap[side] * (days[j] - days[k]).days

        for j in range(k, n):
            worst = l[j] if side == 1 else h[j] + exit_ask
            if side * (worst - stop) <= 0:
                opening = o[j] + exit_ask
                exit_px = (min if side == 1 else max)(stop, opening) - side * slip
                break
            equity[j] = balance + oz * net(c[j] + exit_ask, j)
            best = max(best, h[j]) if side == 1 else min(best, l[j])
            stop = strategy.trail_stop(side, best, atr[j], stop, s)
        if exit_px is None:  # still open when the data ends: value it at the last close
            exit_px = c[j] + exit_ask - side * slip
        res = net(exit_px, j)
        balance += oz * res
        equity[j] = balance
        rows.append((df.index[k], df.index[j], side, entry, exit_px, lots, res / risk, oz * res))
        nxt = j + s["cooldown_bars"]
        equity[j:min(nxt, n)] = balance
        i = max(nxt, i + 1)
    equity[n - 1] = balance
    return pd.DataFrame(rows, columns=COLS), pd.Series(equity, index=df.index)


def stats(trades):
    if trades.empty:
        return {"trades": 0}
    r = trades["R"]
    gain, loss, cum = r[r > 0].sum(), -r[r < 0].sum(), np.r_[0, r.cumsum()]
    return {"trades": len(r), "win_rate": round(float((r > 0).mean()), 3), "avg_R": round(float(r.mean()), 3),
            "profit_factor": round(float(gain / loss), 2) if loss > 0 else None, "total_R": round(float(r.sum()), 1),
            "max_drawdown_R": round(float((np.maximum.accumulate(cum) - cum).max()), 1)}


def max_dd_pct(curve):
    return float((1 - curve / curve.cummax()).max() * 100)


def fold_stats(df, trades, cfg):
    """Split the tradable period into equal spans. No parameter is fitted, so every span is a separate check."""
    start = min(int(cfg["strategy"]["trend_days"] * 86400 / TF_SECONDS[cfg["timeframe"]]), len(df) - 1)
    edges = df.index[np.linspace(start, len(df) - 1, cfg["validation"]["folds"] + 1).astype(int)]
    out = []
    for n, (a, b) in enumerate(zip(edges[:-1], edges[1:]), 1):
        last = n == len(edges) - 1
        t = trades["entry_time"]
        out.append((a, b, stats(trades[(t >= a) & ((t <= b) if last else (t < b))])))
    return out


def verdict(base, stress, folds, v):
    reasons = []
    if base["trades"] < v["min_trades"]:
        reasons.append(f"only {base['trades']} trades (need {v['min_trades']})")
    if base["trades"]:
        if base["avg_R"] < v["min_avg_R"]:
            reasons.append(f"avg_R {base['avg_R']} is below {v['min_avg_R']}")
        if stress.get("avg_R", 0) <= 0:
            reasons.append("no profit left at 2x costs")
    good = sum(f.get("avg_R", 0) > 0 for _, _, f in folds) / len(folds)
    if good < v["min_positive_fold_frac"]:
        reasons.append(f"only {good:.0%} of periods profitable (need {v['min_positive_fold_frac']:.0%})")
    return reasons


def load_csv(path):
    df = pd.read_csv(path, sep=None, engine="python", encoding="utf-8-sig")
    df.columns = [c.strip("<> ").lower() for c in df.columns]
    if "date" in df and "time" in df:  # MT5 export
        df["time"] = df["date"].astype(str) + " " + df["time"].astype(str)
    df["time"] = pd.to_datetime(df["time"])
    return df.set_index("time")[["open", "high", "low", "close"]].astype(float)


def clean(df, tf_seconds):
    df = df[~df.index.duplicated()].sort_index()
    if len(df) < 2:
        raise SystemExit("Not enough price data.")
    if df.isna().any(axis=None) or (df <= 0).any(axis=None) or \
            (df["high"] < df[["open", "close", "low"]].max(axis=1)).any() or \
            (df["low"] > df[["open", "close"]].min(axis=1)).any():
        raise SystemExit("Price data has missing, non-positive or inconsistent values.")
    step = df.index.to_series().diff().median().total_seconds()
    if step != tf_seconds:
        raise SystemExit(f"Data is {step / 60:.0f}-minute bars but config timeframe is {tf_seconds / 60:.0f} minutes.")
    return df


def synthetic(n=20000, seed=0, freq="4h"):
    """Random walk with no trend and no edge, weekdays only."""
    idx = pd.date_range("2010-01-01", periods=n * 2, freq=freq)
    idx = idx[idx.dayofweek < 5][:n]
    rng = np.random.default_rng(seed)
    c = 2000 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    o = np.r_[2000, c[:-1]]
    w = np.abs(rng.normal(0, 0.002, (2, n))) * c
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + w[0], "low": np.minimum(o, c) - w[1], "close": c},
                        index=idx)


def report(df, cfg):
    trades, eq = simulate(df, cfg)
    stress, _ = simulate(df, cfg, cost_mult=2.0)
    base, st, folds = stats(trades), stats(stress), fold_stats(df, trades, cfg)
    print(f"\nData: {len(df)} bars, {df.index[0]} to {df.index[-1]}")
    print("R = result as a multiple of the amount risked, after costs\n")
    print("All trades  :", base)
    print("At 2x costs :", st)
    for side, name in ((1, "Longs only  :"), (-1, "Shorts only :")):
        print(name, stats(trades[trades["side"] == side]))
    print("\nBy period:")
    for a, b, f in folds:
        print(f"  {a:%Y-%m-%d} to {b:%Y-%m-%d}: {f}")

    start = cfg["backtest"]["initial_balance"]
    warm = strategy.compute(df, cfg["strategy"])["atr"].first_valid_index()
    hold = df.loc[warm:, "close"] if warm is not None else df["close"]
    print(f"\nAccount starting at {start:,.0f}, {cfg['risk']['risk_per_trade_pct']}% risk per trade:")
    print(f"  Bot         : {eq.iloc[-1] / start * 100 - 100:+.1f}%, worst drawdown {max_dd_pct(eq):.1f}%")
    print(f"  Buy and hold: {hold.iloc[-1] / hold.iloc[0] * 100 - 100:+.1f}%, worst drawdown {max_dd_pct(hold):.1f}%"
          " (unleveraged, no costs)")
    skipped = int((trades["lots"] == 0).sum())
    if skipped:
        print(f"  WARNING: {skipped} of {len(trades)} trades could not be taken: the smallest lot risks too much for "
              "this balance. The R figures above include them; the account result does not.")
    last_atr = strategy.compute(df, cfg["strategy"])["atr"].iloc[-1]
    if last_atr > 0:
        need = cfg["strategy"]["stop_atr"] * last_atr * cfg["backtest"]["contract_oz"] * \
            cfg["backtest"]["volume_min"] / (cfg["risk"]["risk_per_trade_pct"] / 100)
        print(f"  Balance needed for the smallest lot at the latest volatility: about {need:,.0f}")
    halt = eq[eq <= eq.cummax() * (1 - cfg["risk"]["max_drawdown_pct"] / 100)]
    if len(halt):
        print(f"  The live drawdown HALT would have stopped the bot on {halt.index[0]:%Y-%m-%d}; "
              "results after that date assume a restart.")
    reasons = verdict(base, st, folds, cfg["validation"])
    print("\nVALIDATION:", "FAILED - " + "; ".join(reasons) if reasons else "PASSED")
    print("Passing is not proof of an edge. Forward-test on demo before risking money.")
    return trades, {"passed": not reasons, "reasons": reasons, "params": validated_params(cfg), "stats": base,
                    "stress": st, "data": [str(df.index[0]), str(df.index[-1])],
                    "created": dt.datetime.now(dt.timezone.utc).isoformat()}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--seed", type=int, default=0, help="with --synthetic")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--csv")
    g.add_argument("--mt5", action="store_true")
    g.add_argument("--synthetic", action="store_true")
    a = ap.parse_args()
    cfg = load_config(a.config)
    tf = TF_SECONDS[cfg["timeframe"]]
    if a.csv:
        df = load_csv(a.csv)
    elif a.mt5:
        from mt5_client import MT5Client
        cl = MT5Client(cfg)
        cl.connect()
        df = cl.get_rates(cfg["backtest"]["history_bars"])
    else:
        print("!! RANDOM PRICES: these results say nothing about gold !!")
        df = synthetic(seed=a.seed, freq=f"{tf}s")
    trades, result = report(clean(df, tf), cfg)
    if a.synthetic:
        print("(random data: no validation file written)")
        return
    trades.to_csv("trades.csv", index=False)
    with open("validation.json", "w") as f:
        json.dump(result, f, indent=2)
    print("Saved trades.csv and validation.json")


if __name__ == "__main__":
    main()
