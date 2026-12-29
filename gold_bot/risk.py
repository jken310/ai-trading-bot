"""Hard risk limits. Every order goes through size() and can_trade(). Do not bypass them."""
import math


def size(equity, loss_per_lot, value_per_lot, step, vmin, vmax, r):
    """Lots so that hitting the stop loses at most risk_per_trade_pct of equity. Always rounds DOWN.
    Returns 0 when even the broker's smallest size would risk too much."""
    if min(equity, loss_per_lot, value_per_lot, step) <= 0:
        return 0.0
    lots = min(equity * r["risk_per_trade_pct"] / 100 / loss_per_lot,
               equity * r["max_leverage"] / value_per_lot, r["max_lots"], vmax)
    lots = round(math.floor(lots / step + 1e-9) * step, 8)
    return lots if lots >= vmin - 1e-9 else 0.0


def drawdown_breached(equity, peak, r):
    return peak > 0 and equity <= peak * (1 - r["max_drawdown_pct"] / 100)


def can_trade(r, *, equity, day_pnl, open_positions, trades_today, consec_losses, halted):
    """(allowed, reason). day_pnl includes floating profit and loss."""
    if halted:
        return False, "HALT file present"
    if day_pnl <= -equity * r["max_daily_loss_pct"] / 100:
        return False, f"daily loss limit hit ({day_pnl:.2f})"
    if consec_losses >= r["max_consecutive_losses"]:
        return False, f"{consec_losses} losses in a row today"
    if open_positions >= 1:
        return False, "already in a trade"
    if trades_today >= r["max_trades_per_day"]:
        return False, "max trades per day"
    return True, "ok"
