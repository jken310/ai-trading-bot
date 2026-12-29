"""Hard risk gates. These run before every order and must never be bypassed."""
import math
import os


class RiskManager:
    def __init__(self, risk_cfg):
        self.c = risk_cfg

    def lots(self, balance, stop_distance, info):
        """Volume that loses about risk_per_trade_pct of balance at the stop. Rounds DOWN; 0 = can't afford it."""
        loss_per_lot = stop_distance / info.trade_tick_size * info.trade_tick_value
        if not loss_per_lot > 0:
            return 0.0
        vol = min(balance * self.c["risk_per_trade_pct"] / 100 / loss_per_lot, info.volume_max, self.c["max_lots"])
        vol = round(math.floor(vol / info.volume_step + 1e-9) * info.volume_step, 8)
        return vol if vol >= info.volume_min else 0.0

    def drawdown_breached(self, equity, peak):
        return peak > 0 and equity <= peak * (1 - self.c["max_drawdown_pct"] / 100)

    def can_trade(self, *, balance, day_pnl, open_positions, trades_today, spread_price, consec_losses):
        if os.path.exists("KILL") or os.path.exists("HALT"):
            return False, "KILL/HALT file present"
        if day_pnl <= -balance * self.c["max_daily_loss_pct"] / 100:
            return False, f"daily loss limit hit ({day_pnl:.2f})"
        if consec_losses >= self.c["max_consecutive_losses"]:
            return False, f"{consec_losses} consecutive losses today"
        if open_positions >= self.c["max_open_positions"]:
            return False, "position already open"
        if trades_today >= self.c["max_trades_per_day"]:
            return False, "max trades per day"
        if spread_price > self.c["max_spread_price"]:
            return False, f"spread too wide ({spread_price:.2f})"
        return True, "ok"
