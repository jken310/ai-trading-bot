"""Config loading and sanity checks, shared by the backtester and the bot."""
import yaml

TF_SECONDS = {"M30": 1800, "H1": 3600, "H4": 14400}


def load_config(path="config.yaml"):
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    validate(cfg)
    return cfg


def validate(cfg):
    s, r, n, b = cfg["strategy"], cfg["risk"], cfg["news"], cfg["backtest"]
    checks = [
        (cfg["mode"] in ("demo", "live"), "mode must be demo or live"),
        (isinstance(cfg["dry_run"], bool), "dry_run must be true or false"),
        (cfg["timeframe"] in TF_SECONDS, f"timeframe must be one of {list(TF_SECONDS)}"),
        (min(s["trend_days"], s["breakout_days"], s["atr_days"]) >= 2, "strategy day counts must be >= 2"),
        (s["stop_atr"] > 0 and s["trail_atr"] > 0, "stop_atr and trail_atr must be > 0"),
        (s["cooldown_bars"] >= 0, "cooldown_bars must be >= 0"),
        (0 < r["risk_per_trade_pct"] <= 2, "risk_per_trade_pct must be in (0, 2]"),
        (r["risk_per_trade_pct"] <= r["max_daily_loss_pct"] <= 10,
         "max_daily_loss_pct must be between risk_per_trade_pct and 10"),
        (0 < r["max_drawdown_pct"] <= 50, "max_drawdown_pct must be in (0, 50]"),
        (r["max_open_positions"] == 1, "max_open_positions must be 1 (the backtest only models one)"),
        (r["max_lots"] > 0 and r["max_spread_price"] > 0, "max_lots and max_spread_price must be > 0"),
        (min(n["blackout_before_min"], n["blackout_after_min"]) >= 0, "news blackout minutes must be >= 0"),
        (min(b["spread_price"], b["slippage_price"], b["commission_per_lot"]) >= 0, "costs must be >= 0"),
    ]
    errs = [msg for ok, msg in checks if not ok]
    if errs:
        raise SystemExit("Config errors:\n - " + "\n - ".join(errs))


def validated_params(cfg):
    """What the backtest verdict applies to. The bot refuses orders if this no longer matches."""
    return {"symbol": cfg["symbol"], "timeframe": cfg["timeframe"], "strategy": dict(cfg["strategy"])}
