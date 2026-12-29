# Gold trend-following bot (MetaTrader 5)

A simple rule-based baseline for XAUUSD, with a backtester. No machine learning: any later addition should have to
beat this first.

**It has not been tested on real gold prices or a real MT5 terminal yet.** Step 4 below does the first. No strategy is
guaranteed to profit, and leveraged gold can lose money faster than a stop can protect you. This is not financial advice.

## The rules

| Part | Rule |
|---|---|
| Trend | Longs only above the 200-day average, shorts only below it |
| Entry | A 4-hour bar closes beyond the high/low of the last 20 completed days |
| Stop | 2.5 x daily ATR (average true range) from entry |
| Exit | Trailing stop, 3 x daily ATR from the best price since entry. No profit target |
| Size | 0.5% of balance lost if the initial stop is hit |

It holds positions for days or weeks, including overnight, over weekends and through news. Prices can gap past the stop.

## Setup (Windows, MT5 installed and logged in to a DEMO account)

1. `pip install -r requirements.txt`
2. In MT5, enable the "Algo Trading" button, and set Options > Charts > Max bars in chart to 100000 or more.
3. In `config.yaml`, set `symbol` to your broker's name for gold and replace the costs under `backtest:` with your broker's
   (spread, commission, and overnight swap converted to % per year).
4. `python backtest.py --mt5` and read the VALIDATION line. On any OS, you can use a 4-hour MT5 export instead:
   `python backtest.py --csv data/xauusd_h4.csv`
5. Add upcoming events to `news/events.csv` (UTC), e.g. `2027-01-13T13:30:00Z,US CPI,high`. Every row blocks new entries for
   30 minutes either side. Take the dates from a calendar you trust.
6. `python bot.py` logs decisions only (`dry_run: true`). See `logs/decisions.csv`.
7. Set `dry_run: false` to place demo orders. The bot refuses if the backtest failed, or if you changed the strategy since.

## Things to know first

- **Account size.** The smallest lot is usually 0.01 (1 oz), so it risks 2.5 x daily ATR in dollars. With a daily ATR of $40
  that is $100, which needs a $20,000 balance at 0.5% risk. If the balance is too small the bot skips the trade rather than
  risk more. The backtest prints the balance needed.
- **Few trades.** Expect very roughly 7 a year, so the 100-trade minimum needs 13+ years of data. If your broker has less, it
  will fail for lack of evidence. That is the correct answer, not a setting to loosen.
- **Don't tune until it passes.** Trying many settings on the same history finds luck. On pure random prices, 1 run in 60
  passed validation by chance.
- **Costs assume a USD account** in the backtest. The live bot uses your broker's own tick values.

## Safety controls

- `mode: demo` refuses to run on a real account, and re-checks before every order. Live needs `mode: live` and
  env `GOLDBOT_CONFIRM_LIVE=I_ACCEPT_THE_RISK`.
- Create a file named `KILL` to stop the bot. Open positions keep their broker-side stop, but it stops trailing.
- A 10% fall from peak equity closes the bot's positions and writes `HALT`, which blocks restarts until you delete it. Also
  delete `state.json` (the stored peak) after a withdrawal, or once you have reviewed a halt.
- Limits on daily loss, losing streak, trades per day, spread and lot size stop new entries.
- Use an account with no other gold trades. On a netting account they would be merged with the bot's.

The backtest does not model the news blackout, the spread limit or the daily limits. It reports when the drawdown halt would
have triggered.

Tests: `python -m unittest discover -s tests`
