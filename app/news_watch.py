"""Daily scan of news feeds (RSS/Atom) → signals.

Two steps keep it cheap and quiet. First the model looks through the day's headlines
in batches and picks the few that may point at demand for training. Then every pick
is judged separately, strictly, and only what passes is written to «Сигналы рынка»
with its own batch label, a daily limit and the «человеком не проверено» note.
"""
from __future__ import annotations

import datetime as dt
import html
import logging
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import requests

from .llm import BadAnswer
from .signals import Signal, SignalStore, short

log = logging.getLogger(__name__)
UA = {"User-Agent": "Mozilla/5.0 (compatible; signal-bot/1.0; RSS reader)"}
MAX_BYTES = 5_000_000
BATCH = 50                  # headlines per one «pick» request
FAILS_TO_REPORT = 3         # a feed silent for this many runs in a row is reported once
TAG_RE = re.compile(r"<[^>]+>")


def _text(s: str | None) -> str:
    return " ".join(html.unescape(TAG_RE.sub(" ", s or "")).split())


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _date(s: str | None) -> dt.datetime | None:
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)                      # RSS: «Mon, 14 Dec 2026 09:00:00 +0300»
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))   # Atom
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def parse_feed(data: bytes, name: str) -> list[dict]:
    """RSS 2.0 or Atom → [{source, title, summary, url, date}]."""
    if len(data) > MAX_BYTES or b"<!ENTITY" in data:
        raise ValueError("лента слишком большая или с неожиданной разметкой")
    root = ET.fromstring(data)
    out = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        f: dict[str, str] = {}
        for ch in el:
            k = _local(ch.tag)
            if k == "link":
                href = ch.get("href")
                if href and ch.get("rel", "alternate") != "alternate":
                    continue
                f.setdefault("link", (href or ch.text or "").strip())
            elif k in ("title", "description", "summary", "pubdate", "published", "updated", "date", "guid", "id"):
                f.setdefault(k, (ch.text or "").strip())
        link = f.get("link") or f.get("guid") or ""
        title = _text(f.get("title"))
        if not title or not link.startswith("http"):
            continue
        out.append({"source": name, "title": title,
                    "summary": _text(f.get("description") or f.get("summary"))[:400], "url": link,
                    "date": _date(f.get("pubdate") or f.get("published") or f.get("updated") or f.get("date"))})
    return out


def fetch_feed(url: str, session=None) -> bytes:
    r = (session or requests).get(url, headers=UA, timeout=(15, 30))
    r.raise_for_status()
    return r.content


def _key(title: str) -> str:
    return re.sub(r"\W+", "", title.lower())


def run(cfg: dict, store: SignalStore, state, llm=None, dry_run: bool = False, session=None,
        now: dt.datetime | None = None) -> list[str]:
    nw = cfg.get("news_watch") or {}
    feeds = nw.get("feeds") or {}
    if not feeds:
        return ["В config.yaml нет лент новостей (news_watch → feeds)."] if dry_run else []
    if not nw.get("enabled") and not dry_run:      # a dry run works even while the daily job is off
        return []
    if not llm:
        return ["Мониторинг новостей выключен: нет ANTHROPIC_API_KEY (без модели новости не отобрать)."]
    now = now or dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(hours=nw.get("lookback_hours", 36))
    seen_list = list(state.get("news_seen", []))
    seen = set(seen_list)
    fails = dict(state.get("news_feed_fails", {}))
    report, notes, items, opened, titles = [], [], [], 0, set()

    # --- 1. feeds ----------------------------------------------------------
    for name, url in feeds.items():
        try:
            got = parse_feed(fetch_feed(url, session), name)
        except Exception as e:
            fails[name] = fails.get(name, 0) + 1
            log.warning("лента «%s» не открылась (%s: %s), подряд: %d", name, e.__class__.__name__, str(e)[:150], fails[name])
            if dry_run:
                report.append(f"❌ лента «{name}» не открылась: {e.__class__.__name__}: {str(e)[:120]}")
            elif fails[name] == FAILS_TO_REPORT:
                notes.append(f"⚠️ Лента «{name}» не открывается {FAILS_TO_REPORT} запуска подряд. "
                             "Проверьте адрес в config.yaml (news_watch → feeds) или уберите её.")
            continue
        opened += 1
        fails.pop(name, None)
        fresh = [i for i in got if i["url"] not in seen and (i["date"] is None or i["date"] >= since)]
        fresh.sort(key=lambda i: i["date"] or now, reverse=True)
        fresh = fresh[:nw.get("items_per_feed", 60)]
        if dry_run:
            report.append(f"лента «{name}»: {len(got)} заголовков, новых {len(fresh)}")
        for i in fresh:                       # the same story from two feeds goes to the model once
            if _key(i["title"]) not in titles:
                titles.add(_key(i["title"]))
                items.append(i)
    if not opened:
        raise RuntimeError("ни одна лента новостей не открылась: " + ", ".join(feeds))

    # --- 2. the model picks candidates from headlines ------------------------
    picks, done, llm_down = [], [], False
    for start in range(0, len(items), BATCH):
        chunk = items[start:start + BATCH]
        try:
            idx = llm.pick_news(chunk)
        except BadAnswer:
            log.warning("не разобрала ответ модели по пачке заголовков, повторю в следующий запуск")
            continue                          # not marked seen: retried next run
        except Exception as e:
            log.exception("pick_news failed")
            report.append(f"Модель недоступна ({e.__class__.__name__}: {str(e)[:150]}). "
                          "Остальные новости проверю в следующий запуск.")
            llm_down = True
            break
        done += chunk
        picks += [chunk[n] for n in dict.fromkeys(idx) if isinstance(n, int) and 0 <= n < len(chunk)]

    # --- 3. every candidate is judged separately -----------------------------
    clusters = store.clusters()
    types = {t.lower(): t for t in store.source_types()}
    source_type = types.get(str(nw.get("source_type", "other")).lower(), "")
    limit = nw.get("max_signals_per_run", 4)
    added = rejected = duplicate = 0
    retry: set[str] = set()                   # picks the model could not judge: not marked seen
    taken: list[str] = []                     # shown to the model, so one story is not taken twice
    for n, it in enumerate(picks):
        if llm_down or added >= limit:
            if llm_down:
                retry.update(p["url"] for p in picks[n:])
            else:
                log.info("лимит %d сигналов за запуск: без разбора остались %d кандидатов", limit, len(picks) - n)
                if dry_run:
                    report.append(f"Достигнут лимит {limit} за запуск, без разбора остались: {len(picks) - n}.")
            break
        try:
            verdict = llm.classify_news(it, clusters, taken)
        except BadAnswer:
            log.warning("не разобрала ответ модели по новости %s", it["url"])
            retry.add(it["url"])
            continue
        except Exception as e:
            log.exception("classify_news failed")
            report.append(f"Модель недоступна ({e.__class__.__name__}: {str(e)[:150]}). "
                          "Остальные новости проверю в следующий запуск.")
            llm_down = True
            retry.update(p["url"] for p in picks[n:])
            break
        cluster = next((c for c in clusters if verdict and c.lower() == str(verdict.get("cluster", "")).strip().lower()), "")
        if not verdict or not cluster:
            log.info("отклонено моделью: [%s] %s", it["source"], it["title"][:200])
            if dry_run:
                report.append(f"  отклонено: [{it['source']}] {it['title'][:110]}")
            rejected += 1
            continue
        when = f", опубликовано {it['date']:%d.%m.%Y}" if it["date"] else ""
        sig = Signal(title=short(verdict.get("title") or it["title"]),
                     observation=verdict.get("observation") or it["title"], why=verdict.get("why", ""),
                     cluster=cluster, evidence=it["url"], source=f"{it['source']}{when}",
                     source_type=source_type, batch=cfg["signal_defaults"].get("batch_news", "Автоподтяжка: новости"),
                     limitations=(f"Автоподтяжка новостей {dt.date.today():%d.%m.%Y}, отобрано моделью по заголовку "
                                  "и анонсу. Человеком не проверено: прочитать новость и решить, есть ли спрос на обучение."))
        if dry_run:
            report.append(f"✅ ВЗЯТО ({sig.cluster}): {sig.title}\n   {sig.observation}\n   Почему: {sig.why}\n   {it['url']}")
        else:
            if store.exists_with_evidence(it["url"]):
                duplicate += 1
                continue
            page = store.save(sig)
            report.append(f"{page['_sid']} ({sig.cluster}): {sig.title} — {page.get('url', '')}")
        log.info("взято%s (%s): [%s] %s", " (пробный запуск)" if dry_run else "", sig.cluster, it["source"], sig.title)
        taken.append(f"{it['title']} / {sig.title}")
        added += 1

    log.info("Новости%s: лент открылось %d из %d, новых заголовков %d, кандидатов %d; отклонено %d, уже в базе %d, взято %d",
             " (пробный запуск)" if dry_run else "", opened, len(feeds), len(items), len(picks), rejected, duplicate, added)
    if dry_run:
        report.append(f"Итог: новых заголовков {len(items)}, кандидатов {len(picks)}, отклонено {rejected}, взято {added}.")
    else:
        new = [i["url"] for i in done if i["url"] not in retry and i["url"] not in seen]
        state.set("news_seen", (seen_list + new)[-8000:])
        state.set("news_feed_fails", fails)
    return report + notes
