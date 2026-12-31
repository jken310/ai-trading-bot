"""Journal tests. Needs no MT5."""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import journal  # noqa: E402

MAGIC = 7


def deal(pid, entry, type_, price, t, volume=0.1, profit=0.0, commission=0.0, swap=0.0, fee=0.0, magic=0, reason=0, symbol="GOLD#"):
    return NS(position_id=pid, entry=entry, type=type_, price=price, time=t, time_msc=t * 1000, ticket=t, order=pid,
              volume=volume, profit=profit, commission=commission, swap=swap, fee=fee, magic=magic, reason=reason, symbol=symbol)


def build(deals, stops=None, open_ids=()):
    return journal.build_trades(deals, stops or {}, set(open_ids), MAGIC, lambda sym, side, lots, price, stop: abs(price - stop) * lots * 100)


class TestJournal(unittest.TestCase):
    def test_costs_on_both_deals_count(self):
        t, = build([deal(1, 0, 0, 2000, 10, commission=-3, magic=MAGIC, reason=3),
                    deal(1, 1, 1, 2010, 20, profit=100, commission=-3, swap=-4, fee=-1, reason=4)], {1: 1990})
        self.assertEqual((t["net"], t["costs"], t["side"], t["R"]), (89, -11, 1, 0.89))
        self.assertEqual((t["source"], t["why"]), ("This bot", "Stop loss"))  # the closing deal has no bot magic

    def test_partial_closes_are_one_trade(self):
        t, = build([deal(1, 0, 1, 2000, 10, volume=0.3), deal(1, 1, 0, 1990, 20, volume=0.1, profit=100),
                    deal(1, 1, 0, 2020, 30, volume=0.2, profit=-400, reason=1)])
        self.assertEqual((t["side"], t["net"], round(t["exit"], 6), t["closed"]), (-1, -300, 2010, 30))
        self.assertEqual((t["why"], t["source"], t["R"]), ("Mobile", "By hand", None))

    def test_open_positions_and_deposits_are_left_out(self):
        self.assertEqual(build([deal(0, 0, 2, 0, 1, profit=10000), deal(1, 0, 0, 2000, 10),
                                deal(2, 0, 0, 2000, 10), deal(2, 1, 1, 2010, 20, volume=0.05, profit=50)], open_ids=[2]), [])

    def test_no_R_when_position_was_added_to(self):
        t, = build([deal(1, 0, 0, 2000, 10), deal(1, 0, 0, 2010, 15), deal(1, 1, 1, 2020, 20, volume=0.2, profit=300)], {1: 1990})
        self.assertEqual((t["R"], t["entry"]), (None, 2005))

    def test_from_mt5_always_disconnects(self):
        calls = []
        cl = NS(connect=lambda need_symbol: calls.append(need_symbol), shutdown=lambda: calls.append("shutdown"),
                account=lambda: NS(server="X", currency="USD", balance=1.0), is_demo=lambda: True, risk_of=None,
                journal=lambda: ([], {}, [NS(identifier=1, symbol="GOLD#", type=1, volume=0.1, time=1, price_open=1, price_current=1,
                                             sl=0.0, profit=5, swap=-1, magic=MAGIC, reason=3)]))
        d = journal.from_mt5({"magic": MAGIC}, cl)
        self.assertEqual(calls, [False, "shutdown"])
        self.assertEqual((d["open"][0]["net"], d["open"][0]["side"], d["open"][0]["stop"]), (4, -1, None))

    def test_page_data_cannot_break_out_of_the_script(self):
        p, data = Path(tempfile.mkdtemp()) / "x/journal.html", journal.sample()
        data["trades"][0]["symbol"] = "</script><b>"
        journal.write_page(data, p)
        raw = re.search(r'type="application/json">(.*?)</script>', p.read_text(encoding="utf-8"), re.S).group(1)
        self.assertEqual(json.loads(raw)["trades"][0]["symbol"], "</script><b>")


if __name__ == "__main__":
    unittest.main()
