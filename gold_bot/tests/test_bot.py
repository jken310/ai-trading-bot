"""python -m unittest discover -s tests -v     (from the gold_bot folder; needs no MT5)"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backtest  # noqa: E402
import bot as botmod  # noqa: E402
import news  # noqa: E402
import risk  # noqa: E402
import strategy  # noqa: E402
from settings import fingerprint, load_config, validate  # noqa: E402

UTC = dt.timezone.utc
BAR = pd.Timestamp("2024-03-05 12:00")


def bars(rows, start="2024-01-01"):
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.date_range(start, periods=len(rows), freq="4h"))


class TestStrategy(unittest.TestCase):
    def test_no_lookahead(self):
        s, df = {**load_config()["strategy"], "allow_short": True}, backtest.synthetic(4000)
        full = strategy.signals(df, s)
        self.assertGreater((full["signal"] != 0).sum(), 20)
        for n in range(1500, 1512):  # every position within a day
            pd.testing.assert_frame_equal(full.iloc[:n], strategy.signals(df.iloc[:n], s))

    def test_long_only_above_trend(self):
        s, df = load_config()["strategy"], backtest.synthetic(6000)
        sig, trend = strategy.signals(df, s)["signal"], strategy.daily_levels(df, s)["trend"]
        self.assertTrue((sig >= 0).all())
        self.assertTrue((df["close"] > trend)[sig == 1].all())

    def test_trail_never_loosens(self):
        s = {"trail_atr": 3.0}
        self.assertEqual(strategy.trail_stop(1, 95, 100, 1, s), 97)
        self.assertEqual(strategy.trail_stop(1, 98, 100, 5, s), 98)
        self.assertEqual(strategy.trail_stop(-1, 105, 100, 1, s), 103)


class TestBacktest(unittest.TestCase):
    def go(self, rows, side=1, **costs):
        cfg = load_config()
        cfg["backtest"].update(spread=0, slippage=0, swap_long_pct_year=0, swap_short_pct_year=0, **{})
        cfg["backtest"].update(costs)
        df = bars(rows)
        sig = pd.DataFrame({"signal": 0, "kind": "", "atr": 2.0}, index=df.index)  # stop 5 away, trail 6
        sig.iloc[0, 0] = side
        return backtest.run(df, cfg, sig=sig)

    def test_stop_loss_is_one_R(self):
        tr, eq = self.go([(100, 100, 100, 100), (100, 101, 94, 96), (96, 96, 96, 96)])
        self.assertAlmostEqual(tr["R"].iloc[0], -1)
        self.assertAlmostEqual(eq.iloc[-1], 100000 + tr["pnl"].iloc[0])
        self.assertLessEqual(-tr["pnl"].iloc[0], 500)  # 0.5% of 100k

    def test_gap_fills_at_open_not_at_stop(self):
        tr, _ = self.go([(100, 100, 100, 100), (100, 101, 99, 100), (90, 91, 89, 90)])
        self.assertAlmostEqual(tr["R"].iloc[0], -2)

    def test_trailing_locks_in_profit(self):
        tr, _ = self.go([(100, 100, 100, 100), (100, 120, 99, 119), (119, 119, 113, 115)])  # best 120, stop 114
        self.assertAlmostEqual(tr["exit_price"].iloc[0], 114)

    def test_short(self):
        tr, _ = self.go([(100, 100, 100, 100), (100, 101, 80, 81), (81, 87, 81, 85)], side=-1)  # best 80, stop 86
        self.assertAlmostEqual(tr["R"].iloc[0], 14 / 5)

    def test_costs_are_charged(self):
        rows = [(100, 100, 100, 100), (100, 101, 94, 96), (96, 96, 96, 96)]
        self.assertLess(self.go(rows, slippage=0.5)[0]["R"].iloc[0], -1)
        flat = [(100, 100, 100, 100)] * 13
        self.assertLess(self.go(flat, swap_long_pct_year=6)[1].iloc[-1], 100000)
        self.assertLess(self.go(flat, spread=0.4)[1].iloc[-1], 100000)

    def test_daily_bars_posing_as_4h_are_dropped(self):
        good = backtest.synthetic(1200)
        old = good.iloc[:300].copy()
        old.index = pd.bdate_range(end=good.index[0] - pd.Timedelta(days=1), periods=300)
        with patch("builtins.print"):
            out = backtest.drop_fake_history(pd.concat([old, good]))
        self.assertGreaterEqual(out.index[0], good.index[0])
        self.assertGreater(len(out), 1050)

    def test_random_data_fails_validation(self):
        with patch("builtins.print"):
            self.assertFalse(backtest.report(backtest.synthetic(), load_config(), save=False))


class TestRisk(unittest.TestCase):
    R = load_config()["risk"]

    def test_size(self):
        self.assertEqual(risk.size(10000, 500, 4000, 0.01, 0.01, 100, self.R), 0.1)       # $50 at risk
        self.assertEqual(risk.size(10000, 510, 4000, 0.01, 0.01, 100, self.R), 0.09)      # rounds down
        self.assertEqual(risk.size(1000, 9000, 400000, 0.01, 0.01, 100, self.R), 0.0)     # too small -> no trade
        self.assertEqual(risk.size(10000, 1, 400000, 0.01, 0.01, 100, self.R), 0.12)      # leverage cap

    def test_gates(self):
        ok = dict(equity=10000, day_pnl=0, open_positions=0, trades_today=0, consec_losses=0, halted=False)
        self.assertTrue(risk.can_trade(self.R, **ok)[0])
        for bad in ({"day_pnl": -200}, {"open_positions": 1}, {"trades_today": 2}, {"consec_losses": 3}, {"halted": True}):
            self.assertFalse(risk.can_trade(self.R, **{**ok, **bad})[0], bad)

    def test_config_rejects_reckless_risk(self):
        cfg = load_config()
        cfg["risk"]["risk_per_trade_pct"] = 5
        with self.assertRaises(SystemExit):
            validate(cfg)


class FakeClient:
    """Stands in for MT5."""
    def __init__(self, demo=True, equity=100000.0, spread=0.3, positions=()):
        self.demo, self.equity, self.spread, self.pos = demo, equity, spread, list(positions)
        self.login, self.bar, self.minutes = 1, BAR, 1
        self.opened, self.closed, self.moved, self.last_exit = [], [], [], 0
        self.df = bars([(2000, 2010, 1990, 2000)] * 60, start=BAR - pd.Timedelta(hours=240))

    def connect(self): pass
    def shutdown(self): pass
    def account(self): return NS(login=self.login, equity=self.equity)
    def is_demo(self): return self.demo
    def info(self): return NS(digits=2, point=0.01, trade_stops_level=0, volume_step=0.01, volume_min=0.01, volume_max=50)
    def tick(self):
        return NS(time=int((self.bar + pd.Timedelta(minutes=self.minutes)).timestamp()), bid=2000.0, ask=2000.0 + self.spread)
    def bars(self, n=0): return self.df
    def current_bar_time(self): return self.bar
    def loss_per_lot(self, side, price, dist): return dist * 100
    def positions(self): return self.pos
    def side_of(self, p): return p.side
    def today(self, now): return {"pnl": 0.0, "entries": 0, "consec_losses": 0, "last_exit": self.last_exit}
    def open(self, side, lots, stop): self.opened.append((side, lots, stop)); return True
    def close(self, p): self.closed.append(p.ticket); return True
    def move_stop(self, p, stop): self.moved.append((p.ticket, stop)); return True
    def ok(self, res): return bool(res)


class TestBot(unittest.TestCase):
    def make(self, cl, event="2099-01-01T00:00:00Z", **over):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "news").mkdir()
        (self.dir / "news/events.csv").write_text("time_utc,title\n" + (f"{event},US CPI\n" if event else ""))
        cfg = load_config()
        cfg.update({"dry_run": False, **over})
        self.cfg = cfg
        return botmod.GoldBot(cfg, cl, base=self.dir)

    def signal_cycle(self, b, cl, side=1):
        """Start up, then let one bar close with a signal."""
        sig = pd.DataFrame({"signal": side, "kind": "breakout", "atr": 10.0}, index=cl.df.index)
        with patch.object(botmod.strategy, "signals", return_value=sig):
            b.cycle()
            self.assertEqual(cl.opened, [], "must not trade on the bar it started in")
            cl.bar = cl.bar + pd.Timedelta(hours=4)
            b.cycle()
            b.cycle()

    def test_places_one_order_with_stop(self):
        cl = FakeClient()
        self.signal_cycle(self.make(cl), cl)
        self.assertEqual(cl.opened, [(1, 0.2, 1975.3)])  # $500 / (25 * 100)

    def test_dry_run_sends_nothing(self):
        cl = FakeClient(positions=[NS(ticket=9, side=1, price_open=1990, sl=1900, profit=0, swap=0, time=int((BAR - pd.Timedelta(hours=40)).timestamp()))])
        b = self.make(cl, dry_run=True)
        self.signal_cycle(b, cl)
        self.assertEqual((cl.opened, cl.closed, cl.moved), ([], [], []))

    def test_refuses_real_account_even_after_a_switch(self):
        with self.assertRaises(SystemExit):
            self.make(FakeClient(demo=False))
        cl = FakeClient()
        b = self.make(cl)
        cl.demo = False
        with self.assertRaises(SystemExit):
            b.cycle()
        cl.demo, cl.login = True, 2
        with self.assertRaises(SystemExit):
            b.cycle()

    def test_live_needs_both_locks(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GOLDBOT_CONFIRM_LIVE", None)
            with self.assertRaises(SystemExit):
                self.make(FakeClient(demo=False), mode="live")
            os.environ["GOLDBOT_CONFIRM_LIVE"] = botmod.LIVE_PHRASE
            with self.assertRaises(SystemExit):  # no passed backtest
                self.make(FakeClient(demo=False), mode="live")
            b = self.make(FakeClient())
            b.cfg = {**self.cfg, "mode": "live"}
            (self.dir / "results").mkdir()
            path = self.dir / "results/validation.json"
            path.write_text(json.dumps({"passed": True, "fingerprint": fingerprint(b.cfg)}))
            b.guard()
            path.write_text(json.dumps({"passed": True, "fingerprint": {}}))  # config changed since
            with self.assertRaises(SystemExit):
                b.guard()

    def test_news(self):
        with self.assertRaises(SystemExit):
            self.make(FakeClient(), event=None)
        cl = FakeClient()
        soon = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).isoformat()
        self.signal_cycle(self.make(cl, event=soon), cl)
        self.assertEqual(cl.opened, [])
        self.assertIn("news blackout", (self.dir / "logs/decisions.csv").read_text())

    def test_wide_spread_retries_then_expires(self):
        cl = FakeClient(spread=5)
        b = self.make(cl)
        self.signal_cycle(b, cl)
        self.assertIsNotNone(b.pending)
        cl.minutes = 200
        cl.spread = 0.3
        b.cycle()
        self.assertEqual(cl.opened, [])
        self.assertIsNone(b.pending)

    def test_small_account_skips(self):
        cl = FakeClient(equity=1000.0)
        self.signal_cycle(self.make(cl), cl)
        self.assertEqual(cl.opened, [])
        self.assertIn("account too small", (self.dir / "logs/decisions.csv").read_text())

    def test_drawdown_halts_entries_but_keeps_trailing(self):
        p = NS(ticket=5, side=1, price_open=1990, sl=1900, profit=0, swap=0, time=int((BAR - pd.Timedelta(hours=40)).timestamp()))
        cl = FakeClient(positions=[p])
        b = self.make(cl)
        b.check_drawdown()
        cl.equity = 89000.0
        self.signal_cycle(b, cl)
        self.assertTrue((self.dir / "HALT").exists())
        self.assertEqual(cl.opened, [])
        self.assertEqual(cl.moved[0], (5, 1980.0))  # best 2010 - 3 * 10

    def test_closes_when_price_already_past_stop(self):
        p = NS(ticket=5, side=1, price_open=1990, sl=1900, profit=0, swap=0, time=int((BAR - pd.Timedelta(hours=40)).timestamp()))
        cl = FakeClient(positions=[p])
        self.make(cl).manage(cl.df, 1.0)  # stop would be 2007, bid is 2000
        self.assertEqual((cl.closed, cl.moved), ([5], []))

    def test_no_reentry_in_the_candle_a_trade_closed(self):
        for hours, want in ((4, 0), (3, 1)):  # stopped out just after this candle opened / during the previous one
            cl = FakeClient()
            cl.last_exit = int((BAR + pd.Timedelta(hours=hours, seconds=5)).timestamp())
            self.signal_cycle(self.make(cl), cl)
            self.assertEqual(len(cl.opened), want)

    def test_no_reentry_after_the_bot_closes_at_the_open(self):
        cl = FakeClient()
        b = self.make(cl)
        b.closed_at = BAR + pd.Timedelta(hours=4, seconds=1)
        self.signal_cycle(b, cl)
        self.assertEqual(cl.opened, [])

    def test_new_trade_ignores_highs_from_before_it_opened(self):
        p = NS(ticket=5, side=1, price_open=2000, sl=1975, time=int((BAR + pd.Timedelta(minutes=1)).timestamp()))
        cl = FakeClient(positions=[p])
        self.make(cl).manage(cl.df, 10.0)  # 2000 - 30 is looser than 1975
        self.assertEqual((cl.closed, cl.moved), ([], []))


class TestNews(unittest.TestCase):
    def test_window(self):
        ev = [(dt.datetime(2024, 3, 5, 13, 30, tzinfo=UTC), "CPI")]
        n = {"before_min": 60, "after_min": 30}
        at = lambda h, m: news.blackout(ev, dt.datetime(2024, 3, 5, h, m, tzinfo=UTC), n)
        self.assertTrue(at(12, 30) and at(14, 0))
        self.assertFalse(at(12, 29) or at(14, 1))


if __name__ == "__main__":
    unittest.main()
