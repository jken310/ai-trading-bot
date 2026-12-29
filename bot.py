"""Live loop. Each time a bar closes: update the trailing stop, then look for an entry.
KILL file = stop now (positions keep their broker-side stop). HALT file = written on max drawdown; blocks
restarts until you delete it. Every decision is appended to logs/decisions.csv."""
import argparse
import csv
import datetime as dt
import json
import logging
import os
import time
from logging.handlers import RotatingFileHandler

import pandas as pd

import strategy
from news_calendar import NewsCalendar
from risk import RiskManager
from settings import load_config, validated_params

LIVE_PHRASE = "I_ACCEPT_THE_RISK"


def setup_logging():
    os.makedirs("logs", exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[
        logging.StreamHandler(), RotatingFileHandler("logs/bot.log", maxBytes=2_000_000, backupCount=5)])


def log_decision(row):
    os.makedirs("logs", exist_ok=True)
    path = "logs/decisions.csv"
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


class GoldBot:
    def __init__(self, cfg, client=None):
        self.cfg, self.s, self.dry = cfg, cfg["strategy"], cfg["dry_run"]
        for name in ("HALT", "KILL"):
            if os.path.exists(name):
                raise SystemExit(f"{name} file exists. Review the account, then delete it to restart.")
        self.require(self.validation_problem())
        if client is None:
            from mt5_client import MT5Client
            client = MT5Client(cfg)
        self.cl = client
        self.cl.connect()
        self.guard_account()
        if not self.cl.trading_allowed():
            self.require("algo trading is disabled in the MT5 terminal (enable the 'Algo Trading' button)")
        self.rm = RiskManager(cfg["risk"])
        self.news = self.load_news()
        self.bar, self.trail_due = None, True  # trail_due: catch up stops missed while the bot was off
        logging.info("Started %s %s mode=%s dry_run=%s", cfg["symbol"], cfg["timeframe"], cfg["mode"], self.dry)

    # ---- startup checks ---------------------------------------------------------------------
    def require(self, problem):
        """A problem stops the bot, unless it is only logging decisions."""
        if problem and not self.dry:
            raise SystemExit(f"Refusing to place orders: {problem}")
        if problem:
            logging.warning("dry_run, continuing despite: %s", problem)

    def validation_problem(self):
        try:
            with open("validation.json") as f:
                v = json.load(f)
        except (OSError, ValueError):
            return "no backtest result found (run backtest.py on your broker's history)"
        if v.get("params") != validated_params(self.cfg):
            return "strategy settings changed since the backtest (run backtest.py again)"
        if v.get("passed") is not True:
            return "the backtest FAILED validation: " + "; ".join(v.get("reasons", []))
        return None

    def guard_account(self):
        """Runs at start, after every reconnect and right before every order."""
        if self.cfg["mode"] == "live":
            if os.getenv("GOLDBOT_CONFIRM_LIVE") != LIVE_PHRASE:
                raise SystemExit(f"Live mode requires env GOLDBOT_CONFIRM_LIVE={LIVE_PHRASE}.")
        elif not self.cl.is_demo():
            raise SystemExit("Config says demo but the connected account is NOT a demo account. Stopping.")

    def now_utc(self):
        return dt.datetime.now(dt.timezone.utc)

    def load_news(self):
        if not self.cfg["news"]["enabled"]:
            logging.warning("News blackout is OFF.")
            return None
        try:
            news = NewsCalendar(self.cfg["news"])
        except (OSError, ValueError, KeyError) as e:
            self.require(f"cannot read the news calendar: {e!r}")
            return None
        if not news.upcoming(self.now_utc()):
            self.require("news/events.csv has no upcoming events (fill it in, or set news.enabled: false)")
        return news

    # ---- drawdown halt ----------------------------------------------------------------------
    def check_drawdown(self):
        """Peak equity is stored per account, so switching accounts doesn't trigger a false halt."""
        acct = self.cl.account()
        try:
            with open("state.json") as f:
                peaks = json.load(f)
        except FileNotFoundError:
            peaks = {}
        old = peaks.get(str(acct.login), 0.0)
        peak = max(old, acct.equity)
        if peak != old:
            peaks[str(acct.login)] = peak
            with open("state.json.tmp", "w") as f:
                json.dump(peaks, f)
            os.replace("state.json.tmp", "state.json")
        if not self.rm.drawdown_breached(acct.equity, peak):
            return False
        why = f"equity {acct.equity:.2f} is {self.cfg['risk']['max_drawdown_pct']}% or more below peak {peak:.2f}"
        logging.critical("HALT: %s", why)
        with open("HALT", "w") as f:
            f.write(why + "\n")
        for p in self.cl.positions():
            if not any(self.close(p, "max drawdown") for _ in range(3)):
                logging.critical("COULD NOT CLOSE %s. Close it by hand in MT5.", p.ticket)
        return True

    # ---- open positions ---------------------------------------------------------------------
    def close(self, p, reason):
        logging.info("Closing %s (%s)%s", p.ticket, reason, " [dry_run, not sent]" if self.dry else "")
        if self.dry:
            return True
        res = self.cl.close(p)
        if not self.cl.ok(res):
            logging.error("Close failed: %s", res)
        return self.cl.ok(res)

    def trail(self, df, atr_now):
        """Returns True once every stop is up to date; otherwise it is retried on the next cycle."""
        done = True
        for p in self.cl.positions():
            side, info, tick = self.cl.side_of(p), self.cl.info(), self.cl.tick()
            # The bar containing the entry counts in full, as it does in the backtest.
            opened = df.index[df.index > pd.to_datetime(p.time - self.cl.tf_seconds, unit="s")]
            held = df.loc[opened]
            if held.empty or not atr_now > 0:
                continue
            best = held["high"].max() if side == 1 else held["low"].min()
            old = p.sl or p.price_open - side * self.s["stop_atr"] * atr_now  # restore a missing stop
            new = round(strategy.trail_stop(side, best, atr_now, old, self.s), info.digits)
            price = tick.bid if side == 1 else tick.ask
            if (price - new) * side <= 0:
                done &= self.close(p, "price is already past the trailing stop")
            elif not p.sl or (new - p.sl) * side >= info.point:
                logging.info("Stop for %s: %s -> %s%s", p.ticket, p.sl, new, " [dry_run, not sent]" if self.dry else "")
                if not self.dry and not self.cl.ok(res := self.cl.modify_sl(p, new)):
                    logging.error("Stop update failed, will retry: %s", res)
                    done = False
        return done

    # ---- entries ----------------------------------------------------------------------------
    def blocked(self, df, tick, info, acct):
        """Reason not to enter now, or None."""
        late = tick.time - int(self.bar.timestamp())
        if late > self.cfg["max_entry_delay_min"] * 60:
            return f"signal is {late // 60} min old"
        if not strategy.entry_time_ok(self.bar, self.s):
            return "no new trades late Friday"
        if self.news and (why := self.news.block(self.now_utc())):
            return why
        hist, pos = self.cl.history(), self.cl.positions()
        if hist["last_exit"] is not None and (df.index > hist["last_exit"]).sum() < self.s["cooldown_bars"]:
            return "cooldown after last exit"
        ok, why = self.rm.can_trade(
            balance=acct.balance, day_pnl=hist["pnl"] + sum(p.profit + p.swap for p in pos), open_positions=len(pos),
            trades_today=hist["entries"], spread_price=tick.ask - tick.bid, consec_losses=hist["consec_losses"])
        return None if ok else why

    def try_enter(self, df, ind):
        side, atr_now = int(ind["signal"].iloc[-1]), float(ind["atr"].iloc[-1])
        tick, info, acct = self.cl.tick(), self.cl.info(), self.cl.account()
        action, why = "none", "no signal"
        if not atr_now > 0 or len(df) < 0.6 * strategy.bars_needed(self.s, self.cl.tf_seconds):
            side, why = 0, f"not enough price history ({len(df)} bars)"
        elif side:
            stop = self.s["stop_atr"] * atr_now
            lots = self.rm.lots(acct.balance, stop, info)
            name = "BUY" if side == 1 else "SELL"
            why = self.blocked(df, tick, info, acct)
            if why:
                pass
            elif lots <= 0:
                why = f"balance too small: the smallest lot risks more than {self.cfg['risk']['risk_per_trade_pct']}%"
            elif stop <= info.trade_stops_level * info.point:
                why = "stop closer than the broker allows"
            elif self.dry:
                action, why = f"DRY_RUN_{name}", f"lots={lots} stop_distance={stop:.2f}"
            else:
                self.guard_account()
                res = self.cl.send(side, lots, stop)
                action, why = (name, f"lots={lots} stop_distance={stop:.2f}") if self.cl.ok(res) else \
                    ("ORDER_FAILED", str(res))
        row = {"bar": df.index[-1], "close": df["close"].iloc[-1], "signal": side, "atr": round(atr_now, 2),
               "action": action, "reason": why, "balance": acct.balance, "equity": acct.equity}
        logging.info("%s signal=%+d -> %s (%s)", row["bar"], side, action, why)
        log_decision(row)
        return row

    # ---- main loop --------------------------------------------------------------------------
    def cycle(self):
        """One pass. Returns False when the bot must stop."""
        if self.check_drawdown():
            return False
        bar = self.cl.forming_bar_time()
        first, new_bar = self.bar is None, bar != self.bar
        self.trail_due |= new_bar
        if not self.trail_due:
            return True
        df = self.cl.get_rates(strategy.bars_needed(self.s, self.cl.tf_seconds))
        if df.index[-1] >= bar:
            return True  # a bar closed between the two calls; the next cycle picks it up
        ind = strategy.compute(df, self.s)
        self.bar = bar
        self.trail_due = not self.trail(df, float(ind["atr"].iloc[-1]))
        if new_bar and not first:  # never enter on the bar that was in progress at startup
            if self.news and not self.news.upcoming(self.now_utc()):
                logging.warning("News calendar has run out: blackouts are NOT active. Update news/events.csv")
            self.try_enter(df, ind)
        return True

    def run(self):
        errors = 0
        while not (os.path.exists("KILL") or os.path.exists("HALT")):
            try:
                if not self.cycle():
                    break
                errors = 0
            except Exception:
                errors += 1
                logging.exception("cycle error #%d", errors)
                if errors >= 10:
                    logging.critical("Too many errors in a row; stopping.")
                    break
                time.sleep(min(60, 5 * errors))
                try:
                    self.cl.reconnect()
                    self.guard_account()
                except Exception:
                    logging.exception("reconnect failed")
            time.sleep(self.cfg["poll_seconds"])
        logging.warning("Bot stopped. Any open position keeps its last stop, but the stop no longer trails.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    cfg = load_config(ap.parse_args().config)
    setup_logging()
    try:
        GoldBot(cfg).run()
    except KeyboardInterrupt:
        logging.warning("Stopped by user. Any open position keeps its last stop, but the stop no longer trails.")


if __name__ == "__main__":
    main()
