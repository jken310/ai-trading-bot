"""Blocks new entries around events the user lists in news/events.csv (times in UTC)."""
import csv
import datetime as dt


class NewsCalendar:
    def __init__(self, cfg):
        self.before = dt.timedelta(minutes=cfg["blackout_before_min"])
        self.after = dt.timedelta(minutes=cfg["blackout_after_min"])
        self.events = []
        with open(cfg["events_file"], newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(line for line in f if line.strip() and not line.startswith("#")):
                t = dt.datetime.fromisoformat(r["time_utc"].strip().replace("Z", "+00:00"))
                t = t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
                self.events.append((t, (r.get("title") or "event").strip()))

    def upcoming(self, now):
        return sum(t >= now for t, _ in self.events)

    def block(self, now):
        for t, title in self.events:
            if t - self.before <= now <= t + self.after:
                return f"news blackout: {title} at {t:%Y-%m-%d %H:%M}Z"
        return None
