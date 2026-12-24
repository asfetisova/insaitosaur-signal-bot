"""What is due now. One check every 15 minutes runs whatever is due, so tasks
missed while the Mac was off are done as soon as it is back."""
from __future__ import annotations

import datetime as dt

# used when config.yaml (kept by the user between updates) has no such section yet
DEFAULTS = {
    "quarter_slice": {"months": [4, 10], "day": 2, "time": "10:37"},
    "halfyear_slice": {"months": [1, 7], "day": 2, "time": "10:37"},
    "news": {"time": "09:41"},
    "chats": {"time": "09:53"},
}

WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}


def _t(s: str) -> dt.time:
    h, m = map(int, s.split(":"))
    return dt.time(h, m)


def due(now: dt.datetime, state, sch: dict) -> list[str]:
    """Names of tasks to run now. `now` is local time."""
    today, out = now.date(), []

    if now.time() >= _t(sch["legal"]["time"]) and state.get("legal_run_date") != today.isoformat():
        out.append("legal")

    news = sch.get("news") or DEFAULTS["news"]
    if now.time() >= _t(news["time"]) and state.get("news_run_date") != today.isoformat():
        out.append("news")

    chats = sch.get("chats") or DEFAULTS["chats"]
    if now.time() >= _t(chats["time"]) and state.get("chats_run_date") != today.isoformat():
        out.append("chats")

    wd = WEEKDAYS[sch["digest"]["weekday"]]
    start = today - dt.timedelta(days=(today.weekday() - wd) % 7)       # this week's digest day
    start_at = dt.datetime.combine(start, _t(sch["digest"]["time"]))
    if now.replace(tzinfo=None) >= start_at and state.get("digest_sent_for") != start.isoformat():
        out.append("digest")

    if now.time() >= _t(sch["graveyard_check"]["time"]) and state.get("graveyard_check_date") != today.isoformat():
        out.append("graveyard")

    for name, key, conf in (("graveyard_full", "graveyard_full_done", "graveyard_full"),
                            ("launches", "launches_done", "launches_review"),
                            ("quarter", "quarter_done", "quarter_slice"),
                            ("halfyear", "halfyear_done", "halfyear_slice")):
        g = sch.get(conf) or DEFAULTS.get(conf)
        if not g:
            continue
        if today.month in g["months"] and today.day >= g["day"] and now.time() >= _t(g["time"]) \
                and state.get(key) != f"{today:%Y-%m}":
            out.append(name)
    return out


def mark(name: str, now: dt.datetime, state, sch: dict) -> None:
    today = now.date()
    if name == "legal":
        state.set("legal_run_date", today.isoformat())
    elif name == "news":
        state.set("news_run_date", today.isoformat())
    elif name == "chats":
        state.set("chats_run_date", today.isoformat())
    elif name == "digest":
        wd = WEEKDAYS[sch["digest"]["weekday"]]
        state.set("digest_sent_for", (today - dt.timedelta(days=(today.weekday() - wd) % 7)).isoformat())
    elif name == "graveyard":
        state.set("graveyard_check_date", today.isoformat())
    elif name == "graveyard_full":
        state.set("graveyard_full_done", f"{today:%Y-%m}")
    elif name in ("launches", "quarter", "halfyear"):
        state.set(f"{name}_done", f"{today:%Y-%m}")
