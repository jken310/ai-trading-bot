"""Trade journal: reads the account's history from MetaTrader 5 and writes a dashboard. Never sends orders.
  python journal.py             build results/journal.html and open it
  python journal.py --watch     keep it up to date every minute
  python journal.py --sample    made-up trades, needs no MT5"""
import argparse
import datetime as dt
import json
import os
import random
import sys
import time
import webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # find our own files from any folder
from settings import BASE, load_config  # noqa: E402

WATCH_SECONDS = 60
# MT5's fixed enum values, so this file also runs where the MetaTrader5 package cannot be installed
BUY, SELL, ENTRY_IN = 0, 1, 0
REASONS = {0: "Desktop", 1: "Mobile", 2: "Web", 3: "Robot", 4: "Stop loss", 5: "Take profit", 6: "Margin stop-out"}


def source_of(magics, reason, bot_magic):
    if bot_magic in magics:
        return "This bot"
    return "By hand" if reason in (0, 1, 2) else "Other"


def build_trades(deals, stops, open_ids, bot_magic, risk_of):
    """One row per fully closed position. Commission, swap and fees are included in net."""
    groups = {}
    for d in deals:
        if d.type in (BUY, SELL) and d.position_id:  # skips deposits, withdrawals and credits
            groups.setdefault(d.position_id, []).append(d)
    out = []
    for pid, ds in groups.items():
        ds.sort(key=lambda d: (d.time_msc, d.ticket))
        ins, outs = [d for d in ds if d.entry == ENTRY_IN], [d for d in ds if d.entry != ENTRY_IN]
        if pid in open_ids or not ins or not outs:
            continue
        first, last = ins[0], outs[-1]
        side, lots = 1 if first.type == BUY else -1, sum(d.volume for d in ins)
        entry = sum(d.price * d.volume for d in ins) / lots
        net = sum(d.profit + d.commission + d.swap + d.fee for d in ds)
        stop = stops.get(first.order)
        # with several entries, the first order's stop does not describe the whole trade
        risk = risk_of(first.symbol, side, lots, entry, stop) if stop and len(ins) == 1 else None
        out.append({"id": pid, "symbol": first.symbol, "side": side, "lots": round(lots, 4),
                    "opened": first.time, "closed": last.time, "entry": entry,
                    "exit": sum(d.price * d.volume for d in outs) / sum(d.volume for d in outs),
                    "costs": round(sum(d.commission + d.swap + d.fee for d in ds), 2), "net": round(net, 2),
                    "R": round(net / risk, 3) if risk else None,
                    "source": source_of({d.magic for d in ins}, first.reason, bot_magic),
                    "why": REASONS.get(last.reason, "Other")})
    return sorted(out, key=lambda t: (t["closed"], t["id"]))


def collect(cfg, cl):
    """Everything the page needs, from an already connected client."""
    a = cl.account()
    deals, stops, pos = cl.journal()
    trades = build_trades(deals, stops, {p.identifier for p in pos}, cfg["magic"], cl.risk_of)
    return {"account": f"{'Demo' if cl.is_demo() else 'Not a demo'} account on {a.server}", "currency": a.currency,
            "balance": a.balance, "trades": trades, "sample": False,
            "open": [{"symbol": p.symbol, "side": 1 if p.type == BUY else -1, "lots": p.volume, "opened": p.time,
                      "entry": p.price_open, "price": p.price_current, "stop": p.sl or None,
                      "net": round(p.profit + p.swap, 2),
                      "source": source_of({p.magic}, p.reason, cfg["magic"])} for p in pos]}


def from_mt5(cfg, cl):
    cl.connect(need_symbol=False)
    try:
        return collect(cfg, cl)
    finally:
        cl.shutdown()


def sample(n=90, seed=11):
    """Random results, only to show what the page looks like."""
    rng, now, trades = random.Random(seed), int(time.time()), []
    t = now - 400 * 86400
    for i in range(n):
        t += int(rng.uniform(2, 9.5) * 86400)
        opened, closed = t, t + int(rng.uniform(0.2, 5) * 86400)
        if closed > now:
            break
        gold, bot, side = rng.random() < 0.75, rng.random() < 0.6, 1 if rng.random() < 0.7 else -1
        r = rng.uniform(0.3, 4.5) if rng.random() < 0.38 else -rng.uniform(0.6, 1.08)
        risk, lots = rng.uniform(40, 60), rng.choice([0.01, 0.02]) if gold else rng.choice([0.1, 0.2])
        entry = rng.uniform(3900, 4500) if gold else rng.uniform(1.05, 1.18)
        net = round(r * risk, 2)
        trades.append({"id": i + 1, "symbol": "GOLD#" if gold else "EURUSD", "side": side, "lots": lots,
                       "opened": opened, "closed": closed, "entry": entry,
                       "exit": entry + side * net / lots / (100 if gold else 100000), "costs": -round(rng.uniform(0.2, 3), 2),
                       "net": net, "R": round(r, 3), "source": "This bot" if bot else "By hand",
                       "why": "Stop loss" if r < 0 or bot else rng.choice(["Mobile", "Desktop", "Take profit"])})
    trades.sort(key=lambda x: x["closed"])
    return {"account": "Made-up account", "currency": "USD", "balance": 10000 + sum(x["net"] for x in trades),
            "trades": trades, "sample": True,
            "open": [{"symbol": "GOLD#", "side": 1, "lots": 0.01, "opened": now - 90000, "entry": 4310.5, "price": 4342.1,
                      "stop": 4265.0, "net": 31.6, "source": "This bot"}]}


def page(data, refresh=0):
    data = {**data, "generated": int(time.time()), "refresh": refresh}
    text = json.dumps(data, allow_nan=False).replace("<", "\\u003c")  # a symbol name can never end the script tag
    return (BASE / "journal_template.html").read_text(encoding="utf-8").replace("__JOURNAL_DATA__", text)


def write_page(data, path, refresh=0):
    html = page(data, refresh)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, path)  # the browser never sees a half-written page


def main():
    ap = argparse.ArgumentParser(description="Read-only trade journal.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--watch", action="store_true", help="update every minute until Ctrl+C")
    g.add_argument("--sample", action="store_true", help="made-up trades, needs no MT5")
    ap.add_argument("--no-open", action="store_true", help="do not open the browser")
    a = ap.parse_args()
    path = BASE / ("results/journal_sample.html" if a.sample else "results/journal.html")
    if a.sample:
        data = sample()
    else:
        from mt5_client import MT5Client
        cfg = load_config()
        cl = MT5Client(cfg)
        try:
            data = from_mt5(cfg, cl)
        except RuntimeError as e:
            raise SystemExit(str(e))
    write_page(data, path, WATCH_SECONDS if a.watch else 0)
    print(f"{len(data['trades'])} closed trades, {len(data['open'])} open. Saved {path}")
    if not a.no_open:
        webbrowser.open(path.as_uri())
    try:
        while a.watch:
            time.sleep(WATCH_SECONDS)
            try:
                write_page(from_mt5(cfg, cl), path, WATCH_SECONDS)
            except (RuntimeError, OSError) as e:  # MT5 restarting, or the file briefly locked: keep the last page
                print(f"{dt.datetime.now():%H:%M} not updated: {e}")
    except KeyboardInterrupt:
        print("Stopped updating. The last page stays in the results folder.")


if __name__ == "__main__":
    main()
