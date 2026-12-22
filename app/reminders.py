"""Reminders from the regulation:
- the graveyard: when a «когда вернуться» date arrives, and a full review every six months;
- quarterly review of launches made against (or without) a demand test.
"""
from __future__ import annotations

import datetime as dt
import html
import re

from .notion import Notion, page_title, plain

DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")


def _graveyard(n: Notion, cfg: dict) -> list[dict]:
    db = cfg["notion"]["hypotheses_db"]
    f = cfg["hypothesis_fields"]
    schema = n.schema(db)
    sp = schema.get(f["status"])
    if not sp:
        raise RuntimeError(f"В базе гипотез нет поля «{f['status']}»")
    t = sp["type"]
    existing = n.options(db, f["status"])
    wanted = [s for s in existing if s.lower() in {g.lower() for g in cfg["graveyard_statuses"]}]
    if not wanted:
        raise RuntimeError(f"Ни одно значение из graveyard_statuses не найдено в поле «{f['status']}». "
                           f"Есть: {', '.join(existing)}")
    flt = {"or": [{"property": f["status"], t: {"equals": w}} for w in wanted]}
    return n.query(db, filter=flt)


def revisit_due(n: Notion, cfg: dict, state, today: dt.date | None = None) -> str | None:
    """Daily: hypotheses in the graveyard whose revisit date has come (once per card+date)."""
    today = today or dt.date.today()
    f = cfg["hypothesis_fields"]
    done = set(state.get("revisit_sent", []))
    due = []
    for p in _graveyard(n, cfg):
        text = plain(p, f["revisit"])
        for d, m, y in DATE_RE.findall(text):
            try:
                when = dt.date(int(y), int(m), int(d))
            except ValueError:
                continue
            key = f"{p['id']}:{when}"
            if when <= today and key not in done:
                due.append((p, when, text))
                done.add(key)
    if not due:
        return None
    state.set("revisit_sent", sorted(done))
    lines = ["<b>Пора вернуться к гипотезам с кладбища</b>"]
    for p, when, text in due:
        lines.append(f'• <a href="{p["url"]}">{html.escape(page_title(p)[:100])}</a> — дата {when:%d.%m.%Y}. '
                     f"Условие: {html.escape(text[:200])}")
    lines.append("\nПо регламенту следит исследователь кластера: посмотреть, пришли ли новые сигналы, и решить, "
                 "возвращаем ли гипотезу в работу.")
    return "\n".join(lines)


def full_review(n: Notion, cfg: dict) -> str:
    f = cfg["hypothesis_fields"]
    pages = _graveyard(n, cfg)
    lines = [f"<b>Полугодовой пересмотр кладбища гипотез</b>\nНа кладбище {len(pages)} гипотез."]
    for p in pages[:40]:
        reason = plain(p, f["rejection"])
        lines.append(f'• <a href="{p["url"]}">{html.escape(page_title(p)[:90])}</a>'
                     + (f" — {html.escape(reason[:120])}" if reason else ""))
    if len(pages) > 40:
        lines.append(f"…и ещё {len(pages) - 40}.")
    lines.append("\nЗадача исследователей кластеров: проверить, не пришли ли по этим нишам сильные сигналы.")
    return "\n".join(lines)


def launches_review(n: Notion, cfg: dict) -> str:
    field = cfg["hypothesis_fields"].get("against_test")
    head = ("<b>Квартальный разбор запусков вопреки тесту спроса</b>\n"
            "По регламенту раз в квартал разбираем результаты запусков, сделанных вопреки тесту или без него, "
            "и записываем лернинги.")
    if not field:
        return head + ("\n\nВ базе гипотез пока нет поля-отметки таких запусков, поэтому списка нет. "
                       "Когда поле появится, впишите его в config.yaml (hypothesis_fields.against_test).")
    db = cfg["notion"]["hypotheses_db"]
    prop = n.schema(db).get(field)
    if not prop:
        return head + f"\n\nПоле «{field}» не найдено в базе гипотез."
    if prop["type"] == "checkbox":
        flt = {"property": field, "checkbox": {"equals": True}}
    else:
        flt = {"property": field, prop["type"]: {"is_not_empty": True}}
    pages = n.query(db, filter=flt)
    lines = [head, f"\nТаких запусков: {len(pages)}."]
    for p in pages[:40]:
        lines.append(f'• <a href="{p["url"]}">{html.escape(page_title(p)[:100])}</a>')
    return "\n".join(lines)
