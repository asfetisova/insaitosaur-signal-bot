"""Weekly digest of signals from work chats: preview to the admin, then the channel.

An issue takes the signals saved from cards and the cards nobody has decided on yet (marked as
unchecked, without a link to the base). «Не сигнал» cards never go in. Each signal comes out once.
Nothing is published without a preview sent at least `min_notice` minutes earlier.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import NetworkError
from telegram.ext import CallbackQueryHandler

from .chat_watch import CARDS, DECIDED
from .digest import _chunks
from .notion import page_title, plain
from .privacy import clean
from .schedule import WEEKDAYS, _t
from .signals import strip_code
from .tg import send as tg_send

log = logging.getLogger(__name__)
ISSUE, DONE = "chat_digest", "chat_digest_done"        # keys in state.json
HOURS = (9, 20)            # a late issue is published only in these hours
FOOTER = "Слышали что-то похожее от клиентов? Напишите мне в личку, хватит одной фразы. Ррр!"


def issue_day(now: dt.datetime, weekday: str, moved: dict | None = None) -> dt.date:
    """The latest digest day, today included. moved: usual day → the day it was moved to."""
    moved = {str(k): dt.date.fromisoformat(str(v)) for k, v in (moved or {}).items()}
    last = now.date() - dt.timedelta(days=(now.weekday() - WEEKDAYS[weekday]) % 7)
    usual = [last + dt.timedelta(days=7 * w) for w in (1, 0, -1)]
    return max(d for d in (moved.get(u.isoformat(), u) for u in usual) if d <= now.date())


def render(items: list[dict], day: dt.date) -> list[str]:
    parts = [f"<b>Инсайтозавр: сигналы из рабочих чатов, {day:%d.%m}</b>"]
    for n, it in enumerate(items, 1):
        e = {k: html.escape(str(v or "")) for k, v in it.items()}
        m = re.match(r"Рабочий чат (.+), (\d\d\.\d\d)\.\d{4}$", it["source"])
        chat, when = (html.escape(m.group(1)), m.group(2)) if m else (e["source"], "сообщение")
        source = f'{chat}, <a href="{e["evidence"]}">{when}</a>' if it["evidence"].startswith("http") else e["source"]
        parts.append(f"<b>{n}. {e['title']}</b>" + (f" ({e['cluster']})" if it["cluster"] else "")
                     + f"\n<b>Что увидели:</b> {e['seen']}"
                     + (f"\n<b>Почему это важно:</b> {e['why']}" if it["why"] else "")
                     + f"\n<b>Источник:</b> {source}"
                     + (f'\n<a href="{e["url"]}">Сигнал в базе</a>' if it["url"] else "\n<i>Ещё не проверен человеком</i>"))
    return _chunks([*parts, FOOTER])


class ChatDigest:
    def __init__(self, cfg: dict, store, state, llm):
        self.cfg, self.store, self.state, self.llm = cfg, store, state, llm
        self.conf = cfg.get("chat_digest") or {}
        self.admin = cfg["telegram"].get("admin_chat_id")

    def register(self, app) -> None:
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^cd:"))

    # --- what goes into the issue --------------------------------------------
    def fresh(self) -> list[dict]:
        """Signals that were in no issue yet: saved ones first, then undecided cards. The link to
        the chat message identifies a signal both in the base and on a card."""
        f = self.store.f
        used = {*map(str, self.conf.get("already_published") or []), *self.state.get(DONE, [])}
        batch = self.cfg["signal_defaults"].get("batch_chats", "Рабочие чаты")
        pages = self.store.n.query(self.store.db, filter={"property": f["batch"], "rich_text": {"equals": batch}})
        out = []
        for p in sorted(pages, key=lambda p: p["created_time"]):
            evidence = plain(p, f["evidence"])
            if evidence in used:
                continue
            used.add(evidence)
            if plain(p, f["status"]).lower() != "rejected":
                out.append({"url": p.get("url", ""), "title": strip_code(page_title(p)),
                            "seen": plain(p, f["observation"]), "why": plain(p, f["why"]),
                            "evidence": evidence, "source": plain(p, f["source"]),
                            "cluster": plain(p, f["cluster"])})
        for card in self.state.get(CARDS, {}).values():
            g = card["signal"]
            if g["evidence"] not in used:
                used.add(g["evidence"])
                out.append({"url": "", "title": g["title"], "seen": g["observation"], "why": g["why"],
                            "evidence": g["evidence"], "source": g["source"], "cluster": g["cluster"]})
        return out

    def build(self) -> tuple[list[dict], int]:
        """→ (items with texts for the channel, how many did not fit). A model failure is raised
        and retried by the scheduler."""
        found, limit = self.fresh(), self.conf.get("max_signals", 15)
        items = found[:limit]
        if not items:
            return [], 0
        if not self.llm:
            raise RuntimeError("дайджест из чатов не собран: нет ANTHROPIC_API_KEY")
        texts = self.llm.digest_chat(items)
        for n, it in enumerate(items):
            t = texts.get(n) or {}
            it.update({k: clean(t.get(k) or it[k]) for k in ("title", "seen", "why")})
            it["on"] = True
        return items, len(found) - len(items)

    def _refresh(self, items: list[dict]) -> list[dict]:
        """Decisions made on the cards after the preview: drop «Не сигнал», link the saved ones."""
        decided = self.state.get(DECIDED, {})
        return [{**i, "url": i["url"] or decided.get(i["evidence"], "")} for i in items
                if i["url"] or decided.get(i["evidence"]) != ""]

    # --- every 15 minutes ------------------------------------------------------
    async def tick(self, bot, now: dt.datetime) -> None:
        """now is local time without a zone."""
        c = self.conf
        if not c.get("enabled") or not self.admin:
            return
        day = issue_day(now, c["weekday"], c.get("moved"))
        if day < dt.date.fromisoformat(str(c["first_issue"])) or now < dt.datetime.combine(day, _t(c["preview"])):
            return
        issue = self.state.get(ISSUE) or {}
        if issue.get("day") != day.isoformat():
            return await self._preview(bot, now, day)
        if issue["status"] != "preview" or not HOURS[0] <= now.hour < HOURS[1]:
            return
        if now >= dt.datetime.fromisoformat(issue["publish_at"]):
            await self._publish(bot, issue)

    async def _preview(self, bot, now: dt.datetime, day: dt.date) -> None:
        items, left = await asyncio.to_thread(self.build)
        issue = {"day": day.isoformat(), "status": "preview" if items else "empty", "items": items, "left": left}
        if not items:
            self.state.set(ISSUE, issue)
            await tg_send(bot, self.admin, "Дайджеста из чатов на этой неделе не будет: новых сигналов нет.")
            return
        at = max(dt.datetime.combine(day, _t(self.conf["publish"])),
                 now + dt.timedelta(minutes=self.conf.get("min_notice", 60)))
        issue["publish_at"] = at.isoformat()
        for chunk in render(items, day):
            await tg_send(bot, self.admin, chunk, parse_mode="HTML", disable_web_page_preview=True)
        text, kb = self._control(issue)
        await tg_send(bot, self.admin, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        self.state.set(ISSUE, issue)

    def _control(self, issue: dict):
        at = dt.datetime.fromisoformat(issue["publish_at"])
        day = issue["day"]
        lines, rows = [], []
        for n, it in enumerate(issue["items"]):
            name = html.escape(it["title"])
            name = f'<a href="{html.escape(it["url"])}">{name}</a>' if it["url"] else f"{name} (не проверен)"
            lines.append(f"{'✅' if it['on'] else '➖'} {name}")
            rows.append([InlineKeyboardButton(("Убрать: " if it["on"] else "Добавить: ") + it["title"][:40],
                                              callback_data=f"cd:{day}:{n}")])
        if issue["status"] == "cancelled":
            rows = [[InlineKeyboardButton("Вернуть выпуск", callback_data=f"cd:{day}:back")]]
            head = "Выпуск отменён. Сигналы перейдут в следующий."
        elif any(i["on"] for i in issue["items"]):
            rows.append([InlineKeyboardButton("✖️ Отменить выпуск", callback_data=f"cd:{day}:cancel")])
            head = f"Дайджест из чатов выйдет в канале {at:%d.%m} после {at:%H:%M}. Если всё хорошо, ничего не нажимайте."
        else:
            head = "Вы убрали все сигналы. Если ничего не добавить, дайджест не выйдет."
        if issue.get("left"):
            lines.append(f"\nНе поместилось: {issue['left']}. Перейдут в следующий выпуск.")
        return head + "\n\n" + "\n".join(lines), InlineKeyboardMarkup(rows)

    async def on_button(self, update, ctx):
        q = update.callback_query
        await q.answer()
        issue = self.state.get(ISSUE) or {}
        _, day, what = q.data.split(":")
        if q.message.chat.id != self.admin:
            return
        if issue.get("day") != day or issue.get("status") not in ("preview", "cancelled"):
            return await q.edit_message_reply_markup(None)       # already published or an old issue
        if what in ("cancel", "back"):
            issue = {**issue, "status": "cancelled" if what == "cancel" else "preview"}
        else:
            issue = {**issue, "items": [{**it, "on": not it["on"]} if n == int(what) else it
                                        for n, it in enumerate(issue["items"])]}
        self.state.set(ISSUE, issue)
        text, kb = self._control(issue)
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)

    async def _publish(self, bot, issue: dict) -> None:
        items = self._refresh([i for i in issue["items"] if i["on"]])
        # marked before sending: a lost answer from Telegram must not lead to a second post
        self.state.set(ISSUE, {**issue, "status": "sent" if items else "empty"})
        old_done = self.state.get(DONE, [])
        self.state.set(DONE, [*old_done, *(i["evidence"] for i in issue["items"])][-3000:])
        links = []
        for n, chunk in enumerate(render(items, dt.date.fromisoformat(issue["day"])) if items else []):
            try:
                m = await bot.send_message(self.conf["chat_id"], chunk, parse_mode="HTML", disable_web_page_preview=True)
                links.append(getattr(m, "link", "") or "")
            except Exception as e:
                log.exception("chat digest not published")
                if n == 0 and (not isinstance(e, NetworkError) or "ConnectError" in str(e)):
                    self.state.set(ISSUE, issue)             # surely not delivered: try again
                    self.state.set(DONE, old_done)
                    raise
                await tg_send(bot, self.admin, "⚠️ Telegram не подтвердил публикацию дайджеста из чатов. "
                                               "Проверьте канал: сам я повторять не буду, чтобы пост не вышел дважды.")
                return
        if items:
            log.info("дайджест из чатов опубликован, сигналов %d", len(items))
            await tg_send(bot, self.admin, f"Дайджест из чатов опубликован: {links[0]}")
