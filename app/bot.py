"""Telegram bot: anyone writes a signal in their own words → card → «Сигналы рынка»."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .signals import Signal, SignalStore, _esc, first_url, short

log = logging.getLogger(__name__)

HELP = (
    "Я записываю сигналы рынка в базу «Сигналы рынка».\n\n"
    "Сигнал — это наблюдение, которое показывает, что людям нужно обучение: "
    "<b>что увидели → где (ссылка) → когда → почему это спрос</b>.\n\n"
    "Просто напишите своими словами или перешлите пост и добавьте пару слов, почему он важен. "
    "Я соберу карточку, покажу её и сохраню после вашего «Сохранить».\n\n"
    "/new — внести сигнал пошагово\n/cancel — отменить черновик\n/id — показать id этого чата"
)

STEPS = [
    ("observation", "Что увидели? Одним-двумя предложениями."),
    ("evidence", "Где это видно? Пришлите ссылку. Если ссылки нет, напишите, где найти (чат, дата, автор)."),
    ("why", "Почему это говорит о спросе на обучение?"),
]


def _kb(*rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in r] for r in rows])


class SignalBot:
    def __init__(self, cfg: dict, store: SignalStore, llm=None):
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.allowed = set(cfg["telegram"].get("allowed_users") or [])

    # --- wiring ----------------------------------------------------------
    def register(self, app: Application) -> None:
        app.add_handler(CommandHandler(["start", "help"], self.start))
        app.add_handler(CommandHandler("id", self.chat_id))
        app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.Regex(r"^/id\b"), self.chat_id))
        app.add_handler(CommandHandler("new", self.new_steps, filters.ChatType.PRIVATE))
        app.add_handler(CommandHandler("cancel", self.cancel, filters.ChatType.PRIVATE))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_handler(MessageHandler(
            filters.ChatType.PRIVATE & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, self.on_text))

    def _ok(self, update: Update) -> bool:
        return not self.allowed or update.effective_user.id in self.allowed

    # --- commands --------------------------------------------------------
    async def start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)

    async def chat_id(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        text = f"chat_id этого чата: <code>{update.effective_chat.id}</code>"
        if update.effective_user:
            text += f"\nВаш user id: <code>{update.effective_user.id}</code>"
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)

    async def cancel(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        ctx.user_data.clear()
        await update.effective_message.reply_text("Черновик удалён.")

    async def new_steps(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self._ok(update):
            return await update.effective_message.reply_text("Нет доступа. Попросите исследователей добавить ваш id (/id).")
        ctx.user_data.clear()
        ctx.user_data["draft"] = self._new_draft(update)
        ctx.user_data["step"] = 0
        await self._ask_next_step(update, ctx)

    # --- messages --------------------------------------------------------
    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not self._ok(update):
            return await update.effective_message.reply_text("Нет доступа. Попросите исследователей добавить ваш id (/id).")
        msg = update.effective_message
        text = msg.text or msg.caption or ""
        fwd = msg.forward_origin
        if fwd is not None:
            text = self._forward_note(msg) + "\n" + text

        # step-by-step mode
        if "step" in ctx.user_data:
            draft: Signal = ctx.user_data["draft"]
            field, _ = STEPS[ctx.user_data["step"]]
            setattr(draft, field, text.strip())
            if field == "observation" and not draft.evidence:
                draft.evidence = first_url(text)
            return await self._ask_next_step(update, ctx)

        if not self.llm:
            draft = self._new_draft(update)
            draft.observation = text.strip()
            draft.evidence = first_url(text)
            ctx.user_data["draft"] = draft
            ctx.user_data["step"] = 0
            note = "Записано в «Что увидели»" + (", ссылка найдена" if draft.evidence else "") + ". "
            return await self._ask_next_step(update, ctx, note)

        draft = ctx.user_data.get("draft")
        await msg.chat.send_action("typing")
        try:
            new = await asyncio.to_thread(
                self.llm.parse_signal, text, draft, self.store.clusters(),
                self.store.source_types(), self.store.strengths(), list(self.store.niches()))
        except Exception as e:  # LLM down → step mode instead of losing the message
            log.exception("parse failed")
            draft = self._new_draft(update)
            draft.observation = text.strip()
            draft.evidence = first_url(text)
            ctx.user_data["draft"] = draft
            ctx.user_data["step"] = 0
            return await self._ask_next_step(
                update, ctx, f"Не получилось разобрать автоматически ({e.__class__.__name__}), давайте пошагово. ")
        if draft is None:
            first = self._new_draft(update)
            new.author, new.author_handle, new.batch = first.author, first.author_handle, first.batch
        ctx.user_data["draft"] = new
        await self._next(update, ctx)

    async def _ask_next_step(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, note: str = ""):
        """Ask for the first still-empty field; when all are filled, go to cluster/card."""
        draft: Signal = ctx.user_data["draft"]
        for i, (field, question) in enumerate(STEPS):
            if not getattr(draft, field):
                ctx.user_data["step"] = i
                return await update.effective_message.reply_text(note + question)
        ctx.user_data.pop("step", None)
        draft.title = draft.title or short(draft.observation)
        if note:
            await update.effective_message.reply_text(note.strip())
        return await self._next(update, ctx)

    async def _next(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        draft: Signal = ctx.user_data["draft"]
        clusters = self.store.clusters()
        if not draft.cluster and len(clusters) == 1:
            draft.cluster = clusters[0]
        if not draft.cluster:
            rows = [[(c, f"cl:{c}")] for c in clusters[:20]]
            return await update.effective_message.reply_text(
                draft.card() + "\n\nК какому кластеру относится?", parse_mode=ParseMode.HTML,
                reply_markup=_kb(*rows))
        await self._show(update.effective_message, draft)

    async def _show(self, msg, draft: Signal):
        missing = [m for m in draft.missing() if m != "кластер"]
        text = draft.card()
        rows = [[("✅ Сохранить", "save"), ("✖️ Отмена", "drop")]]
        if missing:
            text += f"\n\n⚠️ Не хватает: {', '.join(missing)}. Допишите одним сообщением"
            if missing == ["ссылка или где найти"]:
                text += " или сохраните без ссылки — я отмечу это в «Ограничениях»"
                rows = [[("Сохранить без ссылки", "save_nolink"), ("✖️ Отмена", "drop")]]
            else:
                rows = [[("✖️ Отмена", "drop")]]
            text += "."
        elif self.llm:
            text += "\n\nЧтобы поправить, просто напишите, что изменить."
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=_kb(*rows),
                             disable_web_page_preview=True)

    # --- buttons ---------------------------------------------------------
    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        q = update.callback_query
        await q.answer()
        draft: Signal | None = ctx.user_data.get("draft")
        if draft is None:
            return await q.edit_message_reply_markup(None)
        if q.data.startswith("cl:"):
            draft.cluster = q.data[3:]
            await q.edit_message_reply_markup(None)
            return await self._show(q.message, draft)
        if q.data == "drop":
            ctx.user_data.clear()
            return await q.edit_message_text("Черновик удалён.")
        if q.data in ("save", "save_nolink"):
            if q.data == "save_nolink":
                draft.evidence = draft.evidence or "Ссылки нет"
                draft.extra_notes.append("[Без ссылки] Внесено со слов сотрудника, источник перепроверить")
            await q.edit_message_reply_markup(None)
            try:
                page = await asyncio.to_thread(self.store.save, draft)
            except Exception as e:
                log.exception("save failed")
                return await q.message.reply_text(f"Не сохранилось: {e}. Черновик на месте, нажмите «Сохранить» ещё раз позже.",
                                                  reply_markup=_kb([("✅ Сохранить", "save")]))
            ctx.user_data.clear()
            note = ""
            if page.get("_skipped"):
                note = f"\n(Поля не найдены в базе: {', '.join(page['_skipped'])})"
            if page.get("_author_missing"):
                note += (f"\n(Поле «{self.cfg['signal_fields']['author']}» не заполнилось: не нашла "
                         f"«{_esc(draft.author)}» среди пользователей Notion. Имя записала в «Ограничения».)")
            await q.message.reply_text(
                f"Сохранено: <a href=\"{page.get('url', '')}\">{_esc(page.get('_title') or page['_sid'])}</a> "
                f"(индекс {page['_sid']}). Спасибо!{note}",
                parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    # --- helpers ---------------------------------------------------------
    def _new_draft(self, update: Update) -> Signal:
        u = update.effective_user
        who = " ".join(x for x in [u.first_name, u.last_name] if x) or str(u.id)
        handle = f"@{u.username}" if u.username else ""
        # telegram.authors: Telegram id or @nick → name (or e-mail) as it is in Notion
        known = {str(k).lower(): v for k, v in (self.cfg["telegram"].get("authors") or {}).items()}
        who = known.get(str(u.id)) or known.get(handle.lower() or "-") or who
        # the store puts the author into «Кто внёс», or into «Ограничения» if there is no such field
        return Signal(batch=self.cfg["signal_defaults"]["batch_bot"], author=str(who), author_handle=handle)

    @staticmethod
    def _forward_note(msg) -> str:
        o = msg.forward_origin
        name = getattr(getattr(o, "chat", None), "title", None) or getattr(getattr(o, "sender_user", None), "full_name", None) \
            or getattr(o, "sender_user_name", None) or "неизвестный источник"
        link = ""
        chat = getattr(o, "chat", None)
        if chat is not None and getattr(chat, "username", None) and getattr(o, "message_id", None):
            link = f" https://t.me/{chat.username}/{o.message_id}"
        return f"[Пересланное сообщение: {name}, {o.date:%d.%m.%Y}{link}]"
