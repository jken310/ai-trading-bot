"""Backtest the rules on 4-hour bars.
  python backtest.py --mt5            download history from your MT5 terminal (saved to data/h4.csv), then test
  python backtest.py --csv data/h4.csv
  python backtest.py --synthetic      random prices: checks the code runs, says nothing about gold

Pessimistic by design: signal at bar close, entry at the NEXT open, stops fill at the open when price gaps past them,
and spread, slippage and overnight fees are always charged. NOT modelled: news blackout, daily limits, HALT."""
import argparse
import copy
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))  # find our own files from any folder
import risk  # noqa: E402
import strategy  # noqa: E402
from settings import BASE, fingerprint, load_config  # noqa: E402


def run(df, cfg, cost_mult=1.0, sig=None):
    """Returns (trades, equity). MT5 bars are BID prices: longs pay the spread on entry, shorts on exit."""
    s, r, b = cfg["strategy"], cfg["risk"], cfg["backtest"]
    sig = strategy.signals(df, s) if sig is None else sig
    o, h, l, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    sg, at, kind = sig["signal"].to_numpy(), sig["atr"].to_numpy(), sig["kind"].to_numpy()
    days = df.index.normalize().to_numpy().astype("datetime64[D]").astype(int)
    spread, slip = b["spread"] * cost_mult, b["slippage"] * cost_mult
    swap = {1: b["swap_long_pct_year"] * cost_mult / 36500, -1: b["swap_short_pct_year"] * cost_mult / 36500}
    cash, eq, trades, pos = float(b["start_balance"]), np.empty(len(df)), [], None

    for i in range(len(df)):
        # 1. enter at this open on the previous bar's signal
        if pos is None and i > 0 and sg[i - 1] != 0 and np.isfinite(at[i - 1]) and at[i - 1] > 0:
            side = int(sg[i - 1])
            entry = o[i] + spread + slip if side == 1 else o[i] - slip
            dist = s["stop_atr"] * at[i - 1]
            lots = risk.size(cash, dist * b["contract_size"], entry * b["contract_size"],
                             b["volume_step"], b["volume_min"], 1e9, r)
            if lots == 0:
                trades.append({"time": df.index[i], "side": side, "kind": kind[i - 1], "R": np.nan, "pnl": 0.0,
                               "skipped": True})
            else:
                pos = {"side": side, "entry": entry, "stop": strategy.initial_stop(side, entry, at[i - 1], s),
                       "best": entry, "oz": lots * b["contract_size"], "fees": 0.0, "i": i, "kind": kind[i - 1],
                       "risk": dist * lots * b["contract_size"]}
        if pos:
            side, ask = pos["side"], 0.0 if pos["side"] == 1 else spread
            # 2. overnight fee
            if i > pos["i"]:
                pos["fees"] += (days[i] - days[i - 1]) * swap[side] * pos["oz"] * o[i]
            # 3. stop: compare the worst price of the bar; gaps fill at the open
            worst = l[i] if side == 1 else h[i] + ask
            if (worst - pos["stop"]) * side <= 0:
                gap = i > pos["i"] and (o[i] + ask - pos["stop"]) * side < 0
                px = (o[i] + ask if gap else pos["stop"]) - side * slip
                pnl = (px - pos["entry"]) * side * pos["oz"] - pos["fees"]
                cash += pnl
                trades.append({"time": df.index[pos["i"]], "exit": df.index[i], "side": side, "kind": pos["kind"],
                               "entry": pos["entry"], "exit_price": px, "lots": pos["oz"] / b["contract_size"],
                               "R": pnl / pos["risk"], "pnl": pnl, "bars": i - pos["i"] + 1, "skipped": False})
                pos = None
            else:
                # 4. trail at the close, effective from the next bar
                pos["best"] = max(pos["best"], h[i]) if side == 1 else min(pos["best"], l[i])
                if np.isfinite(at[i]):
                    pos["stop"] = strategy.trail_stop(side, pos["stop"], pos["best"], at[i], s)
        eq[i] = cash + ((c[i] + ask - pos["entry"]) * side * pos["oz"] - pos["fees"] if pos else 0.0)
    cols = ["time", "exit", "side", "kind", "entry", "exit_price", "lots", "R", "pnl", "bars", "skipped"]
    return pd.DataFrame(trades, columns=cols), pd.Series(eq, index=df.index)


def curve_stats(eq):
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    ret = float((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1) * 100
    dd = float((1 - eq / eq.cummax()).max()) * 100
    daily = eq.groupby(eq.index.normalize()).last().pct_change().dropna()
    sharpe = float(daily.mean() / daily.std() * np.sqrt(252)) if len(daily) > 2 and daily.std() > 0 else 0.0
    return {"return_pct_year": ret, "max_drawdown_pct": dd, "return_over_dd": ret / dd if dd > 0 else 0.0, "sharpe": sharpe}


def trade_stats(tr):
    t = tr[~tr["skipped"].astype(bool)] if len(tr) else tr
    if t.empty:
        return {"trades": 0, "win_pct": 0.0, "avg_R": 0.0, "profit_factor": 0.0}
    gain, loss = t.loc[t["pnl"] > 0, "pnl"].sum(), -t.loc[t["pnl"] < 0, "pnl"].sum()
    return {"trades": len(t), "win_pct": float((t["pnl"] > 0).mean() * 100), "avg_R": float(t["R"].mean()),
            "profit_factor": float(gain / loss) if loss > 0 else float("inf")}


def verdict(full, hold, stressed, curve, hold_curve, bh, hold_bh, v):
    checks = {
        f"at least {v['min_trades']} trades": full["trades"] >= v["min_trades"],
        f"average result at least {v['min_avg_R']}R per trade": full["avg_R"] >= v["min_avg_R"],
        "still positive with doubled costs": stressed["avg_R"] > 0,
        "positive in the final holdout period": hold["avg_R"] > 0,
        "beats buy-and-hold after risk (Sharpe), full period": curve["sharpe"] > bh["sharpe"],
        "beats buy-and-hold after risk (Sharpe), holdout": hold_curve["sharpe"] > hold_bh["sharpe"],
    }
    return all(checks.values()), {k: bool(x) for k, x in checks.items()}


def variant(cfg, **kw):
    c = copy.deepcopy(cfg)
    c["strategy"].update(kw)
    return c


def line(name, t, c):
    print(f"{name:<30}{t['trades']:>7}{t['win_pct']:>7.1f}{t['avg_R']:>8.3f}{t['profit_factor']:>7.2f}"
          f"{c['return_pct_year']:>9.1f}{c['max_drawdown_pct']:>8.1f}{c['sharpe']:>8.2f}")


def report(df, cfg, save=True):
    s, b, v = cfg["strategy"], cfg["backtest"], cfg["validation"]
    levels = strategy.daily_levels(df, s)["trend"].notna()
    if not levels.any():
        raise SystemExit(f"Not enough history: need more than {s['trend_days']} days.")
    start = int(levels.to_numpy().argmax())  # measure everything, buy-and-hold included, after the warm-up
    sig = strategy.signals(df, s).iloc[start:]
    d = df.iloc[start:]
    cut = d.index[int(len(d) * (1 - v["holdout_frac"]))]
    head = f"{'':<30}{'trades':>7}{'win%':>7}{'avg R':>8}{'PF':>7}{'ret%/yr':>9}{'maxDD%':>8}{'Sharpe':>8}"

    tr, eq = run(d, cfg, sig=sig)
    tr2, eq2 = run(d, cfg, cost_mult=2.0, sig=sig)
    full, stressed, hold = trade_stats(tr), trade_stats(tr2), trade_stats(tr[tr["time"] >= cut])
    curve, hold_curve = curve_stats(eq), curve_stats(eq[eq.index >= cut])
    bh, hold_bh = curve_stats(d["close"]), curve_stats(d["close"][d.index >= cut])

    print(f"\n{len(d)} four-hour bars, {d.index[0]:%Y-%m-%d} to {d.index[-1]:%Y-%m-%d}. Holdout starts {cut:%Y-%m-%d}.\n")
    print(head)
    line("Baseline", full, curve)
    line("  before holdout", trade_stats(tr[tr["time"] < cut]), curve_stats(eq[eq.index < cut]))
    line("  holdout", hold, hold_curve)
    line("  doubled costs", stressed, curve_stats(eq2))
    for name, x in (("Buy and hold (no leverage)", bh), ("  holdout", hold_bh)):
        print(f"{name:<30}{'':>29}{x['return_pct_year']:>9.1f}{x['max_drawdown_pct']:>8.1f}{x['sharpe']:>8.2f}")

    print("\nNeighbouring settings (a real edge should not vanish here; do NOT pick the best row):")
    print(head)
    for name, kw in [("breakout only", {"use_pullback": False, "use_breakout": True}),
                     ("pullback only", {"use_breakout": False, "use_pullback": True}),
                     ("with shorts", {"allow_short": True})] + \
                    [(f"stop {a} / trail {t} ATR", {"stop_atr": a, "trail_atr": t}) for a in (2.0, 3.0) for t in (2.5, 3.5)]:
        c = variant(cfg, **kw)
        x, e = run(d, c, sig=strategy.signals(df, c["strategy"]).iloc[start:])
        line(name, trade_stats(x), curve_stats(e))

    limit = cfg["risk"]["max_drawdown_pct"]
    deep = eq[eq <= eq.cummax() * (1 - limit / 100)]
    print(f"\nThe bot's {limit}% drawdown halt would have " + (f"stopped it on {deep.index[0]:%Y-%m-%d}; results after that assume you restarted it."
          if len(deep) else "never fired."))
    done = tr[~tr["skipped"].astype(bool)]
    print("\nBy year (sum of R):  " + "  ".join(f"{y}:{x:+.1f}" for y, x in done.groupby(done["time"].dt.year)["R"].sum().items()))
    if len(done) >= 5:
        print(f"Best 5 trades made {done['R'].nlargest(5).sum():+.1f}R of the {done['R'].sum():+.1f}R total.")
    need = s["stop_atr"] * float(sig["atr"].iloc[-1]) * b["contract_size"] * b["volume_min"] / cfg["risk"]["risk_per_trade_pct"] * 100
    print(f"Smallest account that can take a trade today at {cfg['risk']['risk_per_trade_pct']}% risk: about {need:,.0f}. "
          f"Signals skipped as too small here: {int(tr['skipped'].astype(bool).sum())}.")

    ok, checks = verdict(full, hold, stressed, curve, hold_curve, bh, hold_bh, v)
    print("\nVALIDATION: " + ("PASSED (necessary, not proof of an edge)" if ok else "FAILED (live mode stays locked)"))
    for k, x in checks.items():
        print(f"  [{'ok' if x else 'NO'}] {k}")
    if save:
        (BASE / "results").mkdir(exist_ok=True)
        tr.to_csv(BASE / "results/trades.csv", index=False)
        eq.rename("equity").to_csv(BASE / "results/equity.csv")
        (BASE / "results/validation.json").write_text(json.dumps(
            {"passed": ok, "checks": checks, "fingerprint": fingerprint(cfg),
             "tested_at": dt.datetime.now(dt.timezone.utc).isoformat()}, indent=2))
    return ok


def synthetic(n=12000, seed=7):
    """Random walk with no edge in it."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2015-01-01", periods=n * 2, freq="4h")
    idx = idx[idx.day_of_week < 5][:n]
    c = 1500 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    o = np.r_[c[0], c[:-1]]
    w = np.abs(rng.normal(0, 0.002, (2, n))) * c
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + w[0], "low": np.minimum(o, c) - w[1], "close": c}, index=idx)


def drop_fake_history(df):
    """Brokers often pad old '4-hour' history with daily bars. Keep only what follows the last sparse stretch."""
    per_day = df.groupby(df.index.normalize()).size()
    sparse = per_day.rolling(20).median() < 4  # a normal gold day has 6 bars
    if sparse.any():
        start = sparse[sparse].index[-1] + pd.Timedelta(days=1)
        print(f"Dropped {int((df.index < start).sum())} bars before {start:%Y-%m-%d}: not genuine 4-hour data.")
        df = df[df.index >= start]
    return df


def load_csv(path):
    df = pd.read_csv(path, parse_dates=["time"]).set_index("time").sort_index()
    df = df[["open", "high", "low", "close"]].dropna()
    df = df[~df.index.duplicated(keep="last")]
    step = df.index.to_series().diff().median()
    if step != pd.Timedelta(hours=4):
        raise SystemExit(f"Expected 4-hour bars, got a typical spacing of {step}.")
    return drop_fake_history(df)


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--mt5", action="store_true")
    g.add_argument("--csv")
    g.add_argument("--synthetic", action="store_true")
    a, cfg = ap.parse_args(), load_config()
    if a.synthetic:
        print("SYNTHETIC random data. These numbers say nothing about gold.")
        report(synthetic(), cfg, save=False)
        return
    if a.mt5:
        from mt5_client import MT5Client
        cl = MT5Client(cfg)
        cl.connect()
        (BASE / "data").mkdir(exist_ok=True)
        cl.history().to_csv(BASE / "data/h4.csv")
        cl.shutdown()
    report(load_csv(BASE / "data/h4.csv" if a.mt5 else a.csv), cfg)


if __name__ == "__main__":
    main()
