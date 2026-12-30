"""What the workstation needs from a broker, for any symbol: MT5Broker is real, SampleBroker is made up."""
import datetime as dt
import time
import zlib
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd

import journal

TIMEFRAMES = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600, "H4": 14400, "D1": 86400}


class MT5Broker:
    sample = False

    def __init__(self, cfg):
        import mt5_client
        self.cl, self.cfg = mt5_client.MT5Client(cfg), cfg
        self.mt5 = mt5_client.mt5

    def connect(self): self.cl.connect(need_symbol=False)
    def shutdown(self): self.cl.shutdown()
    def account(self): return self.cl.account()
    def is_demo(self): return self.cl.is_demo()
    def trading_enabled(self): return self.cl.trading_enabled()
    def hedging(self): return self.account().margin_mode == self.mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
    def risk_of(self, *a): return self.cl.risk_of(*a)
    def journal_data(self): return journal.collect(self.cfg, self.cl)

    def _need(self, x, what):
        if x is None:
            raise RuntimeError(f"MT5 could not read {what}: {self.mt5.last_error()}")
        return x

    def symbols(self):
        """Symbols shown in MT5's Market Watch window."""
        return [s.name for s in self._need(self.mt5.symbols_get(), "symbols") if s.visible]

    def bars(self, symbol, tf, n):
        """Includes the bar still forming, as the last row."""
        r = self._need(self.mt5.copy_rates_from_pos(symbol, getattr(self.mt5, "TIMEFRAME_" + tf), 0, n), f"{symbol} {tf} bars")
        df = pd.DataFrame(r)
        df["time"] = pd.to_datetime(df["time"], unit="s")
        return df.set_index("time")[["open", "high", "low", "close"]]

    def quote(self, symbol):
        i, t = self._need(self.mt5.symbol_info(symbol), symbol), self._need(self.mt5.symbol_info_tick(symbol), f"{symbol} price")
        if t.bid <= 0 or t.ask <= 0:
            raise RuntimeError(f"no price for {symbol}")
        return {"bid": t.bid, "ask": t.ask, "time": t.time, "digits": i.digits, "point": i.point,
                "stops": i.trade_stops_level * i.point, "step": i.volume_step, "vmin": i.volume_min, "vmax": i.volume_max}

    def positions(self): return self._need(self.mt5.positions_get(), "positions")
    def orders(self): return self._need(self.mt5.orders_get(), "orders")

    def day_pnl(self, server_now):
        """Closed result of the whole account since the server day began."""
        now = dt.datetime.now()
        deals = self._need(self.mt5.history_deals_get(now - dt.timedelta(days=3), now + dt.timedelta(days=2)), "history")
        return sum(d.profit + d.commission + d.swap + d.fee for d in deals
                   if d.type in (journal.BUY, journal.SELL) and d.time >= server_now - server_now % 86400)

    def _send(self, req):
        res = self.mt5.order_send(req)
        if res is None:
            raise RuntimeError(f"no answer from MT5: {self.mt5.last_error()}. Check the open positions before trying again.")
        if res.retcode not in (self.mt5.TRADE_RETCODE_DONE, self.mt5.TRADE_RETCODE_PLACED, self.mt5.TRADE_RETCODE_NO_CHANGES):
            raise ValueError(f"The broker refused: {res.comment} (code {res.retcode})")
        return res.order

    def _filling(self, symbol):
        fm = self.mt5.symbol_info(symbol).filling_mode
        return self.mt5.ORDER_FILLING_FOK if fm & 1 else self.mt5.ORDER_FILLING_IOC if fm & 2 else self.mt5.ORDER_FILLING_RETURN

    def place(self, symbol, side, kind, lots, price, stop, target):
        m = self.mt5
        market = kind == "market"
        name = ("BUY" if side == 1 else "SELL") + ("" if market else "_" + kind.upper())
        return self._send({"action": m.TRADE_ACTION_DEAL if market else m.TRADE_ACTION_PENDING, "symbol": symbol,
                           "volume": float(lots), "type": getattr(m, "ORDER_TYPE_" + name), "price": price, "sl": stop,
                           "tp": target or 0.0, "deviation": 20, "magic": 0, "comment": "workstation",
                           "type_time": m.ORDER_TIME_GTC,
                           "type_filling": self._filling(symbol) if market else m.ORDER_FILLING_RETURN})

    def close(self, p):
        m, q = self.mt5, self.quote(p.symbol)
        buy = p.type == journal.BUY
        return self._send({"action": m.TRADE_ACTION_DEAL, "symbol": p.symbol, "volume": p.volume, "position": p.ticket,
                           "type": m.ORDER_TYPE_SELL if buy else m.ORDER_TYPE_BUY, "price": q["bid"] if buy else q["ask"],
                           "deviation": 20, "magic": p.magic, "comment": "workstation", "type_time": m.ORDER_TIME_GTC,
                           "type_filling": self._filling(p.symbol)})

    def set_stop(self, p, stop):
        return self._send({"action": self.mt5.TRADE_ACTION_SLTP, "symbol": p.symbol, "position": p.ticket, "sl": stop, "tp": p.tp})

    def cancel(self, o):
        return self._send({"action": self.mt5.TRADE_ACTION_REMOVE, "order": o.ticket})


class SampleBroker:
    """Random prices and a pretend account, to try the screens. Prices stand still and pending orders never fill."""
    sample = True
    SPECS = {"GOLD#": (4300, .004, 2, 100, .3), "EURUSD": (1.12, .0012, 5, 100000, .00008), "GBPUSD": (1.31, .0013, 5, 100000, .0001),
             "SILVER#": (52, .006, 3, 5000, .02)}

    def __init__(self, cfg):
        self.cfg, self.pos, self.pend, self.next, self.cache = cfg, [], [], 1, {}

    def connect(self): pass
    def shutdown(self): pass
    def is_demo(self): return True
    def trading_enabled(self): return True
    def hedging(self): return True
    def symbols(self): return list(self.SPECS)
    def positions(self): return list(self.pos)
    def orders(self): return list(self.pend)
    def day_pnl(self, now): return 0.0
    def journal_data(self): return journal.sample()

    def account(self):
        return NS(login=1, server="Sample", currency="USD", balance=50000.0, equity=50000.0 + sum(p.profit for p in self.pos))

    def bars(self, symbol, tf, n):
        if (symbol, tf) not in self.cache:
            _, vol, digits, _, _ = self.SPECS[symbol]
            base = "H1" if tf in ("H4", "D1") else tf
            sec = TIMEFRAMES[base]
            rng = np.random.default_rng(zlib.crc32((symbol + base).encode()))
            end = pd.Timestamp(int(time.time()) // sec * sec, unit="s")
            idx = pd.date_range(end=end, periods=16000 if base == "H1" else 5000, freq=f"{sec}s")
            idx = idx[idx.day_of_week < 5]
            v = vol * (sec / 14400) ** .5
            path = np.cumsum(rng.normal(0, v, len(idx)))
            c = self.SPECS[symbol][0] * np.exp(path - path[-1])  # every timeframe ends at the same price
            o = np.r_[c[0], c[:-1]]
            w = np.abs(rng.normal(0, v / 2, (2, len(idx)))) * c
            df = pd.DataFrame({"open": o, "high": np.maximum(o, c) + w[0], "low": np.minimum(o, c) - w[1], "close": c}, index=idx)
            if base != tf:
                df = df.resample("4h" if tf == "H4" else "1D").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
            self.cache[symbol, tf] = df.round(digits)
        return self.cache[symbol, tf].iloc[-n:]

    def quote(self, symbol):
        price, _, digits, _, spread = self.SPECS[symbol]
        return {"bid": price, "ask": round(price + spread, digits), "time": int(time.time()), "digits": digits,
                "point": 10.0 ** -digits, "stops": 0.0, "step": .01, "vmin": .01, "vmax": 50.0}

    def risk_of(self, symbol, side, lots, price, stop):
        x = (price - stop) * side * lots * self.SPECS[symbol][3]
        return x if x > 0 else None

    def place(self, symbol, side, kind, lots, price, stop, target):
        t, self.next = self.next, self.next + 1
        q = self.quote(symbol)
        o = NS(ticket=t, identifier=t, symbol=symbol, type=(0 if side == 1 else 1) + {"market": 0, "limit": 2, "stop": 4}[kind],
               volume=lots, volume_current=lots, price_open=price, price_current=q["bid"] if side == 1 else q["ask"], sl=stop,
               tp=target or 0.0, magic=0, time=q["time"], time_setup=q["time"], swap=0.0, reason=0, profit=0.0)
        if kind == "market":
            o.profit = (o.price_current - price) * side * lots * self.SPECS[symbol][3]
            self.pos.append(o)
        else:
            self.pend.append(o)
        return t

    def close(self, p): self.pos.remove(p)
    def cancel(self, o): self.pend.remove(o)
    def set_stop(self, p, stop): p.sl = stop
