"""News blackout. It can only block new trades. Events come from news/events.csv, which you fill in (UTC times)."""
import csv
import datetime as dt


def load_events(path):
    out = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(x for x in f if x.strip() and not x.lstrip().startswith("#")):
            t = dt.datetime.fromisoformat(r["time_utc"].strip().replace("Z", "+00:00"))
            out.append((t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc), (r.get("title") or "event").strip()))
    return sorted(out)


def upcoming(events, now):
    return sum(t >= now for t, _ in events)


def blackout(events, now, n):
    for t, title in events:
        if t - dt.timedelta(minutes=n["before_min"]) <= now <= t + dt.timedelta(minutes=n["after_min"]):
            return f"news blackout: {title} at {t:%Y-%m-%d %H:%M} UTC"
    return None
