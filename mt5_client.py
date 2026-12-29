"""Thin MetaTrader 5 wrapper. The MetaTrader5 package only runs on Windows, next to the MT5 terminal.
Failed queries raise instead of looking like "no positions", which could cause a duplicate order."""
import datetime as dt
import os
import time

import pandas as pd

from settings import TF_SECONDS

try:
    import MetaTrader5 as mt5
except ImportError:  # CSV backtests and tests work on any OS
    mt5 = None


def _need(x, what):
    if x is None:
        raise RuntimeError(f"MT5 {what} failed: {mt5.last_error()}")
    return x


class MT5Client:
    def __init__(self, cfg):
        if mt5 is None:
            raise SystemExit("MetaTrader5 package not available (Windows only): pip install MetaTrader5")
        self.cfg, self.symbol = cfg, cfg["symbol"]
        self.tf = getattr(mt5, f"TIMEFRAME_{cfg['timeframe']}")
        self.tf_seconds = TF_SECONDS[cfg["timeframe"]]

    def connect(self):
        kw = {}
        if os.getenv("MT5_LOGIN"):
            kw = dict(login=int(os.environ["MT5_LOGIN"]), password=os.environ["MT5_PASSWORD"],
                      server=os.environ["MT5_SERVER"])
        if not mt5.initialize(**kw):
            raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
        if not mt5.symbol_select(self.symbol, True):
            raise RuntimeError(f"Symbol {self.symbol} not found; check your broker's name for gold")

    def reconnect(self):
        mt5.shutdown()
        time.sleep(2)
        self.connect()

    # ---- data -------------------------------------------------------------------------------
    def trading_allowed(self):
        return _need(mt5.terminal_info(), "terminal_info").trade_allowed

    def account(self):
        return _need(mt5.account_info(), "account_info")

    def is_demo(self):
        return self.account().trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO

    def info(self):
        return _need(mt5.symbol_info(self.symbol), "symbol_info")

    def tick(self):
        return _need(mt5.symbol_info_tick(self.symbol), "symbol_info_tick")

    def forming_bar_time(self):
        """Open time of the bar currently in progress (broker server time)."""
        r = _need(mt5.copy_rates_from_pos(self.symbol, self.tf, 0, 1), "copy_rates")
        if len(r) == 0:
            raise RuntimeError("MT5 returned no bars")
        return pd.to_datetime(int(r[0]["time"]), unit="s")

    def get_rates(self, n):
        """Up to n most recent CLOSED bars."""
        r = _need(mt5.copy_rates_from_pos(self.symbol, self.tf, 1, n), "copy_rates")
        df = pd.DataFrame(r)
        df["time"] = pd.to_datetime(df["time"], unit="s")
        return df.set_index("time")[["open", "high", "low", "close"]]

    def positions(self):
        return [p for p in _need(mt5.positions_get(symbol=self.symbol), "positions_get")
                if p.magic == self.cfg["magic"]]

    @staticmethod
    def side_of(pos):
        return 1 if pos.type == mt5.POSITION_TYPE_BUY else -1

    def history(self):
        """This bot's entries, realized pnl and losing streak today (server day), plus its last exit time."""
        now = self.tick().time
        day_start = now - now % 86400
        utc = lambda s: dt.datetime.fromtimestamp(s, tz=dt.timezone.utc)
        deals = _need(mt5.history_deals_get(utc(now - 400 * 86400), utc(now + 86400)), "history_deals_get")
        deals = [d for d in deals if d.symbol == self.symbol]
        # Exits made by hand in the terminal carry magic 0, so match exits by position as well.
        mine = {d.position_id for d in deals if d.magic == self.cfg["magic"]}
        deals = sorted((d for d in deals if d.position_id in mine), key=lambda d: d.time)
        net = lambda d: d.profit + d.commission + d.swap
        exits = [d for d in deals if d.entry != mt5.DEAL_ENTRY_IN]
        today = [d for d in deals if d.time >= day_start]
        streak = 0
        for d in reversed([d for d in exits if d.time >= day_start]):
            if net(d) >= 0:
                break
            streak += 1
        return {"pnl": sum(map(net, today)), "entries": sum(d.entry == mt5.DEAL_ENTRY_IN for d in today),
                "consec_losses": streak,
                "last_exit": pd.to_datetime(exits[-1].time, unit="s") if exits else None}

    # ---- orders -----------------------------------------------------------------------------
    def _deal(self, side, lots, tries=3, stop_dist=None, position=None):
        """Market order; price and stop are rebuilt on every attempt, so requotes are safe to retry."""
        info, res = self.info(), None
        filling = (mt5.ORDER_FILLING_FOK if info.filling_mode & 1 else
                   mt5.ORDER_FILLING_IOC if info.filling_mode & 2 else mt5.ORDER_FILLING_RETURN)
        for _ in range(tries):
            t = self.tick()
            price = t.ask if side == 1 else t.bid
            req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": self.symbol, "volume": lots, "price": price,
                   "type": mt5.ORDER_TYPE_BUY if side == 1 else mt5.ORDER_TYPE_SELL,
                   "deviation": self.cfg["deviation_points"], "magic": self.cfg["magic"], "comment": "goldbot",
                   "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling}
            if stop_dist is not None:
                req["sl"] = round(price - side * stop_dist, info.digits)
            if position is not None:
                req["position"] = position
            res = mt5.order_send(req)
            if res is None or res.retcode not in (mt5.TRADE_RETCODE_REQUOTE, mt5.TRADE_RETCODE_PRICE_CHANGED,
                                                  mt5.TRADE_RETCODE_PRICE_OFF):
                break
            time.sleep(0.3)
        return res

    def send(self, side, lots, stop_dist):
        return self._deal(side, lots, stop_dist=stop_dist)

    def close(self, pos):
        return self._deal(-self.side_of(pos), pos.volume, position=pos.ticket)

    def modify_sl(self, pos, sl):
        return mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "symbol": self.symbol, "position": pos.ticket,
                               "sl": sl, "tp": pos.tp, "magic": self.cfg["magic"]})

    @staticmethod
    def ok(res):
        return res is not None and res.retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL)
