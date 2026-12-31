# Gold trend-following baseline (MetaTrader 5)

Rules only, no machine learning. Buys gold above its 200-day average on a 20-day breakout or a pullback,
risks 0.5% per trade, and exits only through a trailing stop. All settings are in `config.yaml`.

This is a test bed, not a promise of profit. Most retail traders lose money on leveraged products.

## Use

1. `pip install -r requirements.txt`, then open MT5 and log in to a **demo** account.
2. `python bot.py --check` (read-only): account type, spread, swap, and the account size needed.
3. `python backtest.py --mt5`: downloads history, tests it and prints PASSED or FAILED.
4. `python bot.py`: runs in dry-run. It logs decisions to `logs/decisions.csv` and sends nothing.
5. To place demo orders: fill in `news/events.csv` (UTC), set `dry_run: false`, and switch on Algo Trading in MT5.

The PC, MT5 and the bot must all stay running. If the bot is off, the broker still holds each trade's last stop,
but the stop no longer trails.

## Workstation

`python workstation.py` opens a trading screen in your browser, using the account MT5 is logged in to.
`python workstation.py --sample` shows it with made-up prices and a pretend account. No MT5 needed.

| Tab | What it does |
|---|---|
| Chart | Candles from your broker, EMA/SMA/RSI, trend lines, levels, Fibonacci, boxes, measuring. Drawings are kept per symbol in your browser |
| Trade assistant | Works out the lot size from your stop and risk, then places market, limit or stop orders after you confirm |
| Replay | Hides later candles and plays them one by one, with practice trades. Spread and fees are not counted |
| Scanner | The bot's own rules on every symbol in Market Watch. They were written for gold only |
| Strategy test | Same as `backtest.py --mt5` |
| Journal | Same as `journal.py`, refreshed each time you open the tab |

- **Demo accounts only**, whatever `mode` says. With `dry_run: true`, orders are checked but not sent. That setting is shared
  with the bot: setting it to false lets both of them send orders.
- Every order needs a stop. Risk is capped at 1% per trade, and `max_leverage`, `max_lots`, `HALT` and the daily loss limit
  (whole account) apply. News only shows a warning here. The bot's limits on trades per day and losing streaks do not apply.
- The bot ignores trades you place here and does not trail their stops.
- It is reachable only from this computer. Close the window or press Ctrl+C to stop it; trades stay at the broker.

## Trade journal

`python journal.py` reads your closed trades from MT5 and opens a dashboard in your browser: net result, win rate,
average win and loss, drawdown, results by month, and every trade. It never sends orders.

- It covers the **whole account**, including trades placed by hand or on your phone. Use the filters to see only this bot.
- `python journal.py --watch` keeps it up to date every minute until you press Ctrl+C.
- `python journal.py --sample` shows it with made-up trades. No MT5 needed.

The page is saved as `results/journal.html`. It contains your trading history, so share it with care. Dry-run decisions
are not trades and do not appear. R is the net result divided by the money at risk at the stop sent with the opening order;
it is blank if that order had no stop. Trades count once fully closed, on the day they closed (broker server time).

## Stopping it

- Create a file named `KILL` in this folder: the program stops. Delete it before the next start.
- A file named `HALT` means no new trades, while open trades are still managed. The bot writes it by itself at
  10% below peak equity. Review, then delete it. A withdrawal looks like a loss to this check: delete the
  account's entry in `state.json` after moving money.

## Locks

- `mode: demo` refuses to run on a real account, and re-checks this every cycle and before every order.
- `mode: live` also needs a PASSED backtest of the exact current config and the environment variable
  `GOLDBOT_CONFIRM_LIVE=I_ACCEPT_THE_RISK`.
- Trades are skipped, never rounded up, when the smallest lot would exceed your risk limit.

## What the backtest leaves out

The news blackout, the daily limits and the drawdown halt are not simulated. Spread, slippage and swap are fixed
assumptions in `config.yaml`; real ones widen around news and at the daily rollover. A stop can fill far beyond
its level when the market gaps.

## Tests

`python -m unittest discover -s tests -v`
