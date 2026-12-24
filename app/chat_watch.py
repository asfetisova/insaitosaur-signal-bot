"""Signals from daily exports of work chats (telegram_YYYY-MM-DD.json, one file a day).

Only the chats listed in config.yaml are read. The model looks for signs of demand, every
candidate goes to the admin chat as a card, and only what was saved by a person is written
to «Сигналы рынка». Names, phones, e-mails and links are removed (app/privacy.py) before the text goes to the model.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler

from .llm import BadAnswer
from .privacy import author_words, clean
from .signals import Signal, _esc, short
from .tg import send as tg_send

log = logging.getLogger(__name__)
FILE_RE = re.compile(r"telegram_(\d{4}-\d{2}-\d{2})\.json$")
CHUNK_CHARS = 12000         # one request to the model
LAST, SHOWN, CARDS = "chat_last_file", "chat_shown", "chat_cards"      # keys in state.json
QUEUE, DROPPED = "chat_queue", "chat_dropped"
DECIDED = "chat_decided"      # message link → page in the base, "" for «Не сигнал»; read by the weekly digest
STALE_DAYS = 3


def new_files(folder: Path, last: str | None, today: dt.date, lookback: int) -> list[tuple[str, Path]]:
    """Exports not read yet, oldest first."""
    since = last or (today - dt.timedelta(days=lookback + 1)).isoformat()
    found = [(m.group(1), p) for p in folder.iterdir() if (m := FILE_RE.match(p.name))]
    return sorted(x for x in found if x[0] > since)


def _chunks(msgs: list[dict]) -> list[list[dict]]:
    out, size = [[]], 0
    for m in msgs:
        if out[-1] and size + len(m["text"]) > CHUNK_CHARS:
            out.append([])
            size = 0
        out[-1].append(m)
        size += len(m["text"])
    return [c for c in out if c]


def scan(cfg: dict, state, llm, clusters: list[str], days: int | None = None,
         today: dt.date | None = None) -> dict:
    """→ {cards: [{key, signal}], notes: [...], last: date of the newest file read}.
    A model failure is raised: nothing is marked as read, the scheduler tries again."""
    cw = cfg.get("chat_watch") or {}
    chats = {int(k): v for k, v in (cw.get("chats") or {}).items()}
    if not chats:
        return {"cards": [], "notes": ["В config.yaml не выбраны чаты (chat_watch → chats)."], "last": None}
    if not llm:
        return {"cards": [], "notes": ["Чаты не разобраны: нет ANTHROPIC_API_KEY."], "last": None}
    today = today or dt.date.today()
    folder = Path(cw["folder"]).expanduser()
    last = None if days else state.get(LAST)
    files = new_files(folder, last, today, days or cw.get("lookback_days", 3))
    notes = []
    newest = files[-1][0] if files else last
    if not files and newest and (today - dt.date.fromisoformat(newest)).days == STALE_DAYS:
        notes.append(f"⚠️ Нет новых выгрузок чатов, последняя за {dt.date.fromisoformat(newest):%d.%m.%Y}.")

    by_chat: dict[int, list[dict]] = defaultdict(list)
    ids = set()
    exports = [m for _, path in files for m in json.loads(path.read_text(encoding="utf-8")) if m["chat_id"] in chats]
    names = author_words({m.get("author") for m in exports})
    for m in exports:
        key = (m["chat_id"], m["message_id"])
        text = clean(m.get("text"), names)
        if text and key not in ids:
            ids.add(key)
            by_chat[m["chat_id"]].append({**m, "text": text})

    shown = {} if days else dict(state.get(SHOWN, {}))        # message key → title
    titles = list(shown.values())[-40:]
    dropped = list(state.get(DROPPED, []))[-30:]        # what a person rejected: the model learns from it
    cards, unread = [], 0
    for chat_id, msgs in by_chat.items():
        name = msgs[0]["chat"]
        for chunk in _chunks(msgs):
            try:
                found = llm.pick_chat(name, [m["text"] for m in chunk], clusters, titles, dropped)
            except BadAnswer:
                log.warning("не разобрала ответ модели по чату «%s»", name)
                unread += 1
                continue
            for f in found:
                nums = [i for i in f.get("ids") or [] if isinstance(i, int) and 0 <= i < len(chunk)]
                if not nums or not f.get("observation"):
                    continue
                src = chunk[nums[0]]
                key = f"{chat_id}:{src['message_id']}"
                if key in shown:
                    continue
                try:
                    if not llm.check_chat(f, [chunk[i]["text"] for i in nums], dropped):
                        log.info("чат, отклонено второй проверкой: %s", key)
                        continue
                except BadAnswer:
                    pass                      # not judged: let the person decide
                when = dt.datetime.fromisoformat(src["date"])
                cluster = next((c for c in clusters if c.lower() == str(f.get("cluster", "")).strip().lower()), "")
                sig = Signal(title=short(clean(f.get("title") or f["observation"], names)),
                             observation=clean(f["observation"], names),
                             why=clean(f.get("why", ""), names), cluster=cluster,
                             evidence=src.get("link") or f"Чат «{name}», {when:%d.%m.%Y %H:%M}",
                             source=f"Рабочий чат «{name}», {when:%d.%m.%Y}",
                             batch=cfg["signal_defaults"].get("batch_chats", "Рабочие чаты"),
                             limitations="Из рабочего чата: отобрано моделью, подтверждено человеком в Telegram.")
                shown[key] = sig.title
                titles.append(sig.title)
                cards.append({"key": key, "signal": asdict(sig)})
    if unread:
        notes.append(f"Не разобрала ответ модели по {unread} фрагментам переписки, они пропущены.")
    log.info("Чаты: файлов %d, сообщений %d, кандидатов %d", len(files), len(ids), len(cards))
    return {"cards": cards, "notes": notes, "last": newest}


class ChatCards:
    """Cards with buttons in the admin chat. They live in state.json, so a restart keeps them."""

    def __init__(self, cfg: dict, store, state):
        self.cfg, self.store, self.state = cfg, store, state
        self.admin = cfg["telegram"].get("admin_chat_id")

    def register(self, app) -> None:
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^cw:"))

    async def run(self, bot, llm) -> list[str]:
        """Daily job: read new exports, send cards, then mark the files as read."""
        if not (self.cfg.get("chat_watch") or {}).get("enabled") or not self.admin:
            return []
        res = await asyncio.to_thread(lambda: scan(self.cfg, self.state, llm, self.store.clusters()))
        # candidates over the daily limit wait in the queue and go first the next day
        queue = [*self.state.get(QUEUE, []), *res["cards"]]
        self.state.set(QUEUE, queue)
        self.state.set(SHOWN, dict([*self.state.get(SHOWN, {}).items(),
                                    *((c["key"], c["signal"]["title"]) for c in res["cards"])][-3000:]))
        if res["last"]:
            self.state.set(LAST, res["last"])
        for _ in range(min(len(queue), self.cfg["chat_watch"].get("max_cards_per_run", 10))):
            await self._send(bot, queue[0])
            queue = queue[1:]
            self.state.set(QUEUE, queue)
        if queue:
            res["notes"].append(f"Ещё карточек из чатов: {len(queue)}. Пришлю их завтра.")
        return res["notes"]

    def _view(self, card: dict, choose: bool = False):
        s = Signal(**card["signal"])
        text = "💬 <b>Возможный сигнал из чата</b>\n\n" + s.card()
        if choose or not s.cluster:
            rows = [[InlineKeyboardButton(c, callback_data=f"cw:cl:{c}")] for c in self.store.clusters()[:20]]
            return text + "\n\nК какому кластеру относится?", InlineKeyboardMarkup(
                rows + [[InlineKeyboardButton("✖️ Не сигнал", callback_data="cw:drop")]])
        return text, InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Сохранить", callback_data="cw:save"),
             InlineKeyboardButton("✖️ Не сигнал", callback_data="cw:drop")],
            [InlineKeyboardButton("Другой кластер", callback_data="cw:other")]])

    async def _send(self, bot, card: dict) -> None:
        text, kb = self._view(card)
        m = await tg_send(bot, self.admin, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        self._put(m.message_id, card)

    def _put(self, message_id: int, card: dict | None) -> None:
        cards = dict(self.state.get(CARDS, {}))
        cards.pop(str(message_id), None)
        if card:
            cards[str(message_id)] = card
        self.state.set(CARDS, dict(list(cards.items())[-500:]))

    def _decide(self, s: Signal, url: str) -> None:
        self.state.set(DECIDED, dict([*self.state.get(DECIDED, {}).items(), (s.evidence, url)][-1000:]))

    async def on_button(self, update, ctx):
        q = update.callback_query
        await q.answer()
        mid = q.message.message_id
        card = self.state.get(CARDS, {}).get(str(mid))
        if card is None or q.message.chat.id != self.admin:
            return
        if q.data == "cw:other" or q.data.startswith("cw:cl:"):
            if q.data != "cw:other":
                card = {**card, "signal": {**card["signal"], "cluster": q.data[6:]}}
                self._put(mid, card)
            text, kb = self._view(card, choose=q.data == "cw:other")
            return await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        self._put(mid, None)                       # removed first: a double tap saves once
        s = Signal(**card["signal"])
        if q.data == "cw:drop":
            log.info("чат, не сигнал: %s", card["key"])
            self._decide(s, "")
            self.state.set(DROPPED, [*self.state.get(DROPPED, []), s.title][-200:])
            return await q.edit_message_text(f"✖️ Не сигнал: {s.title}")
        try:
            page = await asyncio.to_thread(self.store.save, s)
        except Exception as e:
            log.exception("chat signal save failed")
            self._put(mid, card)
            return await q.message.reply_text(f"Не сохранилось: {e}. Карточка на месте, попробуйте позже.")
        self._decide(s, page.get("url", ""))
        await q.edit_message_text(
            f"✅ Сохранено: <a href=\"{page.get('url', '')}\">{_esc(page.get('_title') or s.title)}</a> "
            f"({_esc(s.cluster)}, индекс {page['_sid']})", parse_mode="HTML", disable_web_page_preview=True)
