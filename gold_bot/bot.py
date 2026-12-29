"""Runs the rules on MetaTrader 5.
  python bot.py --check    read-only: shows account type, costs and today's signal, then exits
  python bot.py            start the bot

KILL file: the program stops; open trades keep their last stop at the broker but it no longer trails.
HALT file: no new trades; open trades are still managed. Written automatically at max drawdown."""
import argparse
import csv
import datetime as dt
import json
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # find our own files from any folder
import news  # noqa: E402
import risk  # noqa: E402
import strategy  # noqa: E402
from settings import BASE, fingerprint, load_config  # noqa: E402

LIVE_PHRASE = "I_ACCEPT_THE_RISK"


class GoldBot:
    def __init__(self, cfg, client, base=BASE):
        self.cfg, self.cl, self.base = cfg, client, base
        self.cl.connect()
        self.login = self.cl.account().login
        self.guard()
        self.events = self.load_news()
        self.bar, self.pending, self.closed_at = None, None, None
        try:
            self.state = json.loads((base / "state.json").read_text())
        except (OSError, ValueError):
            self.state = {}
        logging.info("Started: %s mode=%s dry_run=%s", cfg["symbol"], cfg["mode"], cfg["dry_run"])

    # ---- locks ----
    def guard(self):
        """Checked at start and again every cycle, in case someone switches account in the terminal."""
        if self.cl.account().login != self.login:
            raise SystemExit("The terminal switched to another account. Stopping.")
        if self.cfg["mode"] == "demo":
            if not self.cl.is_demo():
                raise SystemExit("mode is demo but this is NOT a demo account. Stopping.")
        else:
            if os.getenv("GOLDBOT_CONFIRM_LIVE") != LIVE_PHRASE:
                raise SystemExit(f"Live mode needs the environment variable GOLDBOT_CONFIRM_LIVE={LIVE_PHRASE}.")
            try:
                v = json.loads((self.base / "results/validation.json").read_text())
            except (OSError, ValueError):
                v = {}
            if not v.get("passed") or v.get("fingerprint") != fingerprint(self.cfg):
                raise SystemExit("Live mode needs a PASSED backtest of exactly this config. Run backtest.py.")

    def load_news(self):
        try:
            ev = news.load_events(self.base / self.cfg["news"]["events_file"])
        except (OSError, ValueError, KeyError) as e:
            raise SystemExit(f"Cannot read the news calendar: {e}")
        if not news.upcoming(ev, self.now_utc()):
            msg = "news/events.csv has no upcoming events, so the news blackout cannot protect you."
            if not self.cfg["dry_run"]:
                raise SystemExit(msg + " Fill it in first.")
            logging.warning(msg)
        return ev

    @staticmethod
    def now_utc():
        return dt.datetime.now(dt.timezone.utc)

    def halted(self):
        return (self.base / "HALT").exists()

    # ---- drawdown ----
    def check_drawdown(self):
        eq, key = self.cl.account().equity, str(self.login)
        peak = max(self.state.get(key, 0.0), eq)
        if peak != self.state.get(key):
            self.state[key] = peak
            (self.base / "state.json").write_text(json.dumps(self.state))
        if risk.drawdown_breached(eq, peak, self.cfg["risk"]) and not self.halted():
            why = f"equity {eq:.2f} fell {self.cfg['risk']['max_drawdown_pct']}% below its peak {peak:.2f}"
            (self.base / "HALT").write_text(why)
            logging.critical("HALT: %s. No new trades.", why)

    # ---- open trades ----
    def manage(self, df, atr_value):
        """Move trailing stops once per closed bar."""
        s = self.cfg["strategy"]
        for p in self.cl.positions():
            side = self.cl.side_of(p)
            since = df[df.index >= df.index[df.index.searchsorted(self.ts(p.time), side="right") - 1]] \
                if self.ts(p.time) >= df.index[0] else df
            if self.ts(p.time) >= df.index[-1] + dt.timedelta(hours=4):
                since = df.iloc[0:0]  # opened in the bar still forming
            best = p.price_open
            if len(since):
                best = max(best, since["high"].max()) if side == 1 else min(best, since["low"].min())
            old = p.sl or strategy.initial_stop(side, p.price_open, atr_value, s)
            new = round(strategy.trail_stop(side, old, best, atr_value, s), self.cl.info().digits)
            if p.sl and new == p.sl:
                continue
            t, i = self.cl.tick(), self.cl.info()
            price = t.bid if side == 1 else t.ask
            crossed = (price - new) * side <= i.trade_stops_level * i.point
            act = "close (price already past the stop)" if crossed else f"stop {p.sl} -> {new}"
            if self.cfg["dry_run"]:
                logging.info("DRY RUN %s: %s", p.ticket, act)
                continue
            res = self.cl.close(p) if crossed else self.cl.move_stop(p, new)
            logging.log(logging.INFO if self.cl.ok(res) else logging.ERROR, "%s: %s -> %s", p.ticket, act, res)
            if not self.cl.ok(res):
                raise RuntimeError("stop update failed")  # cycle() retries on the next pass
            if crossed:
                self.closed_at = self.ts(t.time)

    @staticmethod
    def ts(seconds):
        return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).replace(tzinfo=None)

    # ---- entries ----
    def try_enter(self, sig):
        """Returns (action, reason, retry)."""
        cl, r, side = self.cl, self.cfg["risk"], sig["side"]
        t, acct, positions = cl.tick(), cl.account(), cl.positions()
        late = (self.ts(t.time) - sig["bar_open"]).total_seconds() / 60
        if late > r["entry_window_min"]:
            return "none", f"signal expired ({late:.0f} min after the bar opened)", False
        block = news.blackout(self.events, self.now_utc(), self.cfg["news"])
        if block:
            return "none", block, False
        if not self.cfg["dry_run"] and not news.upcoming(self.events, self.now_utc()):
            return "none", "news calendar has run out; update news/events.csv", False
        day = cl.today(t.time)
        exits = [x for x in (self.closed_at, self.ts(day["last_exit"]) if day["last_exit"] else None) if x]
        if exits and max(exits) >= sig["bar_open"]:
            return "none", "a trade closed in this candle; the backtest waits for the next one", False
        ok, why = risk.can_trade(r, equity=acct.equity, day_pnl=day["pnl"] + sum(p.profit + p.swap for p in positions),
                                 open_positions=len(positions), trades_today=day["entries"],
                                 consec_losses=day["consec_losses"], halted=self.halted())
        if not ok:
            return "none", why, False
        if t.ask - t.bid > r["max_spread"]:
            return "none", f"spread too wide ({t.ask - t.bid:.2f})", True

        i, price = cl.info(), t.ask if side == 1 else t.bid
        dist = self.cfg["strategy"]["stop_atr"] * sig["atr"]
        if dist <= i.trade_stops_level * i.point:
            return "none", "stop closer than the broker allows", False
        loss = cl.loss_per_lot(side, price, dist)
        lots = risk.size(acct.equity, loss, loss * price / dist, i.volume_step, i.volume_min, i.volume_max, r)
        if lots == 0:
            return "none", (f"account too small: {i.volume_min} lots would risk {loss * i.volume_min:.2f}, "
                            f"limit is {acct.equity * r['risk_per_trade_pct'] / 100:.2f}"), False
        stop = strategy.initial_stop(side, price, sig["atr"], self.cfg["strategy"])
        name, detail = "BUY" if side == 1 else "SELL", f"{lots} lots at {price:.2f}, stop {stop:.2f}, risk {loss * lots:.2f}"
        if self.cfg["dry_run"]:
            return "DRY_RUN_" + name, detail, False
        self.guard()
        res = cl.open(side, lots, stop)
        return (name, detail, False) if cl.ok(res) else ("ORDER_FAILED", str(res), False)

    def log_decision(self, row):
        (self.base / "logs").mkdir(exist_ok=True)
        path = self.base / "logs/decisions.csv"
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)
        logging.info("%s", row)

    # ---- loop ----
    def cycle(self):
        self.guard()
        self.check_drawdown()
        cur = self.cl.current_bar_time()
        if cur != self.bar:
            df = self.cl.bars()
            last = strategy.signals(df, self.cfg["strategy"]).iloc[-1]
            self.manage(df, float(last["atr"]))
            first, self.bar, self.pending = self.bar is None, cur, None
            side = int(last["signal"])
            if first:
                logging.info("Watching. The first entry can come after the next 4-hour bar closes.")
            elif side == 0:
                self.log_decision({"bar": cur, "signal": 0, "kind": "", "action": "none", "reason": "no signal"})
            else:
                self.pending = {"side": side, "kind": last["kind"], "atr": float(last["atr"]), "bar_open": cur}
        if self.pending:
            sig, self.pending = self.pending, None  # cleared first: an error can never lead to a duplicate order
            action, why, retry = self.try_enter(sig)
            if retry:
                self.pending = sig
            else:
                self.log_decision({"bar": sig["bar_open"], "signal": sig["side"], "kind": sig["kind"],
                                   "action": action, "reason": why})

    def run(self):
        errors = 0
        while not (self.base / "KILL").exists():
            try:
                self.cycle()
                errors = 0
            except Exception:
                errors += 1
                logging.exception("Error %d", errors)
                time.sleep(min(60, 5 * errors))
                try:
                    self.cl.shutdown()
                    self.cl.connect()
                except Exception:
                    logging.exception("Reconnect failed")
            time.sleep(self.cfg["poll_seconds"])
        logging.warning("KILL file found: stopped. Open trades keep their last stop at the broker.")


def check(cfg, cl):
    cl.connect()
    i, t, df = cl.info(), cl.tick(), cl.bars()
    last, lv = strategy.signals(df, cfg["strategy"]).iloc[-1], strategy.daily_levels(df, cfg["strategy"]).iloc[-1]
    dist = cfg["strategy"]["stop_atr"] * float(last["atr"])
    loss = cl.loss_per_lot(1, t.ask, dist) * i.volume_min
    print(f"Account type:       {'demo' if cl.is_demo() else 'NOT DEMO (the bot will refuse in demo mode)'}")
    print(f"Algo trading:       {'enabled' if cl.trading_enabled() else 'disabled (needed only for dry_run: false)'}")
    print(f"Contract:           {i.trade_contract_size} oz per lot, smallest trade {i.volume_min}")
    print(f"Spread now:         {t.ask - t.bid:.2f}")
    print(f"Swap long / short:  {i.swap_long} / {i.swap_short} (broker swap mode {i.swap_mode})")
    print(f"Last close:         {df['close'].iloc[-1]:.2f}, 200-day average {lv['trend']:.2f}, 20-day high {lv['hi']:.2f}")
    print(f"Signal now:         {int(last['signal'])} {last['kind']}")
    print(f"Smallest trade risks {loss:.2f}, so it needs equity of about {loss / cfg['risk']['risk_per_trade_pct'] * 100:,.0f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a, cfg = ap.parse_args(), load_config()
    from mt5_client import MT5Client
    if a.check:
        check(cfg, MT5Client(cfg))
        return
    (BASE / "logs").mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[
        logging.StreamHandler(), RotatingFileHandler(BASE / "logs/bot.log", maxBytes=2_000_000, backupCount=5)])
    bot = GoldBot(cfg, MT5Client(cfg))
    if not cfg["dry_run"] and not bot.cl.trading_enabled():
        raise SystemExit("Enable the 'Algo Trading' button in MT5 first.")
    try:
        bot.run()
    except KeyboardInterrupt:
        logging.warning("Stopped by you. Open trades keep their last stop at the broker.")


if __name__ == "__main__":
    main()
