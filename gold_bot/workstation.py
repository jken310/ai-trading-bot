"""Trading workstation: charts, drawing tools, trade assistant, scanner, strategy test, chart replay and journal.
  python workstation.py            uses the account MetaTrader 5 is logged in to
  python workstation.py --sample   made-up prices, needs no MT5

Runs only on this computer (127.0.0.1). Orders go to DEMO accounts only, and only when dry_run is false."""
import argparse
import contextlib
import io
import json
import logging
import math
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))  # find our own files from any folder
import backtest  # noqa: E402
import bot  # noqa: E402
import journal  # noqa: E402
import news  # noqa: E402
import risk  # noqa: E402
import strategy  # noqa: E402
from broker import TIMEFRAMES, MT5Broker, SampleBroker  # noqa: E402
from settings import BASE, load_config  # noqa: E402

MAX_SCAN = 60


def number(req, key, optional=False):
    v = req.get(key)
    if v in (None, "") and optional:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"Enter a number for {key}.") from None
    if not math.isfinite(v) or v <= 0:
        raise ValueError(f"The {key} must be above zero.")
    return v


class Workstation:
    def __init__(self, cfg, broker, base=BASE):
        self.cfg, self.br, self.base = cfg, broker, base
        self.lock, self.testing = threading.Lock(), threading.Lock()  # MT5 allows one request at a time
        self.br.connect()
        self.login = self.br.account().login

    # ---- locks ----
    def blocked(self):
        """Why no order may be sent at all, or None."""
        if self.br.account().login != self.login:
            return "MT5 switched to another account. Restart the workstation."
        if not self.br.is_demo():
            return "This is not a demo account. The workstation only trades on demo accounts."
        return None

    def check_symbol(self, symbol):
        if symbol not in self.br.symbols():
            raise ValueError("Pick a symbol from the list. Add missing ones to Market Watch in MT5.")
        return symbol

    # ---- trade assistant ----
    def plan(self, req):
        """Checks a trade idea and works out the size. Raises ValueError with the reason when it is not allowed."""
        symbol, side, kind = self.check_symbol(req.get("symbol")), req.get("side"), req.get("kind")
        if side not in (1, -1) or kind not in ("market", "limit", "stop"):
            raise ValueError("Pick buy or sell, and an order type.")
        q, r = self.br.quote(symbol), self.cfg["risk"]
        now = q["ask"] if side == 1 else q["bid"]
        entry = now if kind == "market" else round(number(req, "entry"), q["digits"])
        stop, target = round(number(req, "stop"), q["digits"]), number(req, "target", optional=True)
        pct = number(req, "risk")
        if pct > 1:
            raise ValueError("Risk is capped at 1% of equity per trade.")
        if (entry - stop) * side <= 0:
            raise ValueError(f"For a {'buy' if side == 1 else 'sell'}, the stop must be {'below' if side == 1 else 'above'} the entry.")
        if target is not None:
            target = round(target, q["digits"])
            if (target - entry) * side <= 0:
                raise ValueError(f"For a {'buy' if side == 1 else 'sell'}, the target must be {'above' if side == 1 else 'below'} the entry.")
        if kind == "limit" and (now - entry) * side <= 0 or kind == "stop" and (entry - now) * side <= 0:
            better = (kind == "limit") == (side == 1)
            raise ValueError(f"A {'buy' if side == 1 else 'sell'} {kind} entry must be {'below' if better else 'above'} the current price ({now}).")
        # a market order's stop is checked against the price it would close at
        near = abs(((q["bid"] if side == 1 else q["ask"]) if kind == "market" else entry) - stop)
        if near < q["stops"] or (kind == "market" and ((q["bid"] if side == 1 else q["ask"]) - stop) * side <= 0):
            raise ValueError("The stop is closer to the price than the broker allows.")
        eq, dist = self.br.account().equity, abs(entry - stop)
        loss = self.br.risk_of(symbol, side, 1.0, entry, stop)
        if not loss:
            raise RuntimeError(f"MT5 could not calculate the risk for {symbol}.")
        lots = risk.size(eq, loss, loss * entry / dist, q["step"], q["vmin"], q["vmax"], {**r, "risk_per_trade_pct": pct})
        if not lots:
            raise ValueError(f"Too risky for this account: the smallest size, {q['vmin']} lots, would risk {loss * q['vmin']:.2f} "
                             f"and your limit is {eq * pct / 100:.2f}.")
        out = {"symbol": symbol, "side": side, "kind": kind, "entry": entry, "stop": stop, "target": target, "lots": lots,
               "risk": round(loss * lots, 2), "risk_pct": round(loss * lots / eq * 100, 2),
               "reward": round(loss * lots * abs(target - entry) / dist, 2) if target else None,
               "rr": round(abs(target - entry) / dist, 2) if target else None, "warnings": []}
        try:
            block = news.blackout(news.load_events(self.base / self.cfg["news"]["events_file"]), bot.GoldBot.now_utc(), self.cfg["news"])
            if block:
                out["warnings"].append(f"News: {block}")
        except (OSError, ValueError, KeyError):
            out["warnings"].append("The news calendar could not be read.")
        return out

    def order(self, req):
        p = self.plan(req)
        text = f"{'Buy' if p['side'] == 1 else 'Sell'} {p['kind']} {p['lots']} {p['symbol']} at {p['entry']}, stop {p['stop']}, risk {p['risk']:.2f}"
        self.allow_write()
        if (self.base / "HALT").exists():
            raise ValueError("A HALT file is present, so new trades are blocked. Review why, then delete it.")
        positions, eq = self.br.positions(), self.br.account().equity
        day = self.br.day_pnl(self.br.quote(p["symbol"])["time"]) + sum(x.profit + x.swap for x in positions)
        limit = self.cfg["risk"]["max_daily_loss_pct"]
        if day <= -eq * limit / 100:
            raise ValueError(f"Daily loss limit reached ({day:.2f}, limit {limit}%). No new trades today.")
        if not self.br.hedging() and (p["symbol"] == self.cfg["symbol"] or any(x.symbol == p["symbol"] for x in positions)):
            raise ValueError("This account merges trades in one symbol, so this order would mix with an existing trade or the bot's.")
        if self.dry():
            return {"message": "Dry run, nothing sent: " + text}
        ticket = self.br.place(p["symbol"], p["side"], p["kind"], p["lots"], p["entry"], p["stop"], p["target"])
        logging.info("Placed #%s: %s", ticket, text)
        return {"message": f"Placed: {text}"}

    def dry(self):
        return self.cfg["dry_run"] and not self.br.sample  # the sample account has nothing real to protect

    def allow_write(self):
        why = self.blocked()
        if why:
            raise ValueError(why)
        if not self.dry() and not self.br.trading_enabled():
            raise ValueError("Switch on Algo Trading in MT5 first.")

    def change(self, action, req):
        """close, breakeven or cancel, by ticket."""
        items = self.br.orders() if action == "cancel" else self.br.positions()
        x = next((i for i in items if i.ticket == req.get("ticket")), None)
        if x is None:
            raise ValueError("That trade or order no longer exists.")
        self.allow_write()
        if action == "breakeven":
            side, q = 1 if x.type == journal.BUY else -1, self.br.quote(x.symbol)
            price = q["bid"] if side == 1 else q["ask"]
            if (price - x.price_open) * side <= q["stops"]:
                raise ValueError("The trade is not far enough in profit to move the stop to its entry.")
            if x.sl and (x.sl - x.price_open) * side >= 0:
                raise ValueError("The stop is already at the entry or better.")
        done = {"close": "Closed", "breakeven": "Stop moved to entry for", "cancel": "Cancelled"}[action]
        if self.dry():
            return {"message": f"Dry run, nothing sent: {action} {x.symbol} #{x.ticket}"}
        {"close": self.br.close, "cancel": self.br.cancel, "breakeven": lambda p: self.br.set_stop(p, p.price_open)}[action](x)
        logging.info("%s #%s", action, x.ticket)
        return {"message": f"{done} {x.symbol} #{x.ticket}"}

    # ---- screens ----
    def state(self, symbol):
        a, magic = self.br.account(), self.cfg["magic"]
        kinds = {2: "Buy limit", 3: "Sell limit", 4: "Buy stop", 5: "Sell stop", 6: "Buy stop limit", 7: "Sell stop limit"}
        return {"sample": self.br.sample, "demo": self.br.is_demo(), "dry": self.dry(), "blocked": self.blocked(),
                "halt": (self.base / "HALT").exists(), "server": a.server, "currency": a.currency, "balance": a.balance,
                "equity": a.equity, "quote": self.br.quote(self.check_symbol(symbol)),
                "positions": [{"ticket": p.ticket, "symbol": p.symbol, "side": 1 if p.type == journal.BUY else -1, "lots": p.volume,
                               "entry": p.price_open, "price": p.price_current, "stop": p.sl or None, "target": p.tp or None,
                               "net": p.profit + p.swap, "bot": p.magic == magic} for p in self.br.positions()],
                "orders": [{"ticket": o.ticket, "symbol": o.symbol, "kind": kinds.get(o.type, "Order"), "lots": o.volume_current,
                            "entry": o.price_open, "stop": o.sl or None, "target": o.tp or None} for o in self.br.orders()]}

    def bars(self, symbol, tf, n):
        if tf not in TIMEFRAMES:
            raise ValueError("Unknown timeframe.")
        df = self.br.bars(self.check_symbol(symbol), tf, max(1, min(n, 5000)))
        return [[int(t.timestamp()), *map(float, r)] for t, r in zip(df.index, df.to_numpy())]

    def scan(self):
        """The bot's own rules, on every Market Watch symbol, using closed 4-hour bars."""
        rows, names, s = [], self.br.symbols(), self.cfg["strategy"]
        for name in names[:MAX_SCAN]:
            row = {"symbol": name}
            try:
                with contextlib.suppress(IndexError):
                    df = self.br.bars(name, "H4", 2000).iloc[:-1]
                    q, last, lv = self.br.quote(name), strategy.signals(df, s).iloc[-1], strategy.daily_levels(df, s).iloc[-1]
                    close, atr = float(df["close"].iloc[-1]), float(last["atr"])
                    if not (math.isfinite(lv["trend"]) and math.isfinite(atr) and atr > 0):
                        raise RuntimeError
                    up = close > lv["trend"]
                    row.update(close=close, digits=q["digits"], trend="Up" if up else "Down",
                               away=(lv["hi"] - close if up else close - lv["lo"]) / atr, spread=(q["ask"] - q["bid"]) / atr * 100,
                               move=(close / float(df["close"].iloc[-7]) - 1) * 100, signal=int(last["signal"]), kind=last["kind"])
            except RuntimeError:
                pass  # shown as 'not enough history'
            rows.append(row)
        return {"rows": rows, "skipped": max(0, len(names) - MAX_SCAN), "shorts": s["allow_short"]}

    def test(self):
        if not self.testing.acquire(blocking=False):
            raise ValueError("A test is already running.")
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                if self.br.sample:
                    print("RANDOM made-up prices. These numbers say nothing about gold.")
                    ok = backtest.report(backtest.synthetic(), self.cfg, save=False)
                else:
                    with self.lock:
                        self.br.cl.connect()
                        df = self.br.cl.history()
                    (BASE / "data").mkdir(exist_ok=True)
                    df.to_csv(BASE / "data/h4.csv")
                    ok = backtest.report(backtest.load_csv(BASE / "data/h4.csv"), self.cfg)
            return {"passed": ok, "text": out.getvalue().strip()}
        except SystemExit as e:
            raise ValueError(str(e)) from None
        finally:
            self.testing.release()

    def handle(self, method, path, q, body):
        if (method, path) == ("POST", "/api/test"):
            return self.test()  # takes seconds, so it must not hold the lock the live prices need
        with self.lock:
            try:
                if method == "GET":
                    if path == "/api/symbols":
                        names = self.br.symbols()
                        return {"symbols": names, "first": self.cfg["symbol"] if self.cfg["symbol"] in names else (names or [""])[0],
                                "risk": self.cfg["risk"]["risk_per_trade_pct"]}
                    if path == "/api/state":
                        return self.state(q.get("symbol"))
                    if path == "/api/bars":
                        return self.bars(q.get("symbol"), q.get("tf"), int(q.get("n", 3000)))
                    if path == "/api/scan":
                        return self.scan()
                elif path == "/api/plan":
                    return self.plan(body)
                elif path == "/api/order":
                    return self.order(body)
                elif path in ("/api/close", "/api/breakeven", "/api/cancel"):
                    return self.change(path[5:], body)
            except RuntimeError:
                with contextlib.suppress(Exception):  # MT5 may have restarted: reconnect for the next request
                    self.br.shutdown()
                    self.br.connect()
                raise
        raise LookupError


def make_server(ws, port):
    token = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def reply(self, code, data, kind="application/json"):
            raw = (data if isinstance(data, str) else json.dumps(data)).encode()
            self.send_response(code)
            for k, v in (("Content-Type", kind + "; charset=utf-8"), ("Content-Length", str(len(raw))), ("Cache-Control", "no-store"),
                         ("X-Frame-Options", "SAMEORIGIN"), ("X-Content-Type-Options", "nosniff")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def run(self, method):
            # Other websites open in the browser must not be able to read this or place orders through it
            if self.headers.get("Host") not in (f"127.0.0.1:{port_()}", f"localhost:{port_()}"):
                return self.reply(403, {"error": "Forbidden"})
            url, body = urlsplit(self.path), {}
            try:
                if method == "POST":
                    if not secrets.compare_digest(self.headers.get("X-Token", ""), token):
                        return self.reply(403, {"error": "The workstation was restarted. Reload this page."})
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 10000)) or "{}")
                    if not isinstance(body, dict):
                        raise ValueError("Bad request.")
                elif url.path == "/":
                    return self.reply(200, (BASE / "workstation.html").read_text(encoding="utf-8").replace("__TOKEN__", token), "text/html")
                elif url.path == "/journal":
                    with ws.lock:
                        data = ws.br.journal_data()
                    return self.reply(200, journal.page(data), "text/html")
                return self.reply(200, ws.handle(method, url.path, {k: v[0] for k, v in parse_qs(url.query).items()}, body))
            except LookupError:
                self.reply(404, {"error": "Not found"})
            except ValueError as e:
                self.reply(400, {"error": str(e)})
            except RuntimeError as e:
                self.reply(503, {"error": str(e)})
            except (BrokenPipeError, ConnectionError):
                pass
            except Exception:
                logging.exception("Request failed")
                self.reply(500, {"error": "Something went wrong. Details are in the workstation window."})

        def do_GET(self): self.run("GET")
        def do_POST(self): self.run("POST")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True

    def port_(): return srv.server_address[1]
    return srv


def main():
    ap = argparse.ArgumentParser(description="Trading workstation on this computer only.")
    ap.add_argument("--sample", action="store_true", help="made-up prices, needs no MT5")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="do not open the browser")
    a, cfg = ap.parse_args(), load_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        ws = Workstation(cfg, SampleBroker(cfg) if a.sample else MT5Broker(cfg))
        srv = make_server(ws, a.port)
    except RuntimeError as e:
        raise SystemExit(str(e))
    except OSError as e:
        raise SystemExit(f"Cannot use port {a.port} ({e}). Is it already running? Otherwise try --port 8766.")
    url = f"http://127.0.0.1:{a.port}/"
    print(f"Workstation running at {url}  Press Ctrl+C to stop.")
    if not a.no_open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Stopped. Open trades and pending orders stay at the broker.")
    finally:
        ws.br.shutdown()


if __name__ == "__main__":
    main()
