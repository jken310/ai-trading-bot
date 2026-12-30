"""Thin MetaTrader 5 wrapper. Uses whatever account the terminal is logged in to; never handles passwords."""
import datetime as dt
import time

import pandas as pd

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None


class MT5Client:
    def __init__(self, cfg):
        if mt5 is None:
            raise SystemExit("MetaTrader5 package missing (Windows only): pip install MetaTrader5")
        self.cfg, self.symbol = cfg, cfg["symbol"]

    def connect(self, need_symbol=True):
        args = [self.cfg["terminal_path"]] if self.cfg.get("terminal_path") else []
        if not mt5.initialize(*args):
            raise RuntimeError(f"Could not reach MT5: {mt5.last_error()}. Open the terminal and log in first.")
        if need_symbol and not mt5.symbol_select(self.symbol, True):
            names = [x.name for x in (mt5.symbols_get() or []) if "XAU" in x.name.upper() or "GOLD" in x.name.upper()]
            raise RuntimeError(f"Symbol {self.symbol} not found. Gold-like symbols at this broker: {names[:15]}")

    def shutdown(self):
        mt5.shutdown()

    # ---- data ----
    def account(self):
        a = mt5.account_info()
        if a is None:
            raise RuntimeError("no account info")
        return a

    def is_demo(self):
        return self.account().trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO

    def trading_enabled(self):
        t = mt5.terminal_info()
        return bool(t and t.trade_allowed and self.account().trade_allowed)

    def info(self):
        i = mt5.symbol_info(self.symbol)
        if i is None:
            raise RuntimeError("no symbol info")
        return i

    def tick(self):
        t = mt5.symbol_info_tick(self.symbol)
        if t is None or t.bid <= 0 or t.ask <= 0:
            raise RuntimeError("no tick")
        return t

    def _rates(self, start, n):
        r = mt5.copy_rates_from_pos(self.symbol, mt5.TIMEFRAME_H4, start, n)
        if r is None or len(r) == 0:
            raise RuntimeError(f"no 4-hour bars: {mt5.last_error()}")
        df = pd.DataFrame(r)
        df["time"] = pd.to_datetime(df["time"], unit="s")  # broker server time
        return df.set_index("time")[["open", "high", "low", "close"]]

    def bars(self, n=3000):
        return self._rates(1, n)  # position 0 is the unfinished bar, so start at 1

    def current_bar_time(self):
        return self._rates(0, 1).index[0]

    def history(self):
        """As much history as the terminal will give (limited by its 'Max bars in chart' setting)."""
        for n in (60000, 30000, 15000, 8000, 4000, 2000):
            try:
                return self._rates(1, n)
            except RuntimeError:
                time.sleep(1)
        raise RuntimeError("MT5 returned no history. Open a 4-hour gold chart, scroll back, then retry.")

    def loss_per_lot(self, side, price, dist):
        """Loss in account currency for one lot if price moves dist against the trade."""
        x = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY if side == 1 else mt5.ORDER_TYPE_SELL, self.symbol, 1.0,
                                  price, price - side * dist)
        if x is None or x >= 0:
            raise RuntimeError(f"cannot calculate risk: {mt5.last_error()}")
        return -x

    # ---- positions ----
    def positions(self):
        p = mt5.positions_get(symbol=self.symbol)
        if p is None:
            raise RuntimeError(f"cannot read positions: {mt5.last_error()}")  # never mistake an error for 'flat'
        return [x for x in p if x.magic == self.cfg["magic"]]

    @staticmethod
    def side_of(p):
        return 1 if p.type == mt5.POSITION_TYPE_BUY else -1

    def today(self, server_now):
        """Closed profit, entries and current losing streak for this bot since the server day began."""
        now = dt.datetime.now()
        deals = mt5.history_deals_get(now - dt.timedelta(days=365), now + dt.timedelta(days=2))
        if deals is None:
            raise RuntimeError(f"cannot read history: {mt5.last_error()}")
        # match by position, so trades closed by hand or by the broker's stop are counted too
        mine = {d.position_id for d in deals if d.magic == self.cfg["magic"] and d.symbol == self.symbol}
        start = server_now - server_now % 86400
        day = sorted((d for d in deals if d.position_id in mine and d.time >= start), key=lambda d: d.time_msc)
        net = [d.profit + d.commission + d.swap + d.fee for d in day]
        streak = 0
        for d, x in zip(reversed(day), reversed(net)):
            if d.entry == mt5.DEAL_ENTRY_IN:
                continue
            if x >= 0:
                break
            streak += 1
        return {"pnl": sum(net), "entries": sum(d.entry == mt5.DEAL_ENTRY_IN for d in day), "consec_losses": streak,
                "last_exit": max((d.time for d in day if d.entry != mt5.DEAL_ENTRY_IN), default=0)}

    # ---- journal (read-only, whole account) ----
    def journal(self):
        """Returns (deals, stops, open_positions). stops maps a position id to the stop its opening order carried."""
        start, end = dt.datetime(2000, 1, 1), dt.datetime.now() + dt.timedelta(days=2)
        pos, deals, orders = mt5.positions_get(), mt5.history_deals_get(start, end), mt5.history_orders_get(start, end)
        if pos is None or deals is None or orders is None:
            raise RuntimeError(f"cannot read history: {mt5.last_error()}")
        return deals, {o.ticket: o.sl for o in orders if o.sl}, pos

    @staticmethod
    def risk_of(symbol, side, lots, price, stop):
        """Money lost if the stop is hit, at today's exchange rate. None when unknown or the stop locks in profit."""
        x = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY if side == 1 else mt5.ORDER_TYPE_SELL, symbol, lots, price, stop)
        return -x if x is not None and x < 0 else None

    # ---- orders ----
    def _filling(self):
        fm = self.info().filling_mode
        return mt5.ORDER_FILLING_FOK if fm & 1 else mt5.ORDER_FILLING_IOC if fm & 2 else mt5.ORDER_FILLING_RETURN

    def _deal(self, side, lots, **extra):
        t, i = self.tick(), self.info()
        return mt5.order_send({"action": mt5.TRADE_ACTION_DEAL, "symbol": self.symbol, "volume": float(lots),
                               "type": mt5.ORDER_TYPE_BUY if side == 1 else mt5.ORDER_TYPE_SELL,
                               "price": t.ask if side == 1 else t.bid, "deviation": int(round(0.5 / i.point)),
                               "magic": self.cfg["magic"], "comment": "goldbot", "type_time": mt5.ORDER_TIME_GTC,
                               "type_filling": self._filling(), **extra})

    def open(self, side, lots, stop):
        return self._deal(side, lots, sl=round(stop, self.info().digits))  # the stop travels with the order

    def close(self, p):
        return self._deal(-self.side_of(p), p.volume, position=p.ticket)

    def move_stop(self, p, stop):
        return mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "symbol": self.symbol, "position": p.ticket,
                               "sl": round(stop, self.info().digits), "tp": 0.0, "magic": self.cfg["magic"]})

    @staticmethod
    def ok(res):
        return res is not None and res.retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_NO_CHANGES)
