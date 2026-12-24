#!/usr/bin/env python3
"""Signal → roadmap automations.

    python run.py                 bot + all scheduled jobs (keep running)
    python run.py check           check tokens, Notion bases, fields and options
    python run.py legal [--dry-run] [--days=14]   pull new acts now (dry run lists rejected ones too)
    python run.py digest [--dry-run] [--period=quarter|halfyear|current] [--days=30]   weekly digest or a slice now
    python run.py graveyard [--dry-run]   graveyard reminders now (revisit dates + full list)
    python run.py launches [--dry-run]    quarterly launches review now
    python run.py news [--dry-run]        scan news feeds now (dry run shows feeds, picks and rejected ones)
    python run.py chats --dry-run [--days=7]   candidates from work chat exports, nothing is sent or saved
    python run.py chat-digest --dry-run       next Thursday digest of chat signals, nothing is sent
    python run.py undo-legal 2026-11-19   move that day's auto-pulled signals to Notion trash (asks first)
    python run.py undo-news 2026-12-14    the same for that day's signals pulled from news
    python run.py move-ids [--dry-run]    old records: BOT-0001 from the title → index column, fill «Кто внёс» (asks first)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sys
from zoneinfo import ZoneInfo

from app import chat_digest, chat_watch, digest, legal_watch, news_watch, reminders
from app.config import DATA, State, load_config
from app.notion import Notion
from app.signals import SignalStore

DATA.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler(DATA / "bot.log", encoding="utf-8")])
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("run")
WEEKDAYS = {"sunday": 0, "monday": 1, "tuesday": 2, "wednesday": 3, "thursday": 4, "friday": 5, "saturday": 6}


def make_llm(cfg):
    key = cfg["secrets"]["anthropic"]
    if not key:
        log.info("ANTHROPIC_API_KEY не задан — работаю без модели")
        return None
    from app.llm import LLM
    llm = LLM(key, cfg["llm"]["model"])
    llm.profiles = cfg.get("profiles", {})
    return llm


def check(cfg) -> int:
    ok = True
    def say(good, text):
        nonlocal ok
        ok &= good
        print(("✅ " if good else "❌ ") + text)

    s = cfg["secrets"]
    say(bool(s["telegram"]), "TELEGRAM_BOT_TOKEN задан")
    say(bool(s["notion"]), "NOTION_TOKEN задан")
    print(("✅ " if s["anthropic"] else "➖ ") + "ANTHROPIC_API_KEY " +
          ("задан" if s["anthropic"] else "не задан: бот будет спрашивать пошагово, автоподтяжка — по словам"))
    if not s["notion"]:
        return 1
    n = Notion(s["notion"])
    for key, label in [("signals_db", "Сигналы рынка"), ("niches_db", "Ниши"), ("hypotheses_db", "Продуктовые гипотезы")]:
        try:
            schema = n.schema(cfg["notion"][key])
            say(True, f"База «{label}» доступна ({len(schema)} полей)")
        except Exception as e:
            say(False, f"База «{label}»: {e}. Добавьте интеграцию в базу: ••• → Connections.")
            continue
        if key == "signals_db":
            for k, name in cfg["signal_fields"].items():
                p = schema.get(name)
                if p is None and k in OPTIONAL_FIELDS:
                    print(f"   ➖ поля «{name}» в базе нет: {OPTIONAL_FIELDS[k]}")
                    continue
                say(p is not None, f"  поле «{name}»" + (f" ({p['type']})" if p else " не найдено"))
                if k == "tech_id" and p["type"] != "rich_text":
                    print("   ➖ это поле должно быть текстовым, иначе номер останется в названии сигнала")
                if k == "author" and p["type"] == "people":
                    try:
                        print(f"   пользователей Notion видно: {len(n.users())}")
                    except Exception as e:
                        say(False, f"  список пользователей Notion недоступен ({e}): включите интеграции "
                                   "«Read user information» в её настройках, иначе «Кто внёс» не заполнится")
            st = cfg["signal_fields"]["status"]
            opts = n.options(cfg["notion"]["signals_db"], st)
            say(cfg["signal_defaults"]["status"] in opts,
                f"  в «{st}» есть значение «{cfg['signal_defaults']['status']}» (есть: {', '.join(opts)})")
            cl = n.options(cfg["notion"]["signals_db"], cfg["signal_fields"]["cluster"])
            print(f"   кластеры в базе: {', '.join(cl)}")
            missing = [c for c in cl if c not in cfg.get("clusters", {})]
            if missing:
                print(f"   ➖ нет в config.yaml (дайджест не уйдёт): {', '.join(missing)}")
            print(f"   типы источников: {', '.join(n.options(cfg['notion']['signals_db'], cfg['signal_fields']['source_type']))}")
        if key == "hypotheses_db":
            f = cfg["hypothesis_fields"]
            for k in ("status", "revisit", "rejection"):
                say(f[k] in schema, f"  поле «{f[k]}»")
            if f["status"] in schema:
                opts = n.options(cfg["notion"]["hypotheses_db"], f["status"])
                hit = [o for o in opts if o.lower() in {g.lower() for g in cfg["graveyard_statuses"]}]
                say(bool(hit), f"  значение «кладбище» в «{f['status']}»: {hit or 'не найдено'} (есть: {', '.join(opts)})")
    for c, v in cfg.get("clusters", {}).items():
        print(("✅ " if v.get("chat_id") else "➖ ") + f"чат дайджеста для «{c}»: {v.get('chat_id') or 'не задан'}")
    print(("✅ " if cfg["telegram"].get("admin_chat_id") else "➖ ") +
          f"чат исследователей: {cfg['telegram'].get('admin_chat_id') or 'не задан'}")
    return 0 if ok else 1


OPTIONAL_FIELDS = {
    "tech_id": "номер BOT-… останется в начале названия сигнала. Чтобы вынести его, создайте текстовую колонку",
    "author": "имя сотрудника будет в «Ограничениях». Чтобы оно попадало в поле, создайте его или поправьте название в config.yaml",
}


def move_ids(cfg, dry: bool) -> int:
    """Old bot records: «BOT-0007 Название» → title «Название» + index column «BOT-0007»;
    empty «Кто внёс» is filled from the «[Кто внёс] …» line in «Ограничения»."""
    import re

    from app.notion import page_title, plain
    from app.signals import Signal
    n = Notion(cfg["secrets"]["notion"])
    store = SignalStore(n, cfg)
    db, f = cfg["notion"]["signals_db"], cfg["signal_fields"]
    prefix = cfg["signal_defaults"]["id_prefix"]
    tech = store.tech_field()
    author_f = f.get("author") if f.get("author") in n.schema(db) else None
    if not tech and not author_f:
        print(f"В базе нет ни текстовой колонки «{f.get('tech_id')}», ни поля «{f.get('author')}» — переносить некуда.")
        return 1
    plan = []
    for p in n.query(db, filter={"property": f["batch"], "rich_text": {"is_not_empty": True}}):
        if plain(p, f["batch"]) not in (cfg["signal_defaults"]["batch_bot"], cfg["signal_defaults"]["batch_legal"],
                                        cfg["signal_defaults"].get("batch_news")):
            continue
        values, notes = {}, []
        m = re.match(rf"({re.escape(prefix)}-\d{{4}})\s+(.+)", page_title(p), re.S)
        if tech and m:
            values[f["title"]], values[tech] = m.group(2).strip(), m.group(1)
            notes.append(f"{m.group(1)} → «{tech}»")
        who = re.search(r"\[Кто внёс\]\s*([^,\n]+)", plain(p, f["limitations"]))
        if author_f and who and not plain(p, author_f):
            value = store.author_value(Signal(author=who.group(1).strip()))
            if value is not None:
                values[author_f] = value
                notes.append(f"«{author_f}» = {who.group(1).strip()}")
            else:
                notes.append(f"«{author_f}»: {who.group(1).strip()} не найден(а) в Notion, пропускаю")
        if values:
            plan.append((p["id"], values))
        if notes:
            print(" •", (m.group(2).strip() if m else page_title(p))[:70], "|", "; ".join(notes))
    if not plan:
        print("Менять нечего.")
        return 0
    if dry:
        print(f"Пробный запуск: изменились бы {len(plan)} записей. Ничего не записано.")
        return 0
    if input(f"Изменить {len(plan)} записей в базе? (да/нет) ").strip().lower() not in ("да", "y", "yes", "д"):
        print("Ничего не изменено.")
        return 0
    for page_id, values in plan:
        n.update(page_id, db, values)
    print(f"Готово: изменено записей — {len(plan)}.")
    return 0


async def one_off(cmd: str, cfg, dry: bool):
    n = Notion(cfg["secrets"]["notion"])
    store = SignalStore(n, cfg)
    llm = make_llm(cfg)
    bot = None
    if not dry and cfg["secrets"]["telegram"]:
        from telegram import Bot

        from app.tg import request
        bot = Bot(cfg["secrets"]["telegram"], request=request())
    admin = cfg["telegram"].get("admin_chat_id")

    async def out(text):
        print(text)
        if bot and admin and text:
            from app.tg import send
            await send(bot, admin, text[:3900], parse_mode="HTML", disable_web_page_preview=True)

    if cmd == "legal":
        days = next((int(a.split("=")[1]) for a in sys.argv if a.startswith("--days=")), None)
        rep = await asyncio.to_thread(legal_watch.run, cfg, store, State(), llm, dry, None, days)
        await out("Автоподтяжка регуляторики:\n" + ("\n".join(rep) or "новых сигналов нет"))
    elif cmd == "news":
        if not dry and not (cfg.get("news_watch") or {}).get("enabled"):
            print("Мониторинг новостей выключен: в config.yaml стоит news_watch → enabled: false. "
                  "Пробный прогон работает и так: run.py news --dry-run")
            return
        rep = await asyncio.to_thread(news_watch.run, cfg, store, State(), llm, dry)
        await out("Мониторинг новостей:\n" + (html_escape("\n".join(rep)) or "новых сигналов нет"))
    elif cmd == "chats":
        if not dry:
            print("Карточки из чатов присылает сам бот по расписанию. Вручную только проба: run.py chats --dry-run")
            return
        days = next((int(a.split("=")[1]) for a in sys.argv if a.startswith("--days=")), None)
        res = await asyncio.to_thread(chat_watch.scan, cfg, State(), llm, store.clusters(), days)
        for c in res["cards"]:
            s = c["signal"]
            print(f"✅ ({s['cluster'] or 'без кластера'}) {s['title']}\n   {s['observation']}\n   Почему: {s['why']}\n   {s['source']}")
        print("\n".join(res["notes"]) or f"Кандидатов: {len(res['cards'])}.")
    elif cmd == "chat-digest":
        if not dry:
            print("Дайджест из чатов публикует сам бот по четвергам. Вручную только проба: run.py chat-digest --dry-run")
            return
        items, left = await asyncio.to_thread(chat_digest.ChatDigest(cfg, store, State(), llm).build)
        for i in items:
            print("✅" if i["url"] else "❔ не проверен:", i["title"])
        print("\n" + "".join(chat_digest.render(items, dt.date.today())) if items else "Публиковать нечего.")
        print(f"Не поместилось: {left}.")
    elif cmd == "digest":
        kind = next((a.split("=")[1] for a in sys.argv if a.startswith("--period=")), "week")
        days = next((int(a.split("=")[1]) for a in sys.argv if a.startswith("--days=")), None)
        print("\n".join(await digest.send(bot, cfg, store, llm, dry, kind=kind, days=days)))
    elif cmd == "graveyard":
        due = await asyncio.to_thread(reminders.revisit_due, n, cfg, State() if not dry else _Mem())
        await out(due or "Сроков «когда вернуться» на сегодня нет.")
        await out(await asyncio.to_thread(reminders.full_review, n, cfg))
    elif cmd == "launches":
        await out(await asyncio.to_thread(reminders.launches_review, n, cfg))


def undo_legal(cfg, day: str, batch_key: str = "batch_legal") -> int:
    n = Notion(cfg["secrets"]["notion"])
    db, f = cfg["notion"]["signals_db"], cfg["signal_fields"]
    start = dt.datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(cfg["timezone"]))
    pages = n.query(db, filter={"and": [
        {"property": f["batch"], "rich_text": {"equals": cfg["signal_defaults"][batch_key]}},
        {"timestamp": "created_time", "created_time": {"on_or_after": start.isoformat()}},
        {"timestamp": "created_time", "created_time": {"before": (start + dt.timedelta(days=1)).isoformat()}},
    ]})
    if not pages:
        print(f"За этот день сигналов с меткой «{cfg['signal_defaults'][batch_key]}» нет.")
        return 0
    from app.notion import page_title
    for p in pages:
        print(" •", page_title(p))
    if input(f"Отправить в корзину Notion {len(pages)} записей? (да/нет) ").strip().lower() not in ("да", "y", "yes", "д"):
        print("Ничего не удалено.")
        return 0
    for p in pages:
        n._req("PATCH", f"/pages/{p['id']}", json={"in_trash": True})
    print(f"Готово: {len(pages)} записей в корзине Notion (восстановить можно оттуда).")
    return 0


class _Mem(dict):
    def set(self, k, v):
        self[k] = v


def serve(cfg):
    from telegram.ext import Application

    from app.bot import SignalBot
    n = Notion(cfg["secrets"]["notion"])
    store = SignalStore(n, cfg)
    llm = make_llm(cfg)
    state = State()
    tz = ZoneInfo(cfg["timezone"])
    from app.tg import request, send as tg_send
    app = Application.builder().token(cfg["secrets"]["telegram"]).request(request()).build()
    cards = chat_watch.ChatCards(cfg, store, state)
    cards.register(app)          # before SignalBot: it takes every other button
    weekly = chat_digest.ChatDigest(cfg, store, state, llm)
    weekly.register(app)
    SignalBot(cfg, store, llm).register(app)
    admin = cfg["telegram"].get("admin_chat_id")
    sch = cfg["schedule"]

    async def notify(ctx, text):
        if admin and text:
            await tg_send(ctx.bot, admin, text[:3900], parse_mode="HTML", disable_web_page_preview=True)

    async def legal_job(ctx):
        rep = await asyncio.to_thread(legal_watch.run, cfg, store, state, llm)
        if rep:
            await notify(ctx, "<b>Автоподтяжка регуляторики</b>, новые сигналы:\n" + html_escape("\n".join(rep)))

    async def news_job(ctx):
        rep = await asyncio.to_thread(news_watch.run, cfg, store, state, llm)
        if rep:
            await notify(ctx, "<b>Мониторинг новостей</b>:\n" + html_escape("\n".join(rep)))

    async def chats_job(ctx):
        await notify(ctx, html_escape("\n".join(await cards.run(ctx.bot, llm))))

    async def digest_job(ctx):
        await digest.send(ctx.bot, cfg, store, llm)

    async def graveyard_job(ctx):
        await notify(ctx, await asyncio.to_thread(reminders.revisit_due, n, cfg, state))

    async def graveyard_full_job(ctx):
        await notify(ctx, await asyncio.to_thread(reminders.full_review, n, cfg))

    async def launches_job(ctx):
        await notify(ctx, await asyncio.to_thread(reminders.launches_review, n, cfg))

    async def quarter_job(ctx):
        await digest.send(ctx.bot, cfg, store, llm, kind="quarter")

    async def halfyear_job(ctx):
        await digest.send(ctx.bot, cfg, store, llm, kind="halfyear")

    from app import schedule
    tasks = {"legal": ("автоподтяжка", legal_job), "news": ("мониторинг новостей", news_job),
             "chats": ("сигналы из чатов", chats_job),
             "digest": ("дайджест", digest_job),
             "graveyard": ("кладбище", graveyard_job), "graveyard_full": ("пересмотр кладбища", graveyard_full_job),
             "launches": ("разбор запусков", launches_job),
             "quarter": ("квартальный срез", quarter_job), "halfyear": ("полугодовой срез", halfyear_job)}

    warned: set = set()

    async def tick(ctx):
        now = dt.datetime.now(tz).replace(tzinfo=None)
        for name in schedule.due(now, state, sch):
            title, fn = tasks[name]
            log.info("Задача «%s»", title)
            try:
                await fn(ctx)
                schedule.mark(name, now, state, sch)
            except Exception as e:     # not marked: retried at the next tick
                log.exception(title)
                key = (name, now.date())
                if key not in warned:      # one message per task per day, not every 15 minutes
                    warned.add(key)
                    await notify(ctx, f"⚠️ Ошибка в задаче «{title}», буду повторять каждые 15 минут: "
                                      f"{html_escape(str(e))[:400]}")

    async def chat_digest_tick(ctx):
        now = dt.datetime.now(tz).replace(tzinfo=None)
        try:
            await weekly.tick(ctx.bot, now)
        except Exception as e:
            log.exception("дайджест из чатов")
            if ("chat_digest", now.date()) not in warned:
                warned.add(("chat_digest", now.date()))
                await notify(ctx, f"⚠️ Ошибка в дайджесте из чатов, буду повторять каждые 15 минут: "
                                  f"{html_escape(str(e))[:400]}")

    # every 15 minutes, first check a minute after start: catches up what was missed while the Mac was off
    app.job_queue.run_repeating(tick, interval=900, first=60, name="tick")
    app.job_queue.run_repeating(chat_digest_tick, interval=900, first=90, name="chat_digest")
    log.info("Бот запущен. Остановить: Ctrl+C")
    # bootstrap_retries=-1: if the Mac wakes up without internet, keep retrying
    # instead of exiting; close_loop=False lets main() start again after a crash
    app.run_polling(drop_pending_updates=False, bootstrap_retries=-1, close_loop=False)


def html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def main():
    cfg = load_config()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    if not args:
        if not (cfg["secrets"]["telegram"] and cfg["secrets"]["notion"]):
            sys.exit("Нужны TELEGRAM_BOT_TOKEN и NOTION_TOKEN в .env (см. README).")
        import time
        from telegram.error import NetworkError, TimedOut
        while True:                      # never die from a network hiccup
            try:
                serve(cfg)
                return
            except (NetworkError, TimedOut, OSError) as e:
                log.warning("Нет связи (%s), перезапуск через 60 секунд", e)
                time.sleep(60)
    cmd = args[0]
    if cmd == "check":
        sys.exit(check(cfg))
    if cmd == "undo-legal" and len(args) == 2:
        sys.exit(undo_legal(cfg, args[1]))
    if cmd == "undo-news" and len(args) == 2:
        sys.exit(undo_legal(cfg, args[1], "batch_news"))
    if cmd == "move-ids":
        sys.exit(move_ids(cfg, dry))
    if cmd in ("legal", "news", "chats", "chat-digest", "digest", "graveyard", "launches"):
        return asyncio.run(one_off(cmd, cfg, dry))
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
