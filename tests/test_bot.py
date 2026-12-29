"""Run from the project folder: python -m unittest discover -s tests -v"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import backtest  # noqa: E402
import strategy  # noqa: E402
from bot import GoldBot  # noqa: E402
from news_calendar import NewsCalendar  # noqa: E402
from risk import RiskManager  # noqa: E402
from settings import load_config, validate, validated_params  # noqa: E402


def config(free=False, **strat):
    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    cfg["strategy"].update(strat)
    cfg["news"]["enabled"] = False
    if free:
        cfg["backtest"].update(spread_price=0, slippage_price=0, commission_per_lot=0, swap_long_pct_year=0,
                               swap_short_pct_year=0, volume_min=1e-6, volume_step=1e-6)
    return cfg


class TempDir(unittest.TestCase):
    def setUp(self):
        old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, old)


class TestStrategy(unittest.TestCase):
    def test_no_lookahead(self):
        df, s = backtest.synthetic(3000), config()["strategy"]
        full = strategy.compute(df, s)
        for cut in (2000, 2001, 2003, 2500):
            pd.testing.assert_series_equal(full.iloc[cut - 1], strategy.compute(df.iloc[:cut], s).iloc[-1])

    def test_direction(self):
        idx = pd.date_range("2024-01-01", periods=2400, freq="4h")
        up = pd.Series(np.linspace(1000, 2000, 2400), idx)
        for c, want in ((up, 1), (3000 - up, -1)):
            df = pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c})
            self.assertEqual(strategy.compute(df, config()["strategy"])["signal"].iloc[-1], want)
        self.assertEqual(strategy.compute(df, config(allow_short=False)["strategy"])["signal"].iloc[-1], 0)

    def test_stop_never_loosens(self):
        s = config()["strategy"]
        self.assertEqual(strategy.trail_stop(1, 110, 1, 105, s), 107)
        self.assertEqual(strategy.trail_stop(1, 110, 5, 105, s), 105)
        self.assertEqual(strategy.trail_stop(-1, 90, 1, 95, s), 93)
        self.assertEqual(strategy.trail_stop(-1, 90, 5, 95, s), 95)


class TestBacktest(unittest.TestCase):
    def run_case(self, rows, side=1, cfg=None, start="2024-01-02"):
        """Signal on bar 0, ATR fixed at 2 -> stop 5 away, trail 6 away."""
        df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float,
                          index=pd.date_range(start, periods=len(rows), freq="4h"))
        ind = pd.DataFrame({"signal": [side] + [0] * (len(rows) - 1), "atr": 2.0}, index=df.index)
        with patch.object(strategy, "compute", return_value=ind):
            return backtest.simulate(df, cfg or config(free=True))

    FLAT = (100, 100, 100, 100)

    def test_enters_next_open_and_stops_at_minus_one_R(self):
        tr, eq = self.run_case([self.FLAT, (102, 103, 96, 98), self.FLAT])
        self.assertEqual((tr["entry"][0], tr["exit"][0]), (102, 97))
        self.assertAlmostEqual(tr["R"][0], -1)
        self.assertAlmostEqual(eq.iloc[-1], 9950, places=1)  # 0.5% of 10,000

    def test_gap_through_stop_fills_at_worse_open(self):
        tr, _ = self.run_case([self.FLAT, self.FLAT, (90, 91, 89, 90)])
        self.assertAlmostEqual(tr["R"][0], -2)

    def test_trailing_stop_only_acts_on_following_bars(self):
        tr, _ = self.run_case([self.FLAT, (100, 120, 100, 119), (118, 119, 110, 112)])
        self.assertAlmostEqual(tr["exit"][0], 114)  # 120 - 6, although bar 1 itself traded lower than that

    def test_short_is_mirror_image(self):
        tr, _ = self.run_case([self.FLAT, (100, 100, 80, 81), (82, 90, 81, 88)], side=-1)
        self.assertAlmostEqual(tr["exit"][0], 86)
        self.assertAlmostEqual(tr["R"][0], 14 / 5)

    def test_every_cost_is_charged_for_both_sides(self):
        cfg = config(free=True)
        cfg["backtest"].update(spread_price=0.5, slippage_price=0.1, commission_per_lot=10,
                               swap_long_pct_year=36.5, swap_short_pct_year=36.5)
        for side in (1, -1):  # flat price for 6 more bars = one night held
            tr, _ = self.run_case([self.FLAT] * 8, side=side, cfg=cfg)
            self.assertAlmostEqual(tr["R"][0] * 5, -(0.5 + 0.2 + 0.1 + 0.1), places=2)

    def test_no_entry_late_friday(self):
        tr, _ = self.run_case([self.FLAT] * 4, start="2024-01-05 16:00")
        self.assertTrue(tr.empty)

    def test_unaffordable_trade_has_no_effect_on_account(self):
        cfg = config(free=True)
        cfg["backtest"]["volume_min"] = 1.0
        tr, eq = self.run_case([self.FLAT, (102, 103, 96, 98), self.FLAT], cfg=cfg)
        self.assertEqual((tr["lots"][0], eq.iloc[-1]), (0, 10000))

    def test_equity_matches_trades(self):
        tr, eq = backtest.simulate(backtest.synthetic(6000), config(free=True))
        self.assertGreater(len(tr), 5)
        self.assertAlmostEqual(eq.iloc[-1], 10000 + tr["pnl"].sum())

    def test_mt5_export_and_wrong_timeframe(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.csv")
            with open(p, "w") as f:
                f.write("<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"
                        "2024.01.02\t00:00:00\t1\t2\t0.5\t1.5\t9\t0\t3\n2024.01.02\t04:00:00\t1\t2\t0.5\t1.5\t9\t0\t3\n")
            df = backtest.load_csv(p)
        self.assertEqual(df.index[1], pd.Timestamp("2024-01-02 04:00"))
        backtest.clean(df, 14400)
        with self.assertRaises(SystemExit):
            backtest.clean(df, 3600)


class TestRisk(TempDir):
    INFO = NS(trade_tick_size=0.01, trade_tick_value=1.0, volume_step=0.01, volume_min=0.01, volume_max=100)
    OK = dict(balance=10000, day_pnl=0, open_positions=0, trades_today=0, spread_price=0.3, consec_losses=0)

    def test_sizing(self):
        rm = RiskManager(config()["risk"])
        self.assertEqual(rm.lots(10000, 5.0, self.INFO), 0.1)
        self.assertEqual(rm.lots(10000, 5.1, self.INFO), 0.09)      # rounds down
        self.assertEqual(rm.lots(10000, 100.0, self.INFO), 0.0)     # never rounds up to the minimum lot
        self.assertEqual(rm.lots(1e9, 5.0, self.INFO), 1.0)         # max_lots
        self.assertEqual(rm.lots(10000, float("nan"), self.INFO), 0.0)

    def test_gates(self):
        rm = RiskManager(config()["risk"])
        self.assertTrue(rm.can_trade(**self.OK)[0])
        for bad in ({"day_pnl": -200}, {"open_positions": 1}, {"trades_today": 2}, {"spread_price": 0.9},
                    {"consec_losses": 3}):
            self.assertFalse(rm.can_trade(**{**self.OK, **bad})[0], bad)
        open("KILL", "w").close()
        self.assertFalse(rm.can_trade(**self.OK)[0])

    def test_config_refuses_reckless_risk(self):
        cfg = config()
        cfg["risk"]["risk_per_trade_pct"] = 5
        with self.assertRaises(SystemExit):
            validate(cfg)


class FakeBroker:
    """Replays bars. `at` = index of the bar in progress. Stops are filled inside bars like a real broker."""
    tf_seconds = 14400

    def __init__(self, df, demo=True):
        self.df, self.demo, self.at = df, demo, len(df) - 1
        self.pos, self.exits, self.sent, self.closed = [], [], [], []
        self.balance = self.equity = 1e6
        self.fail_modify = False

    def connect(self): pass
    def trading_allowed(self): return True
    def is_demo(self): return self.demo
    def account(self): return NS(login=1, balance=self.balance, equity=self.equity)
    def info(self): return NS(digits=8, point=1e-8, trade_stops_level=0, trade_tick_size=0.01, trade_tick_value=1.0,
                              volume_step=0.01, volume_min=0.01, volume_max=100)
    def forming_bar_time(self): return self.df.index[self.at]
    def get_rates(self, n): return self.df.iloc[max(0, self.at - n):self.at]
    def positions(self): return list(self.pos)
    def side_of(self, p): return p.side
    def ok(self, res): return res == "OK"

    def tick(self):
        o = self.df["open"].iloc[self.at]
        return NS(time=int(self.df.index[self.at].timestamp()) + 1, bid=o, ask=o)

    def history(self):
        return {"pnl": 0.0, "entries": 0, "consec_losses": 0, "last_exit": self.exits[-1][0] if self.exits else None}

    def send(self, side, lots, dist):
        t = self.tick()
        self.sent.append((self.df.index[self.at], side))
        self.pos = [NS(ticket=len(self.sent), side=side, price_open=t.ask, sl=t.ask - side * dist, tp=0.0,
                       volume=lots, profit=0.0, swap=0.0, time=t.time)]
        return "OK"

    def _exit(self, px):
        self.exits.append((self.df.index[self.at], px))
        self.pos = []

    def close(self, p):
        self.closed.append(p.ticket)
        self._exit(self.tick().bid)
        return "OK"

    def modify_sl(self, p, sl):
        if self.fail_modify:
            return "REJECTED"
        p.sl = sl
        return "OK"

    def play_bar(self):
        if self.pos:
            p, b = self.pos[0], self.df.iloc[self.at]
            if (p.side == 1 and b.low <= p.sl) or (p.side == -1 and b.high >= p.sl):
                self._exit((min if p.side == 1 else max)(p.sl, b.open))


def trending(n=2400):
    idx = pd.date_range("2023-01-02", periods=n, freq="4h")
    idx = idx[idx.dayofweek < 5]
    idx = idx[: np.flatnonzero(idx.dayofweek == 2)[-1]]  # finish midweek
    c = pd.Series(np.linspace(1500, 2500, len(idx)), idx)
    return pd.DataFrame({"open": c, "high": c + 2, "low": c - 2, "close": c + 1})


class TestBotFlow(TempDir):
    def make(self, dry=False, passed=True, demo=True, mode="demo", df=None, cfg=None):
        cfg = cfg or config()
        cfg.update(dry_run=dry, mode=mode)
        if passed is not None:
            with open("validation.json", "w") as f:
                json.dump({"passed": passed, "reasons": ["test"], "params": validated_params(cfg)}, f)
        broker = FakeBroker(trending() if df is None else df, demo)
        return GoldBot(cfg, client=broker), broker

    def step(self, bot, br):
        """Start one bar back, then let a new bar open."""
        br.at -= 1
        self.assertTrue(bot.cycle())
        self.assertEqual(br.sent, [])  # never enters on the bar in progress at startup
        br.at += 1
        bot.cycle()

    def test_enters_once_per_bar(self):
        bot, br = self.make()
        self.step(bot, br)
        bot.cycle()
        self.assertEqual([s for _, s in br.sent], [1])

    def test_dry_run_never_sends(self):
        bot, br = self.make(dry=True, passed=False)
        self.step(bot, br)
        self.assertEqual(br.sent, [])
        self.assertEqual(pd.read_csv("logs/decisions.csv")["action"].iloc[-1], "DRY_RUN_BUY")

    def test_refuses_without_passing_backtest(self):
        for passed in (None, False):
            with self.assertRaises(SystemExit):
                self.make(passed=passed)

    def test_refuses_when_settings_changed_after_backtest(self):
        self.make()
        with self.assertRaises(SystemExit):
            self.make(passed=None, cfg=config(stop_atr=1.0))

    def test_account_guards(self):
        with self.assertRaises(SystemExit):
            self.make(demo=False)
        with patch.dict(os.environ):
            os.environ.pop("GOLDBOT_CONFIRM_LIVE", None)
            with self.assertRaises(SystemExit):
                self.make(demo=False, mode="live")

    def test_switch_to_real_account_is_caught_before_order(self):
        bot, br = self.make()
        br.demo = False
        with self.assertRaises(SystemExit):
            self.step(bot, br)
        self.assertEqual(br.sent, [])

    def test_drawdown_halts_closes_and_blocks_restart(self):
        bot, br = self.make()
        self.step(bot, br)
        br.equity *= 0.89
        self.assertFalse(bot.cycle())
        self.assertEqual(br.closed, [1])
        with self.assertRaises(SystemExit):
            self.make()

    def test_late_signal_and_small_balance_are_skipped(self):
        bot, br = self.make()
        late = br.tick()
        late.time += 3 * 3600
        with patch.object(br, "tick", lambda: late):
            self.step(bot, br)
        self.assertEqual(br.sent, [])
        bot, br = self.make()
        br.balance = 100
        self.step(bot, br)
        self.assertEqual(br.sent, [])

    def test_failed_stop_update_is_retried(self):
        bot, br = self.make()
        self.step(bot, br)
        br.pos[0].time -= 86400 * 3
        br.pos[0].sl, br.fail_modify, bot.trail_due = 1000.0, True, True
        bot.cycle()
        self.assertEqual(br.pos[0].sl, 1000.0)
        br.fail_modify = False
        bot.cycle()
        self.assertGreater(br.pos[0].sl, 2000)

    def test_news(self):
        cfg = config()
        cfg["news"]["enabled"] = True
        os.makedirs("news")
        with open("news/events.csv", "w") as f:
            f.write("time_utc,title,impact\n")
        with self.assertRaises(SystemExit):
            self.make(cfg=cfg)  # empty calendar
        now = dt.datetime.now(dt.timezone.utc)
        with open("news/events.csv", "a") as f:
            f.write(f"{now + dt.timedelta(minutes=20):%Y-%m-%dT%H:%M:%SZ},US CPI,high\n")
        cal = NewsCalendar(cfg["news"])
        self.assertIn("US CPI", cal.block(now))
        self.assertIsNone(cal.block(now - dt.timedelta(hours=1)))
        bot, br = self.make(cfg=cfg)
        self.step(bot, br)
        self.assertEqual(br.sent, [])

    def test_live_bot_makes_the_same_trades_as_the_backtest(self):
        df, cfg = backtest.synthetic(6000, seed=3), config(free=True)
        trades, _ = backtest.simulate(df, cfg)
        bot, br = self.make(df=df, cfg=cfg)
        start = 2500  # after both have full history
        br.at = start
        with patch("bot.log_decision"), patch("bot.logging"):
            for br.at in range(start, len(df)):
                bot.cycle()
                br.play_bar()
        want = trades[trades["entry_time"] > br.sent[0][0]]
        got = [(t, s, x[0], x[1]) for (t, s), x in zip(br.sent, br.exits)][1:]
        self.assertGreater(len(got), 5)
        for (t, side, out, px), w in zip(got, want.itertuples()):
            self.assertEqual((t, side, out), (w.entry_time, w.side, w.exit_time))
            self.assertAlmostEqual(px, w.exit, places=2)


if __name__ == "__main__":
    unittest.main()
