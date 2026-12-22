"""Weekly digest for РБЮ: one message per chat, a short summary per cluster.

For every cluster: how many new signals, a 2–4 sentence summary of all of them
(what is happening, where the demand is, what repeats) and up to three most
repeated themes with counts. One link to the base at the end.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
from collections import defaultdict

from .signals import strip_code
from .tg import send as tg_send, send_photo

CAPTION_LIMIT = 1024

log = logging.getLogger(__name__)
TG_LIMIT = 3900


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def signals_word(n: int) -> str:
    return f"{n} {plural(n, 'сигнал', 'сигнала', 'сигналов')}"


def by_cluster(signals: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for s in signals:
        for c in [x.strip() for x in (s["cluster"] or "Без кластера").split(",") if x.strip()]:
            out[c].append(s)
    return out


def _legal_note(legal: list[dict], shown: int = 3) -> str:
    names = [html.escape(strip_code(s["title"])) for s in legal[:shown]]
    more = f" и ещё {len(legal) - shown}" if len(legal) > shown else ""
    return f"📜 Нормативка ({len(legal)}): " + "; ".join(names) + more + "."


def _news_note(news: list[dict], shown: int = 3) -> str:
    names = [html.escape(strip_code(s["title"])) for s in news[:shown]]
    more = f" и ещё {len(news) - shown}" if len(news) > shown else ""
    return f"📰 Новости ({len(news)}): " + "; ".join(names) + more + "."


def cluster_block(cluster: str, items: list[dict], llm=None, themes: int = 3, period: str | None = None,
                  legal_batch: str = "", news_batch: str = "") -> str:
    """HTML block for one cluster. period=None — weekly; otherwise a quarter/half-year slice.
    Signals from the legal feed don't go into the summary: they are listed as a note."""
    def is_legal(s):   # нормативка: auto-pulled acts and any signal with source type «legal»
        return (legal_batch and s.get("batch") == legal_batch) or (s.get("source_type") or "").lower() == "legal"
    def is_news(s):    # auto-pulled news: unchecked by a human, so a note too, not part of the summary
        return bool(news_batch) and s.get("batch") == news_batch
    legal = [s for s in items if is_legal(s)]
    news = [s for s in items if is_news(s) and not is_legal(s)]
    items = [s for s in items if not is_legal(s) and not is_news(s)]
    counts = ([signals_word(len(items))] if items else []) + ([f"нормативка {len(legal)}"] if legal else []) \
        + ([f"новости {len(news)}"] if news else [])
    lines = [f"<b>{html.escape(cluster)}</b> — " + " + ".join(counts)]
    if items:
        summary, top, candidates = "", [], []
        if llm:
            try:
                res = (llm.summarize_period(cluster, items, themes, period) if period
                       else llm.summarize_cluster(cluster, items, themes))
                summary = (res.get("summary") or "").strip()
                for t in res.get("themes") or []:
                    ids = {i for i in t.get("ids", []) if isinstance(i, int) and 0 <= i < len(items)}
                    if ids and t.get("title"):
                        top.append((t["title"].strip(), len(ids)))
                candidates = [c.strip() for c in res.get("candidates") or [] if c.strip()][:3]
            except Exception:
                log.exception("summary failed for %s", cluster)
        if not summary:   # no model: honest fallback, no invented synthesis
            examples = "; ".join(strip_code(s["title"]) for s in items[:3])
            summary = f"Без модели саммари нет. Примеры: {examples}."
        top.sort(key=lambda x: -x[1])
        lines.append("Рынок: " + html.escape(summary))
        if top:
            label = "Устойчивые темы" if period else "Чаще всего"
            lines.append(f"{label}: " + ", ".join(f"{html.escape(t)} ({n})" for t, n in top[:themes]) + ".")
        if candidates:
            lines.append("Кандидаты в гипотезы: " + "; ".join(html.escape(c) for c in candidates) + ".")
    if legal:
        lines.append(_legal_note(legal))
    if news:
        lines.append(_news_note(news))
    return "\n".join(lines)


def build_messages(signals: list[dict], cfg: dict, llm=None, title: str | None = None,
                   period: str | None = None) -> dict:
    """chat_id → list of message chunks; plus 'unrouted' clusters with no chat."""
    clusters_cfg = cfg.get("clusters", {})
    themes = cfg.get("digest", {}).get("themes", 3)
    base_url = cfg["notion"].get("workspace_url", "") + cfg["notion"]["signals_db"]
    groups = by_cluster(signals)

    per_chat: dict = defaultdict(list)
    unrouted = []
    for cluster, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        chat = (clusters_cfg.get(cluster) or {}).get("chat_id")
        if not chat:
            unrouted.append(cluster)
            continue
        per_chat[chat].append(cluster_block(cluster, items, llm, themes, period,
                                            cfg.get("signal_defaults", {}).get("batch_legal", ""),
                                            cfg.get("signal_defaults", {}).get("batch_news", "")))

    quiet: dict = defaultdict(list)
    for cluster, c in clusters_cfg.items():
        if c.get("chat_id") and cluster not in groups:
            quiet[c["chat_id"]].append(cluster)

    if title is None:
        today = dt.date.today()
        title = f"Сигналы рынка за неделю, {today - dt.timedelta(days=7):%d.%m}–{today - dt.timedelta(days=1):%d.%m}"
    out = {}
    for chat in set(per_chat) | set(quiet):
        blocks = per_chat.get(chat, [])
        total = sum(len(groups[c]) for c in groups if (clusters_cfg.get(c) or {}).get("chat_id") == chat)
        parts = [f"<b>{html.escape(title)}</b>\n{'Новых' if period is None else 'Всего за период'}: {signals_word(total)}."]
        parts += blocks
        if quiet.get(chat):
            parts.append(("Без новых сигналов: " if period is None else "Без сигналов за период: ")
                         + ", ".join(quiet[chat]) + ".")
        parts.append(f'<a href="{base_url}">Все сигналы в базе «Сигналы рынка»</a>')
        out[chat] = _chunks(parts)
    return {"messages": out, "unrouted": unrouted}


def _image(cfg: dict):
    from pathlib import Path
    name = cfg.get("digest", {}).get("image")
    if not name:
        return None
    path = Path(__file__).resolve().parent.parent / name
    if not path.exists():
        log.warning("digest image %s not found, sending text only", path)
        return None
    return path


def _chunks(parts: list[str]) -> list[str]:
    chunks, cur = [], ""
    for p in parts:
        if cur and len(cur) + len(p) + 2 > TG_LIMIT:
            chunks.append(cur)
            cur = ""
        cur += p + "\n\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


def period_bounds(kind: str, today: dt.date) -> tuple[dt.date, dt.date, str, str]:
    """Previous full quarter or half-year: (start, end_exclusive, title, period words).
    kind="current": the current quarter from its first day up to today."""
    if kind == "current":
        start = dt.date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
        q = (start.month - 1) // 3 + 1
        return (start, today + dt.timedelta(days=1),
                f"Срез сигналов: {q} квартал {start.year}, на {today:%d.%m}", "текущий квартал")
    months = 3 if kind == "quarter" else 6
    first = today.replace(day=1)
    m0 = ((first.month - 1) // months) * months + 1          # start of the current quarter/half
    end = first.replace(month=m0)
    y, m = end.year, end.month - months
    if m < 1:
        y, m = y - 1, m + 12
    start = dt.date(y, m, 1)
    last = end - dt.timedelta(days=1)
    if kind == "quarter":
        q = (start.month - 1) // 3 + 1
        name, words = f"{q} квартал {start.year}", "квартал"
    else:
        h = 1 if start.month == 1 else 2
        name, words = f"{h} полугодие {start.year}", "полгода"
    return start, end, f"Срез сигналов: {name} ({start:%d.%m}–{last:%d.%m})", words


async def send(bot, cfg: dict, store, llm=None, dry_run: bool = False, kind: str = "week",
               days: int | None = None) -> list[str]:
    if days:            # manual slice: the last N days, e.g. a month
        today = dt.date.today()
        words = "месяц" if 28 <= days <= 31 else f"{days} дн."
        title = f"Сигналы рынка за {words}, {today - dt.timedelta(days=days):%d.%m}–{today:%d.%m}"
        signals = await asyncio.to_thread(store.since, days)
        built = await asyncio.to_thread(build_messages, signals, cfg, llm, title, words)
        kind = "week"
    elif kind == "week":
        signals = await asyncio.to_thread(store.since, 7)
        built = await asyncio.to_thread(build_messages, signals, cfg, llm)
    else:
        start, end, title, words = period_bounds(kind, dt.date.today())
        tz = dt.timezone.utc
        signals = await asyncio.to_thread(
            store.between, dt.datetime.combine(start, dt.time(), tz), dt.datetime.combine(end, dt.time(), tz))
        built = await asyncio.to_thread(build_messages, signals, cfg, llm, title, words)
    admin = cfg["telegram"].get("admin_chat_id")
    report = []
    for chat, chunks in built["messages"].items():
        if dry_run or bot is None:
            report.append(f"--- в чат {chat}:\n" + "".join(chunks))
            continue
        image = _image(cfg)
        if image:
            # the picture goes first; the text rides as its caption when short enough
            if len(chunks) == 1 and len(chunks[0]) <= CAPTION_LIMIT:
                await send_photo(bot, chat, image, chunks[0], parse_mode="HTML")
                chunks = []
            else:
                await send_photo(bot, chat, image)
            await asyncio.sleep(1)
        for ch in chunks:
            await tg_send(bot, chat, ch, parse_mode="HTML", disable_web_page_preview=True)
            await asyncio.sleep(1)
        report.append(f"Чат {chat}: отправлено ({sum(len(c) for c in chunks)} знаков).")
    for c in built["unrouted"]:
        report.append(f"Для кластера «{c}» не задан чат, дайджест не отправлен.")
    if not signals:
        report.append("За период новых сигналов нет.")
    if admin and bot and not dry_run:
        label = {"week": "Дайджест сигналов", "quarter": "Квартальный срез", "halfyear": "Полугодовой срез"}[kind]
        await tg_send(bot, admin, f"{label}:\n" + "\n".join(report)[:TG_LIMIT])
    return report
