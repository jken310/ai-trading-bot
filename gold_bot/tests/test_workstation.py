"""Workstation tests, on the sample broker. Needs no MT5."""
import http.client
import json
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import broker  # noqa: E402
import workstation  # noqa: E402
from settings import load_config  # noqa: E402

BUY = {"symbol": "GOLD#", "side": 1, "kind": "limit", "entry": "4290", "stop": "4280", "target": "4310", "risk": "0.5"}


class Base(unittest.TestCase):
    def setUp(self):
        self.cfg = {**load_config(), "dry_run": False}
        self.br, self.dir = broker.SampleBroker(self.cfg), Path(tempfile.mkdtemp())
        self.ws = workstation.Workstation(self.cfg, self.br, self.dir)

    def refuses(self, text, fn, *a):
        with self.assertRaisesRegex(ValueError, text):
            fn(*a)
        self.assertEqual((self.br.pos, self.br.pend), ([], []))


class TestAssistant(Base):
    def test_size_and_reward(self):
        p = self.ws.plan(BUY)  # 0.5% of 50,000 = 250; one lot loses 10 x 100 = 1000
        self.assertEqual((p["lots"], p["risk"], p["reward"], p["rr"]), (0.25, 250, 500, 2))

    def test_market_uses_current_ask(self):
        self.assertEqual(self.ws.plan({**BUY, "kind": "market", "entry": "1"})["entry"], 4300.3)

    def test_bad_ideas_are_refused(self):
        for change, text in [({"stop": ""}, "stop"), ({"stop": "nan"}, "stop"), ({"stop": "4295"}, "must be below the entry"),
                             ({"target": "4285"}, "must be above the entry"), ({"risk": "1.5"}, "capped"), ({"entry": "4305"}, "must be below the current"),
                             ({"kind": "stop"}, "must be above the current"), ({"side": -1, "stop": "4295", "target": ""}, "must be above the current"),
                             ({"stop": "4000"}, "Too risky"), ({"symbol": "NOPE"}, "Pick a symbol"), ({"side": 2}, "Pick buy")]:
            with self.subTest(change):
                self.refuses(text, self.ws.order, {**BUY, **change})

    def test_order_then_cancel(self):
        self.ws.order(BUY)
        o, = self.br.pend
        self.assertEqual((o.sl, o.tp, o.volume, o.magic), (4280, 4310, 0.25, 0))
        self.ws.change("cancel", {"ticket": o.ticket})
        self.assertEqual(self.br.pend, [])


class TestLocks(Base):
    def test_never_on_a_real_account(self):
        self.br.is_demo = lambda: False
        self.refuses("not a demo", self.ws.order, BUY)

    def test_never_after_an_account_switch(self):
        self.ws.login = 99
        self.refuses("another account", self.ws.order, BUY)

    def test_dry_run_sends_nothing(self):
        self.cfg["dry_run"], self.br.sample = True, False
        self.assertIn("nothing sent", self.ws.order(BUY)["message"])
        self.assertEqual(self.br.pend, [])

    def test_halt_and_daily_loss(self):
        self.br.day_pnl = lambda now: -2000.0
        self.refuses("Daily loss", self.ws.order, BUY)
        (self.dir / "HALT").touch()
        self.refuses("HALT", self.ws.order, BUY)

    def test_netting_account_cannot_mix_with_the_bot(self):
        self.br.hedging = lambda: False
        self.refuses("merges", self.ws.order, BUY)

    def test_breakeven_needs_profit(self):
        self.br.place("GOLD#", 1, "market", 0.01, 4300.3, 4280, None)
        with self.assertRaisesRegex(ValueError, "not far enough"):
            self.ws.change("breakeven", {"ticket": 1})
        self.br.pos[0].price_open = 4290
        self.ws.change("breakeven", {"ticket": 1})
        self.assertEqual(self.br.pos[0].sl, 4290)


class TestScreens(Base):
    def test_scan_matches_the_bots_rules(self):
        r = self.ws.scan()["rows"]
        self.assertEqual({x["symbol"] for x in r}, set(self.br.symbols()))
        self.assertTrue(all("trend" in x for x in r))
        json.dumps(r, allow_nan=False)

    def test_scan_copes_with_short_history(self):
        full = self.br.bars
        self.br.bars = lambda s, tf, n: full(s, tf, 1 if s == "EURUSD" else 30)
        self.assertTrue(all("trend" not in x for x in self.ws.scan()["rows"]))

    def test_strategy_test_saves_nothing_in_sample_mode(self):
        with patch.object(workstation.backtest.json, "dumps", side_effect=AssertionError):
            self.assertIn("VALIDATION", self.ws.test()["text"])


class TestServer(Base):
    def setUp(self):
        super().setUp()
        self.srv = workstation.make_server(self.ws, 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def call(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.request(method, path, body, headers)
        r = c.getresponse()
        text = r.read().decode()
        c.close()
        return r.status, text

    def test_orders_need_the_page_token(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")
        self.assertEqual(self.call("POST", "/api/order", json.dumps(BUY))[0], 403)
        self.assertEqual(self.br.pend, [])
        token = re.search(r'TOKEN = "([^"]+)"', self.call("GET", "/")[1]).group(1)
        self.assertEqual(self.call("POST", "/api/order", json.dumps(BUY), **{"X-Token": token})[0], 200)
        self.assertEqual(len(self.br.pend), 1)

    def test_other_host_names_are_refused(self):
        self.assertEqual(self.call("GET", "/", Host="evil.example")[0], 403)

    def test_reads(self):
        for path in ("/journal", "/api/symbols", "/api/scan", "/api/state?symbol=GOLD%23", "/api/bars?symbol=GOLD%23&tf=H4&n=5"):
            self.assertEqual(self.call("GET", path)[0], 200, path)
        self.assertEqual(self.call("GET", "/api/nope")[0], 404)
        self.assertEqual(self.call("GET", "/api/bars?symbol=GOLD%23&tf=X")[0], 400)


class TestMT5Orders(unittest.TestCase):
    """The exact requests sent to MetaTrader 5."""
    def setUp(self):
        self.sent = []
        class M:  # returns the constant's own name for anything not set here
            TRADE_RETCODE_DONE = 10009
            def __getattr__(s, k): return k
        m = M()
        m.order_send = lambda r: self.sent.append(r) or NS(retcode=10009, order=5, comment="")
        m.symbol_info = lambda s: NS(filling_mode=2, digits=2, point=.01, trade_stops_level=0, volume_step=.01, volume_min=.01, volume_max=50)
        m.symbol_info_tick = lambda s: NS(bid=4300, ask=4300.3, time=1)
        self.br = broker.MT5Broker.__new__(broker.MT5Broker)
        self.br.mt5 = m

    def test_requests(self):
        self.br.place("X", -1, "limit", 0.1, 4310, 4320, None)
        self.br.place("X", 1, "market", 0.1, 4300.3, 4290, 4320)
        self.br.close(NS(symbol="X", type=0, volume=0.1, ticket=9, magic=3))
        a, b, c = self.sent
        self.assertEqual((a["action"], a["type"], a["sl"], a["tp"]), ("TRADE_ACTION_PENDING", "ORDER_TYPE_SELL_LIMIT", 4320, 0.0))
        self.assertEqual((b["action"], b["type"], b["type_filling"]), ("TRADE_ACTION_DEAL", "ORDER_TYPE_BUY", "ORDER_FILLING_IOC"))
        self.assertEqual((c["type"], c["price"], c["position"]), ("ORDER_TYPE_SELL", 4300, 9))

    def test_refusal_is_reported(self):
        self.br.mt5.order_send = lambda r: NS(retcode=10019, order=0, comment="No money")
        with self.assertRaisesRegex(ValueError, "No money"):
            self.br.place("X", 1, "market", 0.1, 4300.3, 4290, None)


if __name__ == "__main__":
    unittest.main()
