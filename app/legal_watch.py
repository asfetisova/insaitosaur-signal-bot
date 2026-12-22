"""Daily pull of new federal acts from publication.pravo.gov.ru → signals.

Covers federal laws, government decrees and ministry orders — including
Минтруд orders approving professional standards. regulation.gov.ru (drafts)
did not answer from the host Mac on 18.11.2026, so it is not used.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import time

import requests

from .llm import BadAnswer
from .signals import Signal, SignalStore, short

log = logging.getLogger(__name__)
API = "http://publication.pravo.gov.ru/api/Documents"
DOC_URL = "http://publication.pravo.gov.ru/document/{eo}"


RETRY_PAUSES = (20, 60)     # seconds before the 2nd and the 3rd attempt


def _get(s, params: dict, sleep=time.sleep):
    """One page of the feed. The site sometimes does not answer for a minute: try three
    times before giving up, so a single hiccup does not raise an alert."""
    for attempt in range(len(RETRY_PAUSES) + 1):
        try:
            r = s.get(API, params=params, timeout=(20, 60))
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            if attempt == len(RETRY_PAUSES):
                raise
            log.warning("pravo.gov.ru не ответил (%s), попытка %d из %d через %d с",
                        e.__class__.__name__, attempt + 2, len(RETRY_PAUSES) + 1, RETRY_PAUSES[attempt])
            sleep(RETRY_PAUSES[attempt])


def fetch_new(blocks: list[str], since: dt.date, session=None, sleep=time.sleep) -> list[dict]:
    s = session or requests.Session()
    out = []
    for block in blocks:
        for index in range(1, 30):
            r = _get(s, {"block": block, "PageSize": 100, "Index": index}, sleep)
            items = r.json().get("items", [])
            if not items:
                break
            stop = False
            for it in items:
                pub = dt.date.fromisoformat(it["publishDateShort"][:10])
                if pub < since:
                    stop = True
                    continue
                it["_block"] = block
                out.append(it)
            if stop:
                break
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower().replace("ё", "е"))


def _has(text: str, stems: list[str]) -> list[str]:
    t = _norm(text)
    hits = []
    for stem in stems:
        # "профессиональн стандарт" → both words, as stems, in order
        parts = [re.escape(p) for p in _norm(stem).split()]
        if re.search(r"\w*\s+\w*".join(parts), t):
            hits.append(stem)
    return hits


def run(cfg: dict, store: SignalStore, state, llm=None, dry_run: bool = False, session=None,
        days: int | None = None) -> list[str]:
    lw = cfg["legal_watch"]
    if lw.get("require_llm", True) and not llm:
        return ["Автоподтяжка выключена: нет ANTHROPIC_API_KEY (без модели слишком много шума)."]
    last = state.get("legal_last_date")
    # one day of overlap; already processed documents are skipped via `seen`
    since = (dt.date.fromisoformat(last) - dt.timedelta(days=1)) if last \
        else dt.date.today() - dt.timedelta(days=lw["lookback_days"])
    limit_hit = False
    seen = set(state.get("legal_seen", []))
    if days:                              # manual check of a longer period
        since = dt.date.today() - dt.timedelta(days=days)
        seen = set()
    docs = fetch_new(lw["blocks"], since, session)
    profiles = cfg.get("profiles", {})
    clusters = {name: (profiles.get(name) or {}).get("keywords") or c.get("keywords", [])
                for name, c in cfg.get("clusters", {}).items()}

    report, added, skipped = [], 0, 0
    # counters for the log: how the day's documents were sorted out
    stat = {"new": 0, "no_words": 0, "rejected": 0, "duplicate": 0}
    for d in docs:
        if d["eoNumber"] in seen:
            continue
        stat["new"] += 1
        title = re.sub(r"<br\s*/?>", " ", d.get("title") or d.get("complexName") or "")
        train_hits = _has(title, lw["training_keywords"])
        cluster_hits = {c: _has(title, kw) for c, kw in clusters.items()}
        cluster_hits = {c: h for c, h in cluster_hits.items() if h}
        if not train_hits and not cluster_hits:
            seen.add(d["eoNumber"])
            stat["no_words"] += 1
            continue
        if not llm and not (train_hits and cluster_hits):
            seen.add(d["eoNumber"])      # without a model we need both kinds of words
            stat["no_words"] += 1
            continue

        url = DOC_URL.format(eo=d["eoNumber"])
        if llm:
            try:
                verdict = llm.classify_legal(title, clusters)
            except BadAnswer:
                log.warning("unparsable answer for %s, skipped", d["eoNumber"])
                skipped += 1
                continue                 # not marked seen: retried next run
            except Exception as e:
                log.exception("classify failed")
                report.append(f"Модель недоступна ({e.__class__.__name__}: {str(e)[:150]}). "
                              "Остальные документы проверю в следующий запуск.")
                limit_hit = True         # do not move the date forward
                break
            if not verdict:
                if dry_run:
                    report.append(f"  отклонено: {d['name'][:110]}")
                log.info("отклонено моделью: %s — %s", d["eoNumber"], " ".join(title.split())[:200])
                stat["rejected"] += 1
                seen.add(d["eoNumber"])
                continue
            cluster = verdict.get("cluster") or (next(iter(cluster_hits), ""))
            sig = Signal(title=short(verdict.get("title") or d["name"]),
                         observation=verdict.get("observation") or d["name"],
                         why=verdict.get("why", ""), cluster=cluster)
            how = "отобрано моделью"
        else:
            cluster = max(cluster_hits, key=lambda c: len(cluster_hits[c]))
            sig = Signal(title=short(d["name"]), observation=title,
                         why="Новая норма по теме кластера с требованиями к обучению, квалификации или допуску "
                             f"(совпали слова: {', '.join(train_hits + cluster_hits[cluster])}). Проверить вручную.",
                         cluster=cluster)
            how = "отобрано по ключевым словам"
        sig.evidence = url
        sig.source = f"Официальный портал правовой информации, опубликовано {d['viewDate']}"
        sig.source_type = "legal"
        sig.batch = cfg["signal_defaults"]["batch_legal"]
        sig.limitations = (f"Автоподтяжка {dt.date.today():%d.%m.%Y}, {how}. Человеком не проверено: "
                           "прочитать акт и решить, есть ли спрос на обучение.")

        if dry_run:
            report.append(f"✅ ВЗЯТО ({sig.cluster}): {sig.title}\n   {sig.observation}\n   Почему: {sig.why}\n   {url}")
        else:
            if store.exists_with_evidence(url):
                seen.add(d["eoNumber"])
                stat["duplicate"] += 1
                continue
            page = store.save(sig)
            report.append(f"{page['_sid']} ({sig.cluster}): {sig.title} — {page.get('url', '')}")
        log.info("взято%s (%s): %s — %s", " (пробный запуск)" if dry_run else "", sig.cluster, d["eoNumber"], sig.title)
        seen.add(d["eoNumber"])
        added += 1
        if added >= lw["max_signals_per_run"]:
            report.append("Достигнут лимит за запуск, остальное — завтра.")
            limit_hit = True
            break

    if skipped:
        report.append(f"Не разобрала ответ модели по {skipped} док., проверю в следующий запуск.")
    log.info("Автоподтяжка%s: с %s загружено %d актов, новых %d; без ключевых слов %d, отклонено моделью %d, "
             "уже в базе %d, не разобрано %d, взято %d",
             " (пробный запуск)" if dry_run else "", since.isoformat(), len(docs), stat["new"],
             stat["no_words"], stat["rejected"], stat["duplicate"], skipped, added)
    if not dry_run:
        state.set("legal_seen", sorted(seen)[-20000:])
        if not limit_hit:
            state.set("legal_last_date", dt.date.today().isoformat())
    return report
