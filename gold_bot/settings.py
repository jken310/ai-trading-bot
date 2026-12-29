"""Config loading and sanity checks."""
from pathlib import Path

import yaml

BASE = Path(__file__).resolve().parent


def load_config(path=None):
    with open(path or BASE / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    validate(cfg)
    return cfg


def validate(cfg):
    s, r, b, n = cfg["strategy"], cfg["risk"], cfg["backtest"], cfg["news"]
    checks = [
        (cfg["mode"] in ("demo", "live"), "mode must be demo or live"),
        (isinstance(cfg["dry_run"], bool), "dry_run must be true or false"),
        (isinstance(s["allow_short"], bool), "strategy.allow_short must be true or false"),
        (s["use_breakout"] or s["use_pullback"], "enable at least one entry"),
        (s["stop_atr"] > 0 and s["trail_atr"] > 0, "stop_atr and trail_atr must be > 0"),
        (0 < s["pullback_fast"] < s["pullback_slow"], "pullback_fast must be below pullback_slow"),
        (0 < r["risk_per_trade_pct"] <= 1, "risk_per_trade_pct must be in (0, 1]"),
        (0 < r["max_leverage"] <= 10, "max_leverage must be in (0, 10]"),
        (r["risk_per_trade_pct"] <= r["max_daily_loss_pct"] <= 10, "max_daily_loss_pct must be between risk_per_trade_pct and 10"),
        (0 < r["max_drawdown_pct"] <= 30, "max_drawdown_pct must be in (0, 30]"),
        (n["before_min"] >= 0 and n["after_min"] >= 0, "news minutes must be >= 0"),
        (b["spread"] >= 0 and b["slippage"] >= 0, "costs must be >= 0"),
        (0 < cfg["validation"]["holdout_frac"] < 1, "holdout_frac must be between 0 and 1"),
    ]
    errs = [msg for ok, msg in checks if not ok]
    if errs:
        raise SystemExit("Config errors:\n - " + "\n - ".join(errs))


def fingerprint(cfg):
    """What a backtest verdict applies to. The bot refuses live trading if this has changed since."""
    return {"symbol": cfg["symbol"], "strategy": cfg["strategy"], "backtest": cfg["backtest"],
            "validation": cfg["validation"],
            "sizing": {k: cfg["risk"][k] for k in ("risk_per_trade_pct", "max_leverage", "max_lots")}}
