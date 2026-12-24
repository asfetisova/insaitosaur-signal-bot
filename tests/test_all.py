import asyncio
import datetime as dt
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import digest, legal_watch, reminders  # noqa: E402
from app.bot import SignalBot  # noqa: E402
from app.notion import build_value, plain  # noqa: E402
from app.signals import Signal, SignalStore  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
# tests run on the example settings, so they do not depend on your config.yaml
CFG = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
for _c in CFG["clusters"].values():
    _c["chat_id"] = -100
CFG["secrets"] = {}
AUTHOR = CFG["signal_fields"]["author"]   # the field the bot fills with the Telegram name


def sel(*names):
    return {"type": "select", "select": {"options": [{"name": n} for n in names]}}


SIGNAL_SCHEMA = {
    "Сигнал": {"type": "title"}, "Что увидели": {"type": "rich_text"},
    "Почему это спрос": {"type": "rich_text"}, "Доказательство": {"type": "rich_text"},
    "Источник": {"type": "rich_text"}, "Тип источника": sel("legal", "other"),
    "Ниша": {"type": "relation"}, "Сила сигнала": sel("strong", "medium", "weak"),
    "Статус": sel("raw", "checked"), "Кластер": sel("МПП", "РБЮ-право"),
    "Ограничения": {"type": "rich_text"}, "Дата": {"type": "date"}, "Метка партии": {"type": "rich_text"},
}
HYP_SCHEMA = {"Name": {"type": "title"}, "Статус": {"type": "status", "status": {"options": [{"name": "Не просмотрена"}, {"name": "Отклонена без теста"}, {"name": "Протестирована: провал"}]}},
              "Когда вернуться": {"type": "rich_text"}, "Причина отказа": {"type": "rich_text"}}


def txt(s, kind="rich_text"):
    return {"type": kind, kind: [{"plain_text": s}]}


class FakeNotion:
    def __init__(self):
        self.created = []
        self.pages = {CFG["notion"]["signals_db"]: [], CFG["notion"]["niches_db"]: [
            {"id": "niche-1", "properties": {"Name": txt("Логистика / склад / транспорт", "title")}}],
            CFG["notion"]["hypotheses_db"]: []}
        self.schemas = {CFG["notion"]["signals_db"]: SIGNAL_SCHEMA, CFG["notion"]["hypotheses_db"]: HYP_SCHEMA,
                        CFG["notion"]["niches_db"]: {"Name": {"type": "title"}}}

    def schema(self, db):
        return self.schemas[db]

    def options(self, db, prop):
        p = self.schemas[db].get(prop, {})
        return [o["name"] for o in p.get(p.get("type"), {}).get("options", [])] if p.get("type") in ("select", "status") else []

    def query(self, db, filter=None, sorts=None, limit=None):
        pages = self.pages[db]
        if filter and filter.get("title", {}).get("starts_with"):
            pre = filter["title"]["starts_with"]
            pages = [p for p in pages if plain(p, "Сигнал").startswith(pre)]
        if filter and "rich_text" in filter and "starts_with" in filter["rich_text"]:
            pages = [p for p in pages if plain(p, filter["property"]).startswith(filter["rich_text"]["starts_with"])]
        if filter and "rich_text" in filter and "contains" in filter["rich_text"]:
            pages = [p for p in pages if filter["rich_text"]["contains"] in plain(p, filter["property"])]
        if filter and "or" in filter:
            want = {(f.get("select") or f.get("status"))["equals"] for f in filter["or"]}
            pages = [p for p in pages if plain(p, "Статус") in want]
        return pages[:limit] if limit else pages

    def create(self, db, values):
        props = {}
        for k, v in values.items():
            if v in (None, "", []):
                continue
            t = self.schemas[db][k]["type"]
            if t in ("title", "rich_text"):
                props[k] = txt(str(v), t)
            elif t == "select":
                props[k] = {"type": "select", "select": {"name": v}}
            else:
                props[k] = {"type": t, t: v}
        page = {"id": f"p{len(self.created)}", "url": f"https://notion/p{len(self.created)}", "properties": props}
        self.created.append(values)
        self.pages[db].append(page)
        page = dict(page)
        page["_skipped"] = []
        return page

    people = [{"id": "u-sasha", "name": "Aleksandra Ivanova", "email": "sasha@example.com"},
              {"id": "u-anya", "name": "Anna Petrova", "email": "anna@example.com"}]

    def users(self):
        return self.people


class MemState(dict):
    def set(self, k, v):
        self[k] = v


# --- notion helpers --------------------------------------------------------
def test_build_value_select_matches_case():
    assert build_value(sel("raw"), "RAW") == {"select": {"name": "raw"}}
    assert build_value({"type": "status", "status": {"options": [{"name": "Done"}]}}, "nope") is None
    long = build_value({"type": "rich_text"}, "я" * 5000)["rich_text"]
    assert len(long) == 3 and sum(len(x["text"]["content"]) for x in long) == 5000


# --- store ------------------------------------------------------------------
def test_save_numbers_and_niche():
    n = FakeNotion()
    st = SignalStore(n, CFG)
    s = Signal(title="Тест", observation="увидели", why="потому", evidence="https://x", cluster="МПП",
               niche="Логистика / склад / транспорт", batch="Бот Telegram", extra_notes=["[Кто внёс] Аня"])
    p1 = st.save(s)
    p2 = st.save(Signal(observation="второй", niche="Нет такой", cluster="МПП"))
    assert p1["_sid"] == "BOT-0001" and p2["_sid"] == "BOT-0002"
    assert n.created[0]["Ниша"] == ["niche-1"]
    assert "[Кто внёс] Аня" in n.created[0]["Ограничения"]
    assert "[Ниша, не найдена в базе] Нет такой" in n.created[1]["Ограничения"]
    assert n.created[0]["Статус"] == "raw"


def test_missing_fields():
    assert Signal().missing() == ["что увидели", "ссылка или где найти", "почему это спрос", "кластер"]


# --- legal watch ------------------------------------------------------------
class FakeResp:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakePravo:
    def __init__(self, items):
        self.items = items
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        return FakeResp({"items": self.items if params["Index"] == 1 and params["block"] == "federal_authorities" else []})


def doc(eo, title, day):
    return {"eoNumber": eo, "title": title, "complexName": title, "name": title,
            "publishDateShort": f"{day}T00:00:00", "viewDate": "18.11.2026"}


def test_legal_keywords_without_llm():
    today = dt.date.today().isoformat()
    items = [
        doc("1", "Приказ Минтруда «Об утверждении профессионального стандарта „Специалист по логистике на транспорте“»", today),
        doc("2", "Указ Губернатора о мерах поддержки", today),
        doc("3", "Приказ Минтранса о требованиях к перевозкам грузов", today),   # cluster word but no training word
        doc("4", "Приказ об аттестации экспедиторов", "2000-01-01"),            # too old
    ]
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["legal_watch"]["require_llm"] = False
    n = FakeNotion()
    st = SignalStore(n, cfg)
    state = MemState()
    rep = legal_watch.run(cfg, st, state, llm=None, session=FakePravo(items))
    assert len(n.created) == 1, rep
    created = n.created[0]
    assert created["Тип источника"] == "legal"
    assert created["Доказательство"].endswith("/document/1")
    assert created["Метка партии"] == "Автоподтяжка: регуляторика"
    assert "Человеком не проверено" in created["Ограничения"]
    # second run: nothing duplicated
    legal_watch.run(cfg, st, state, llm=None, session=FakePravo(items))
    # sport programmes no longer match
    sport = [doc("5", "Об утверждении примерной дополнительной образовательной программы спортивной подготовки", today)]
    legal_watch.run(cfg, st, state, llm=None, session=FakePravo(sport))
    assert len(n.created) == 1
    assert len(n.created) == 1


def test_legal_with_llm_rejects_irrelevant():
    today = dt.date.today().isoformat()
    items = [doc("9", "Приказ об обучении по охране труда водителей грузового транспорта", today)]

    class L:
        def classify_legal(self, title, clusters):
            return None
    n = FakeNotion()
    legal_watch.run(CFG, SignalStore(n, CFG), MemState(), llm=L(), session=FakePravo(items))
    assert n.created == []


# --- digest -----------------------------------------------------------------
def test_revisit_due_once():
    n = FakeNotion()
    hyp = CFG["notion"]["hypotheses_db"]
    n.pages[hyp] = [
        {"id": "h1", "url": "https://n/h1", "properties": {
            "Name": txt("Курс А", "title"), "Статус": {"type": "status", "status": {"name": "Отклонена без теста"}},
            "Когда вернуться": txt("Пересмотреть после 01.03.2026")}},
        {"id": "h2", "url": "https://n/h2", "properties": {
            "Name": txt("Курс Б", "title"), "Статус": {"type": "status", "status": {"name": "Отклонена без теста"}},
            "Когда вернуться": txt("Вернуться 01.03.2030")}},
    ]
    st = MemState()
    msg = reminders.revisit_due(n, CFG, st, today=dt.date(2026, 11, 18))
    assert "Курс А" in msg and "Курс Б" not in msg
    assert reminders.revisit_due(n, CFG, st, today=dt.date(2026, 11, 19)) is None
    assert "На кладбище 2" in reminders.full_review(n, CFG)
    assert "нет поля-отметки" in reminders.launches_review(n, CFG)


# --- bot step mode (no LLM) -------------------------------------------------
def test_bot_step_mode_then_save():
    n = FakeNotion()
    bot = SignalBot(CFG, SignalStore(n, CFG), llm=None)
    replies = []

    def make_update(text=None, data=None):
        msg = SimpleNamespace(text=text, caption=None, forward_origin=None, chat=SimpleNamespace(send_action=AsyncMock()))
        msg.reply_text = AsyncMock(side_effect=lambda t, **k: replies.append((t, k)))
        q = None
        if data:
            q = SimpleNamespace(data=data, answer=AsyncMock(), message=msg,
                                edit_message_reply_markup=AsyncMock(), edit_message_text=AsyncMock())
        return SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(
            id=1, first_name="Аня", last_name=None, username="anya"), callback_query=q)

    ctx = SimpleNamespace(user_data={})
    run = asyncio.run
    run(bot.on_text(make_update("Три центра ДПО подняли цены на курс БДД"), ctx))
    run(bot.on_text(make_update("https://example.ru/bdd"), ctx))
    run(bot.on_text(make_update("Реестр перевозчиков с 01.03.2027 — нужен специалист"), ctx))
    # two clusters in schema → cluster buttons
    assert "К какому кластеру" in replies[-1][0]
    run(bot.on_button(make_update(data="cl:МПП"), ctx))
    assert "Сохранить" in str(replies[-1][1]["reply_markup"])
    run(bot.on_button(make_update(data="save"), ctx))
    assert "Сохранено" in replies[-1][0] and "BOT-0001" in replies[-1][0]
    v = n.created[0]
    assert v["Доказательство"] == "https://example.ru/bdd" and v["Кластер"] == "МПП"
    assert "@anya" in v["Ограничения"] and v["Метка партии"] == "Бот Telegram"
    assert ctx.user_data == {}


# --- real Notion client against a fake HTTP session ---------------------------
def test_notion_client_payloads():
    from app.notion import Notion

    class R:
        def __init__(self, data, code=200):
            self.data, self.status_code, self.headers, self.text = data, code, {}, ""

        def json(self):
            return self.data

    calls = []

    class S:
        headers = {}

        def request(self, method, url, timeout=None, json=None):
            calls.append((method, url, json))
            if url.endswith("/databases/11111111-1111-1111-1111-111111111111"):
                return R({"data_sources": [{"id": "ds1"}]})
            if url.endswith("/data_sources/ds1"):
                return R({"properties": SIGNAL_SCHEMA})
            if url.endswith("/data_sources/ds1/query"):
                return R({"results": [], "has_more": False})
            if url.endswith("/pages"):
                return R({"id": "new", "url": "https://n/new"})
            return R({"message": "nope"}, 404)

    n = Notion("tok", session=S())
    page = n.create(CFG["notion"]["signals_db"], {"Сигнал": "SIG-0001 x", "Статус": "raw",
                                                  "Ниша": ["niche-1"], "Нет поля": "y"})
    body = calls[-1][2]
    assert body["parent"] == {"type": "data_source_id", "data_source_id": "ds1"}
    assert body["properties"]["Статус"] == {"select": {"name": "raw"}}
    assert body["properties"]["Ниша"] == {"relation": [{"id": "niche-1"}]}
    assert page["_skipped"] == ["Нет поля"]


def test_notion_resolves_page_with_database_inside():
    from app.notion import Notion

    class R:
        def __init__(self, data, code=200):
            self.data, self.status_code, self.headers, self.text = data, code, {}, ""

        def json(self):
            return self.data

    class S:
        headers = {}

        def request(self, method, url, timeout=None, json=None):
            if "/databases/11111111" in url:
                return R({"message": "Provided database_id 1111 is a page, not a database."}, 400)
            if "/data_sources/11111111" in url:
                return R({"message": "Could not find data_source"}, 404)
            if "/blocks/11111111" in url:
                return R({"results": [{"id": "db-in", "type": "child_database",
                                       "child_database": {"title": "Сигналы рынка"}}], "has_more": False})
            if url.endswith("/databases/db-in"):
                return R({"data_sources": [{"id": "ds-real"}]})
            return R({"message": "nope"}, 404)

    assert Notion("t", session=S()).data_source("11111111111111111111111111111111") == "ds-real"


def test_numbering_ignores_other_schemes_and_link_is_detected():
    n = FakeNotion()
    db = CFG["notion"]["signals_db"]
    n.pages[db] = [{"id": "x", "properties": {"Сигнал": txt("BOT-2026-001 чужая схема", "title")}},
                   {"id": "y", "properties": {"Сигнал": txt("BOT-0007 наш", "title")}}]
    assert SignalStore(n, CFG).next_id() == "BOT-0008"

    bot = SignalBot(CFG, SignalStore(n, CFG), llm=None)
    replies = []
    msg = SimpleNamespace(text="Вакансий по БДД стало больше, https://hh.ru/vacancies?x=1.", caption=None,
                          forward_origin=None, chat=SimpleNamespace(send_action=AsyncMock()))
    msg.reply_text = AsyncMock(side_effect=lambda t, **k: replies.append(t))
    upd = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(
        id=1, first_name="А", last_name=None, username=None))
    ctx = SimpleNamespace(user_data={})
    asyncio.run(bot.on_text(upd, ctx))
    assert ctx.user_data["draft"].evidence == "https://hh.ru/vacancies?x=1"
    assert "Почему это говорит о спросе" in replies[-1]


def test_short_title_cuts_on_word():
    from app.signals import short
    t = short("слово " * 30)
    assert len(t) <= 81 and t.endswith("слово…")


def test_legal_requires_llm_and_stops_on_model_error():
    today = dt.date.today().isoformat()
    items = [doc("7", "Приказ об аттестации специалистов по перевозкам грузов", today)]
    n = FakeNotion()
    rep = legal_watch.run(CFG, SignalStore(n, CFG), MemState(), llm=None, session=FakePravo(items))
    assert "нет ANTHROPIC_API_KEY" in rep[0] and n.created == []

    class Broken:
        def classify_legal(self, *a):
            raise RuntimeError("credit balance is too low")
    state = MemState()
    rep = legal_watch.run(CFG, SignalStore(n, CFG), state, llm=Broken(), session=FakePravo(items))
    assert "Модель недоступна" in rep[0] and "legal_last_date" not in state and n.created == []


def test_llm_forced_tool_answer_and_skip_bad():
    from app.llm import LLM, BadAnswer
    llm = LLM.__new__(LLM)
    llm.model = "m"
    calls = []

    class Msgs:
        def create(self, **kw):
            calls.append(kw)
            if "сломай" in kw["messages"][0]["content"]:
                return SimpleNamespace(content=[SimpleNamespace(type="text", text="не знаю")])
            return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={
                "relevant": True, "cluster": "HR", "observation": "о", "why": "п", "title": "т"})])
    llm.client = SimpleNamespace(messages=Msgs())
    assert llm.classify_legal("Приказ", {"HR": []})["cluster"] == "HR"
    assert calls[0]["tool_choice"] == {"type": "tool", "name": "answer"}
    try:
        llm.classify_legal("сломай", {})
        assert False
    except BadAnswer:
        pass

    today = dt.date.today().isoformat()
    items = [doc("a", "сломай: приказ об аттестации водителей", today),
             doc("b", "Приказ об аттестации специалистов по перевозкам", today)]
    n = FakeNotion()
    state = MemState()
    rep = legal_watch.run(CFG, SignalStore(n, CFG), state, llm=llm, session=FakePravo(items))
    assert len(n.created) == 1 and "a" not in state["legal_seen"] and "b" in state["legal_seen"]
    assert any("Не разобрала" in r for r in rep)


def _sig(i, cluster="МПП", obs="o"):
    return {"id": str(i), "url": f"https://n/{i}", "title": f"BOT-{i:04d} заголовок {i}", "observation": obs,
            "why": "", "evidence": "", "source": "s", "cluster": cluster, "niche_ids": "", "strength": "weak"}


def test_digest_summary_one_message_per_chat():
    class L:
        def summarize_cluster(self, cluster, items, themes):
            return {"summary": f"Саммари {cluster}.", "themes": [{"title": "ЭТрН", "ids": [0, 1]},
                                                                 {"title": "реестр", "ids": [2]}]}
    sigs = [_sig(i) for i in range(5)] + [_sig(9, "HR")]
    built = digest.build_messages(sigs, CFG, L())
    chat = CFG["clusters"]["МПП"]["chat_id"]
    assert list(built["messages"]) == [chat]
    text = "".join(built["messages"][chat])
    assert "Новых: 6 сигналов" in text and "<b>МПП</b> — 5 сигналов" in text and "<b>HR</b> — 1 сигнал" in text
    assert "Саммари МПП." in text and "Чаще всего: ЭТрН (2), реестр (1)." in text
    assert text.count("<a href") == 1 and "Без новых сигналов: IT" in text
    assert text.index("МПП") < text.index("<b>HR")          # bigger cluster first


def test_digest_without_model_and_unrouted():
    import copy
    cfg = copy.deepcopy(CFG)
    for c in cfg["clusters"].values():
        c["chat_id"] = None
    cfg["telegram"]["admin_chat_id"] = None

    class S:
        def since(self, d):
            return [_sig(1)]
    bot = SimpleNamespace(send_message=AsyncMock())
    rep = asyncio.run(digest.send(bot, cfg, S()))
    assert "не задан чат" in rep[0]
    bot.send_message.assert_not_called()
    block = digest.cluster_block("МПП", [_sig(1)], None)
    assert "Без модели саммари нет" in block and "заголовок 1" in block


def test_digest_sends_picture_first():
    class S:
        def since(self, d):
            return [_sig(1)]
    order = []
    bot = SimpleNamespace(
        send_photo=AsyncMock(side_effect=lambda chat, data, **k: order.append(("photo", k.get("caption")))),
        send_message=AsyncMock(side_effect=lambda chat, text, **k: order.append(("text", text))))
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["telegram"]["admin_chat_id"] = None
    asyncio.run(digest.send(bot, cfg, S()))
    assert order[0][0] == "photo"
    # short digest travels as the caption, no separate text message
    assert order[0][1] and "Сигналы рынка за неделю" in order[0][1] and len(order) == 1


def test_chat_migration_is_followed(tmp_path, monkeypatch):
    from telegram.error import ChatMigrated
    import app.tg as tg
    sent = []

    async def sm(chat, text, **k):
        if chat == -1:
            raise ChatMigrated(-1009)
        sent.append(chat)
    monkeypatch.setattr(tg, "_remember_migration", lambda old, new: sent.append(("moved", old, new)))
    asyncio.run(tg.send(SimpleNamespace(send_message=sm), -1, "x"))
    assert sent == [("moved", -1, -1009), -1009]


def test_schedule_catches_up():
    from app import schedule
    sch = CFG["schedule"]
    st = MemState()
    wed = dt.datetime(2026, 11, 25, 14, 0)            # Mac turned on Wednesday afternoon
    assert set(schedule.due(wed, st, sch)) == {"legal", "news", "chats", "digest", "graveyard"}
    for name in schedule.due(wed, st, sch):
        schedule.mark(name, wed, st, sch)
    assert schedule.due(wed, st, sch) == []
    assert st["digest_sent_for"] == "2026-11-23"
    # next Monday before 10:07 — no digest yet; after — yes
    mon = dt.datetime(2026, 11, 30, 9, 0)
    assert "digest" not in schedule.due(mon, st, sch) and "legal" not in schedule.due(mon, st, sch)
    assert "digest" in schedule.due(dt.datetime(2026, 11, 30, 10, 30), st, sch)
    # graveyard full review: on 15 Jan or any later day of January if missed, once
    jan = dt.datetime(2027, 1, 17, 12, 0)
    assert "graveyard_full" in schedule.due(jan, st, sch)
    schedule.mark("graveyard_full", jan, st, sch)
    assert "graveyard_full" not in schedule.due(dt.datetime(2027, 1, 20, 12, 0), st, sch)
    assert "graveyard_full" not in schedule.due(dt.datetime(2027, 1, 10, 12, 0), MemState(), sch)


def test_period_bounds():
    s, e, title, _ = digest.period_bounds("quarter", dt.date(2027, 4, 2))
    assert (s, e) == (dt.date(2027, 1, 1), dt.date(2027, 4, 1)) and "1 квартал 2027 (01.01–31.03)" in title
    s, e, title, _ = digest.period_bounds("halfyear", dt.date(2027, 1, 2))
    assert (s, e) == (dt.date(2026, 7, 1), dt.date(2027, 1, 1)) and "2 полугодие 2026" in title
    s, e, _, _ = digest.period_bounds("halfyear", dt.date(2027, 7, 3))
    assert (s, e) == (dt.date(2027, 1, 1), dt.date(2027, 7, 1))
    s, e, _, _ = digest.period_bounds("quarter", dt.date(2027, 10, 2))
    assert (s, e) == (dt.date(2027, 7, 1), dt.date(2027, 10, 1))


def test_slices_scheduled_and_rendered():
    from app import schedule
    import copy
    sch = copy.deepcopy(CFG["schedule"])
    sch.pop("quarter_slice", None)            # old config without the section: defaults apply
    st = MemState()
    assert "halfyear" in schedule.due(dt.datetime(2027, 1, 2, 11, 0), st, sch)
    assert "quarter" not in schedule.due(dt.datetime(2027, 1, 2, 11, 0), st, sch)
    assert "quarter" in schedule.due(dt.datetime(2027, 4, 9, 11, 0), st, sch)
    schedule.mark("quarter", dt.datetime(2027, 4, 9, 11, 0), st, sch)
    assert "quarter" not in schedule.due(dt.datetime(2027, 4, 20, 11, 0), st, sch)

    class L:
        def summarize_period(self, cluster, items, themes, period):
            return {"summary": "Накопилось.", "themes": [{"title": "ЭТрН", "ids": [0, 1]}],
                    "candidates": ["Практикум для экспедиторов"]}
    block = digest.cluster_block("МПП", [_sig(1), _sig(2)], L(), 3, "квартал")
    assert "Устойчивые темы: ЭТрН (2)." in block and "Кандидаты в гипотезы: Практикум для экспедиторов." in block
    built = digest.build_messages([_sig(1)], CFG, L(), "Срез сигналов: 4 квартал 2026", "квартал")
    text = "".join(next(iter(built["messages"].values())))
    assert "Срез сигналов: 4 квартал 2026" in text and "Всего за период: 1 сигнал" in text
    assert "Без сигналов за период" in text


def test_current_quarter_slice():
    s, e, title, _ = digest.period_bounds("current", dt.date(2026, 11, 26))
    assert (s, e) == (dt.date(2026, 10, 1), dt.date(2026, 11, 27)) and title.endswith("4 квартал 2026, на 26.11")


def test_legal_signals_are_notes_not_summary():
    seen = []

    class L:
        def summarize_cluster(self, cluster, items, themes):
            seen.extend(items)
            return {"summary": "Живые сигналы.", "themes": []}
    legal = [dict(_sig(i), batch="Автоподтяжка: регуляторика", title=f"BOT-{i:04d} Профстандарт {i}") for i in range(5)]
    live = [dict(_sig(9), batch="Бот Telegram")]
    block = digest.cluster_block("МПП", legal + live, L(), 3, None, "Автоподтяжка: регуляторика")
    assert len(seen) == 1                       # only the live signal went to the model
    assert "<b>МПП</b> — 1 сигнал + нормативка 5" in block
    assert "📜 Нормативка (5): Профстандарт 0; Профстандарт 1; Профстандарт 2 и ещё 2." in block
    only_legal = digest.cluster_block("IT", legal[:1], L(), 3, None, "Автоподтяжка: регуляторика")
    assert "Живые сигналы" not in only_legal and "📜" in only_legal and "<b>IT</b> — нормативка 1" in only_legal


def test_research_legal_signals_count_as_normative():
    research_legal = dict(_sig(3), batch="Отраслевой ресёрч: логистика", source_type="legal")
    block = digest.cluster_block("МПП", [research_legal, _sig(4)], None, 3, None, "Автоподтяжка: регуляторика")
    assert "нормативка 1" in block and "Рынок: " in block


def test_profiles_go_into_prompts():
    from app.llm import LLM, profile_text
    cfg = {"profiles": yaml.safe_load((ROOT / "clusters.example.yaml").read_text(encoding="utf-8"))}
    assert "Инженер ПТО" in profile_text(cfg["profiles"], only="МПП")
    assert "Финансы" not in profile_text(cfg["profiles"], only="МПП")
    llm = LLM.__new__(LLM)
    llm.model, llm.profiles = "m", cfg["profiles"]
    seen = {}

    class Msgs:
        def create(self, **kw):
            seen["system"] = kw["system"]
            return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"summary": "s", "themes": []})])
    llm.client = SimpleNamespace(messages=Msgs())
    llm.summarize_cluster("МПП", [_sig(1)], 3)
    assert "Инженер-сметчик" in seen["system"] and "подкрепляет курс" in seen["system"]


# --- technical index column and «Кто внёс» -----------------------------------
def _with_fields(n, author_type="rich_text"):
    author = {"type": author_type}
    if author_type == "select":
        author["select"] = {"options": [{"name": "Aleksandra Ivanova"}, {"name": "Anna Petrova"}]}
    n.schemas[CFG["notion"]["signals_db"]] = {**SIGNAL_SCHEMA, "Технический индекс": {"type": "rich_text"},
                                              AUTHOR: author}
    return n


def test_index_goes_to_its_own_column_and_title_has_no_code():
    n = _with_fields(FakeNotion())
    st = SignalStore(n, CFG)
    page = st.save(Signal(title="Тест", observation="о", cluster="МПП", author="Аня", author_handle="@anya"))
    v = n.created[0]
    assert v["Сигнал"] == "Тест" and v["Технический индекс"] == "BOT-0001" and page["_sid"] == "BOT-0001"
    assert v[AUTHOR] == "Аня (@anya)" and "[Кто внёс]" not in v["Ограничения"]
    assert not page["_author_missing"]
    # numbering counts both the new column and old titles that still carry the code
    db = CFG["notion"]["signals_db"]
    n.pages[db].append({"id": "old", "properties": {"Сигнал": txt("BOT-0007 старый", "title")}})
    assert st.next_id() == "BOT-0008"
    n.pages[db].append({"id": "new", "properties": {"Сигнал": txt("без кода", "title"),
                                                    "Технический индекс": txt("BOT-0011")}})
    assert st.next_id() == "BOT-0012"


def test_without_new_columns_old_behaviour_stays():
    n = FakeNotion()
    page = SignalStore(n, CFG).save(Signal(title="Тест", observation="о", cluster="МПП", author="Аня"))
    v = n.created[0]
    assert v["Сигнал"] == "BOT-0001 Тест" and "Технический индекс" not in v and AUTHOR not in v
    assert v["Ограничения"].startswith("[Кто внёс] Аня, через бота") and not page["_author_missing"]


def test_author_select_and_person_match_cyrillic_to_latin():
    from app.signals import same_person
    assert same_person("Александра Иванова", ["Anna Petrova", "Aleksandra Ivanova"]) == "Aleksandra Ivanova"
    assert same_person("Ivanova Alexandra (@sasha)", ["Aleksandra Ivanova"]) == "Aleksandra Ivanova"
    assert same_person("Саша", ["Aleksandra Ivanova"]) is None

    n = _with_fields(FakeNotion(), "select")
    SignalStore(n, CFG).save(Signal(observation="о", cluster="МПП", author="Александра Иванова"))
    assert n.created[0][AUTHOR] == "Aleksandra Ivanova"

    n = _with_fields(FakeNotion(), "people")
    st = SignalStore(n, CFG)
    st.save(Signal(observation="о", cluster="МПП", author="Александра Иванова"))
    st.save(Signal(observation="о", cluster="МПП", author="anna@example.com"))      # e-mail from telegram.authors
    page = st.save(Signal(observation="о", cluster="МПП", author="Саша", author_handle="@sasha"))
    assert n.created[0][AUTHOR] == ["u-sasha"] and n.created[1][AUTHOR] == ["u-anya"]
    assert AUTHOR not in n.created[2] and page["_author_missing"]
    assert "[Кто внёс] Саша (@sasha)" in n.created[2]["Ограничения"]
    assert build_value({"type": "people"}, ["u-sasha"]) == {"people": [{"id": "u-sasha"}]}


def test_strip_code_only_removes_codes():
    from app.signals import strip_code
    assert strip_code("BOT-0012 Профстандарт логиста") == "Профстандарт логиста"
    assert strip_code("MPP-L-50 «вебинарами никого не удивить»") == "«вебинарами никого не удивить»"
    assert strip_code("Три центра ДПО подняли цены") == "Три центра ДПО подняли цены"


def test_bot_fills_author_from_telegram_and_config():
    cfg = {**CFG, "telegram": {**CFG["telegram"], "authors": {"@Sasha_I": "Aleksandra Ivanova"}}}
    n = _with_fields(FakeNotion(), "people")
    bot = SignalBot(cfg, SignalStore(n, cfg), llm=None)
    replies = []

    def make_update(text=None, data=None):
        msg = SimpleNamespace(text=text, caption=None, forward_origin=None, chat=SimpleNamespace(send_action=AsyncMock()))
        msg.reply_text = AsyncMock(side_effect=lambda t, **k: replies.append(t))
        q = data and SimpleNamespace(data=data, answer=AsyncMock(), message=msg,
                                     edit_message_reply_markup=AsyncMock(), edit_message_text=AsyncMock())
        return SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(
            id=7, first_name="Саша", last_name=None, username="sasha_i"), callback_query=q)

    ctx = SimpleNamespace(user_data={})
    for text in ("Вакансий логистов стало больше", "https://hh.ru/x", "Нужны специалисты"):
        asyncio.run(bot.on_text(make_update(text), ctx))
    asyncio.run(bot.on_button(make_update(data="cl:МПП"), ctx))
    asyncio.run(bot.on_button(make_update(data="save"), ctx))
    v = n.created[0]
    assert v[AUTHOR] == ["u-sasha"] and v["Сигнал"] == "Вакансий логистов стало больше"
    assert v["Технический индекс"] == "BOT-0001" and not v.get("Ограничения")
    assert "Вакансий логистов стало больше</a> (индекс BOT-0001)" in replies[-1]


# --- legal watch: retries and the log ------------------------------------------
def test_legal_retries_before_failing_and_logs_counts(caplog):
    import logging

    import requests
    today = dt.date.today().isoformat()
    items = [doc("21", "Приказ об обучении по охране труда водителей грузового транспорта", today),
             doc("22", "Указ о награждении", today)]

    class Flaky(FakePravo):
        fails = 2

        def get(self, url, params=None, timeout=None):
            if self.fails:
                self.fails -= 1
                raise requests.ConnectTimeout("no answer")
            return super().get(url, params, timeout)

    pauses = []
    docs = legal_watch.fetch_new(["federal_authorities"], dt.date.today(), Flaky(items), sleep=pauses.append)
    assert len(docs) == 2 and pauses == [20, 60]          # two hiccups are survived silently

    dead = Flaky(items)
    dead.fails = 99
    try:
        legal_watch.fetch_new(["federal_authorities"], dt.date.today(), dead, sleep=pauses.append)
        raise AssertionError("must fail after three attempts")
    except requests.ConnectTimeout:
        pass

    class L:
        def classify_legal(self, title, clusters):
            return None
    with caplog.at_level(logging.INFO, logger="app.legal_watch"):
        legal_watch.run(CFG, SignalStore(FakeNotion(), CFG), MemState(), llm=L(), session=FakePravo(items))
    text = caplog.text
    assert "отклонено моделью: 21" in text
    assert "новых 2; без ключевых слов 1, отклонено моделью 1, уже в базе 0, не разобрано 0, взято 0" in text


# --- news watch ------------------------------------------------------------------
RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>РБК</title>
<item><title>Минтранс вводит обязательную аттестацию логистов</title><link>https://rbc.example/1</link>
<description>&lt;p&gt;С марта 2027 года &lt;b&gt;экспедиторы&lt;/b&gt; сдают экзамен&lt;/p&gt;</description>
<pubDate>{now}</pubDate></item>
<item><title>Курс доллара вырос</title><link>https://rbc.example/2</link><pubDate>{now}</pubDate></item>
<item><title>Старая новость</title><link>https://rbc.example/3</link><pubDate>Mon, 02 Jan 2023 10:00:00 +0300</pubDate></item>
</channel></rss>"""
ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>BBC</title>
<entry><title>Firms rush to retrain accountants for AI audits</title>
<link rel="alternate" href="https://bbc.example/a"/><summary>New rules.</summary><updated>{iso}</updated></entry>
</feed>"""


class FakeFeeds:
    """requests-like session: url → bytes, or an exception for a dead feed."""
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, headers=None, timeout=None):
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return SimpleNamespace(content=page.encode("utf-8"), raise_for_status=lambda: None)


class NewsLLM:
    def __init__(self, picks=(0, 1), cluster="МПП"):
        self.picks, self.cluster, self.seen_titles, self.taken_seen = list(picks), cluster, [], []

    def pick_news(self, items):
        self.seen_titles += [i["title"] for i in items]
        return [n for n in self.picks if n < len(items)]

    def classify_news(self, item, clusters, taken=None):
        self.taken_seen.append(list(taken or []))
        if "Курс доллара" in item["title"]:
            return None
        return {"relevant": True, "cluster": self.cluster, "title": "Аттестация логистов",
                "observation": "Вводят экзамен", "why": "Придётся учиться"}


def _news_cfg(feeds, **kw):
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["news_watch"] = {**cfg["news_watch"], "enabled": True, "feeds": feeds, **kw}
    return cfg


def _feeds_now():
    from email.utils import format_datetime
    now = dt.datetime.now(dt.timezone.utc)
    return RSS.format(now=format_datetime(now)), ATOM.format(iso=now.isoformat())


def test_news_parses_rss_and_atom_and_refuses_entities():
    from app import news_watch
    rss, atom = _feeds_now()
    items = news_watch.parse_feed(rss.encode(), "РБК")
    assert [i["url"] for i in items] == ["https://rbc.example/1", "https://rbc.example/2", "https://rbc.example/3"]
    assert items[0]["summary"] == "С марта 2027 года экспедиторы сдают экзамен" and items[0]["date"].tzinfo
    a = news_watch.parse_feed(atom.encode(), "BBC")
    assert a[0]["url"] == "https://bbc.example/a" and a[0]["source"] == "BBC" and a[0]["date"]
    try:
        news_watch.parse_feed(b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>', "x")
        raise AssertionError("entities must be refused")
    except ValueError:
        pass


def test_news_run_saves_picks_once_and_survives_dead_feed():
    from app import news_watch
    rss, atom = _feeds_now()
    cfg = _news_cfg({"РБК": "u1", "BBC": "u2", "Мёртвая": "u3"})
    feeds = FakeFeeds({"u1": rss, "u2": atom, "u3": OSError("blocked")})
    n, state, llm = FakeNotion(), MemState(), NewsLLM()
    st = SignalStore(n, cfg)
    rep = news_watch.run(cfg, st, state, llm=llm, session=feeds)
    # the old item is not shown to the model; the picked «курс доллара» is rejected at step two
    assert "Старая новость" not in llm.seen_titles and len(llm.seen_titles) == 3
    assert len(n.created) == 1 and len(rep) == 1, rep
    v = n.created[0]
    assert v["Доказательство"] == "https://rbc.example/1" and v["Кластер"] == "МПП"
    assert v["Метка партии"] == "Автоподтяжка: новости" and v["Тип источника"] == "other"
    assert v["Источник"].startswith("РБК, опубликовано") and "Человеком не проверено" in v["Ограничения"]
    assert state["news_feed_fails"] == {"Мёртвая": 1}
    # second run: everything is already seen, nothing goes to the model or to the base
    llm2 = NewsLLM()
    assert news_watch.run(cfg, st, state, llm=llm2, session=feeds) == []
    assert llm2.seen_titles == [] and len(n.created) == 1
    # the dead feed is reported once, on the third failure in a row
    rep3 = news_watch.run(cfg, st, state, llm=llm2, session=feeds)
    assert len(rep3) == 1 and "Мёртвая" in rep3[0] and "3 запуска подряд" in rep3[0]
    assert news_watch.run(cfg, st, state, llm=llm2, session=feeds) == []


def test_news_limit_unknown_cluster_dry_run_and_switch():
    from app import news_watch
    rss, atom = _feeds_now()
    feeds = FakeFeeds({"u1": rss, "u2": atom})
    # limit 1: the second good candidate is not saved
    cfg = _news_cfg({"РБК": "u1", "BBC": "u2"}, max_signals_per_run=1)
    n = FakeNotion()
    news_watch.run(cfg, SignalStore(n, cfg), MemState(), llm=NewsLLM(picks=(0, 2)), session=feeds)
    assert len(n.created) == 1
    # the second candidate is judged knowing what is already taken today (one story — one signal)
    both = NewsLLM(picks=(0, 2))
    news_watch.run(_news_cfg({"РБК": "u1", "BBC": "u2"}), SignalStore(FakeNotion(), cfg), MemState(), llm=both, session=feeds)
    assert both.taken_seen[0] == [] and "Аттестация логистов" in both.taken_seen[1][0]
    # a cluster that is not in the base is not written (no new select options)
    n = FakeNotion()
    news_watch.run(cfg, SignalStore(n, cfg), MemState(), llm=NewsLLM(cluster="Космос"), session=feeds)
    assert n.created == []
    # dry run: shows feeds and verdicts, writes nothing, remembers nothing
    cfg = _news_cfg({"РБК": "u1", "BBC": "u2"})
    n, state = FakeNotion(), MemState()
    rep = news_watch.run(cfg, SignalStore(n, cfg), state, llm=NewsLLM(), session=feeds, dry_run=True)
    text = "\n".join(rep)
    assert "лента «РБК»: 3 заголовков, новых 2" in text and "✅ ВЗЯТО (МПП)" in text and "отклонено: [РБК] Курс доллара" in text
    assert n.created == [] and "news_seen" not in state
    # switched off, no model, all feeds dead
    off = _news_cfg({"РБК": "u1"}, enabled=False)
    assert news_watch.run(off, SignalStore(n, off), MemState(), llm=NewsLLM(), session=feeds) == []
    assert "нет ANTHROPIC_API_KEY" in news_watch.run(cfg, SignalStore(n, cfg), MemState(), llm=None, session=feeds)[0]
    dead = FakeFeeds({"u1": OSError("x"), "u2": OSError("y")})
    try:
        news_watch.run(cfg, SignalStore(n, cfg), MemState(), llm=NewsLLM(), session=dead)
        raise AssertionError("must raise when no feed opens")
    except RuntimeError:
        pass


def test_news_model_failure_keeps_candidates_for_next_run():
    from app import news_watch
    rss, atom = _feeds_now()
    cfg = _news_cfg({"РБК": "u1"})
    feeds = FakeFeeds({"u1": rss})

    class Down(NewsLLM):
        def classify_news(self, item, clusters, taken=None):
            raise RuntimeError("overloaded")
    n, state = FakeNotion(), MemState()
    st = SignalStore(n, cfg)
    rep = news_watch.run(cfg, st, state, llm=Down(), session=feeds)
    assert "Модель недоступна" in rep[0] and state["news_seen"] == []
    news_watch.run(cfg, st, state, llm=NewsLLM(), session=feeds)
    assert len(n.created) == 1 and len(state["news_seen"]) == 2


def test_news_in_digest_is_a_note_and_news_is_scheduled():
    from app import schedule
    news = [dict(_sig(i), batch="Автоподтяжка: новости", title=f"Новость {i}") for i in range(4)]
    block = digest.cluster_block("МПП", [_sig(10), _sig(11)] + news, None, 3, None,
                                 "Автоподтяжка: регуляторика", "Автоподтяжка: новости")
    assert "2 сигнала + новости 4" in block and "📰 Новости (4): Новость 0; Новость 1; Новость 2 и ещё 1." in block
    only = digest.cluster_block("МПП", news[:1], None, 3, None, "Автоподтяжка: регуляторика", "Автоподтяжка: новости")
    assert "— новости 1" in only and "Рынок:" not in only
    st, sch = MemState(), CFG["schedule"]
    assert "news" not in schedule.due(dt.datetime(2026, 12, 15, 9, 30), st, sch)
    late = dt.datetime(2026, 12, 15, 9, 45)
    assert "news" in schedule.due(late, st, sch)
    schedule.mark("news", late, st, sch)
    assert "news" not in schedule.due(late, st, sch)


def test_digest_for_last_n_days():
    class Store:
        asked = None

        def since(self, days):
            Store.asked = days
            return [_sig(1), _sig(2)]
    rep = asyncio.run(digest.send(None, CFG, Store(), None, dry_run=True, days=30))
    text = "\n".join(rep)
    assert Store.asked == 30 and "Сигналы рынка за месяц" in text and "Всего за период" in text


# --- signals from work chat exports -----------------------------------------
class PickLLM:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer or [], error, []

    def pick_chat(self, chat, messages, clusters, shown, dropped=()):
        self.dropped = list(dropped)
        self.calls.append((chat, messages, list(shown)))
        if self.error:
            raise self.error
        return self.answer

    def check_chat(self, signal, messages, dropped=()):
        return "возврат" not in signal["title"]


FOUND = {"ids": [1], "title": "Просят курс по ВЭД", "observation": "Клиент просит курс по ВЭД",
         "why": "Темы нет в портфеле", "cluster": "мпп"}


def _export(folder, day, *msgs):
    import json
    (folder / f"telegram_{day}.json").write_text(json.dumps([
        {"chat": "Продажи" if c < 0 else "Личное", "chat_id": c, "message_id": i, "author": "Иван Петров",
         "date": f"{day}T14:00:00+01:00", "text": t, "link": f"https://t.me/c/5/{i}"}
        for c, i, t in msgs], ensure_ascii=False), encoding="utf-8")


def _chat_cfg(folder, **kw):
    return {**CFG, "telegram": {**CFG["telegram"], "admin_chat_id": 7},
            "chat_watch": {"enabled": True, "folder": str(folder), "chats": {-5: "Продажи"}, **kw}}


def test_chat_scan_reads_only_chosen_chats_without_personal_data(tmp_path):
    from app import chat_watch
    _export(tmp_path, "2026-12-23", (-5, 1, "привет"), (-5, 2, "Клиент +7 (912) 345-67-89, a@b.ru, @ivan_petrov ждёт ВЭД"),
            (-6, 3, "другой чат"), (42, 4, "личное"))
    llm = PickLLM([FOUND])
    res = chat_watch.scan(_chat_cfg(tmp_path), MemState(), llm, ["МПП"], today=dt.date(2026, 12, 24))
    (chat, msgs, _), = llm.calls
    assert msgs == ["привет", "Клиент [номер], [почта], [ник] ждёт ВЭД"] and "Петров" not in str(llm.calls)
    s = res["cards"][0]["signal"]
    assert s["cluster"] == "МПП" and s["evidence"] == "https://t.me/c/5/2" and res["last"] == "2026-12-23"
    assert s["source"] == "Рабочий чат «Продажи», 23.12.2026"


def test_privacy_hides_people_and_keeps_meaning():
    from app.privacy import author_words, clean
    assert clean("От: Ивановой Марии Петровны") == "От: [имя]"
    assert clean("Павел, привет! Спроси у Кати и Смирновой Екатерины") == "[имя], привет! Спроси у [имя] и [имя]"
    assert clean("Петрова Ольга — 1 234 500 ₽") == "[имя] — 1 234 500 ₽"
    assert clean("https://crm.example.com/leads/detail/123") == "[ссылка crm.example.com]"
    assert clean("Смирнова Татьяна\nСвяжитесь с Антоном") == "[имя] Свяжитесь с [имя]"
    assert clean("Адрес: г. Москва, Ленина 5\nПричина: дорого") == "[адрес] Причина: дорого"
    assert clean("Позвони Воробьишкину", author_words(["Анна Воробьишкину"])) == "Позвони [имя]"
    for same in ("В 2026 году 150 000 вакансий", "Маркетинг для Маркетплейсов", "Надо обсудить курс по Финансам",
                 "Российские компании ждут Китай", "Клиент хочет Аналитику и Менеджмент", "Анализ рынка в Казани"):
        assert clean(same) == same, same


def test_chat_run_sends_cards_once_and_retries_after_model_failure(tmp_path):
    import pytest
    from app import chat_watch
    today = dt.date.today()
    _export(tmp_path, (today - dt.timedelta(days=1)).isoformat(), (-5, 1, "а"), (-5, 2, "б"))
    st, n = MemState(), FakeNotion()
    cards = chat_watch.ChatCards(_chat_cfg(tmp_path), SignalStore(n, CFG), st)
    tg = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)))
    with pytest.raises(RuntimeError):
        asyncio.run(cards.run(tg, PickLLM(error=RuntimeError("401"))))
    assert not st and not tg.send_message.called
    asyncio.run(cards.run(tg, PickLLM([FOUND])))
    again = PickLLM([FOUND])
    asyncio.run(cards.run(tg, again))
    assert tg.send_message.call_count == 1 and not again.calls and "55" in st["chat_cards"]
    assert tg.send_message.call_args[0][0] == 7 and not n.created     # nothing in the base without a person
    off = chat_watch.ChatCards(_chat_cfg(tmp_path, enabled=False), None, MemState())
    assert asyncio.run(off.run(tg, again)) == []


def test_chat_card_buttons(tmp_path):
    from app import chat_watch
    n = FakeNotion()
    sig = {"title": "Т", "observation": "О", "cluster": "", "evidence": "https://t.me/c/5/2"}
    st = MemState(chat_cards={"55": {"key": "-5:2", "signal": sig}, "56": {"key": "-5:3", "signal": sig}})
    cards = chat_watch.ChatCards(_chat_cfg(tmp_path), SignalStore(n, CFG), st)
    texts = []

    def press(data, mid=55, chat=7):
        q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(
            side_effect=lambda t, **k: texts.append(t)), message=SimpleNamespace(
            message_id=mid, chat=SimpleNamespace(id=chat), reply_text=AsyncMock()))
        asyncio.run(cards.on_button(SimpleNamespace(callback_query=q), None))
    press("cw:save", chat=8)                      # someone else's chat
    assert not n.created
    press("cw:cl:МПП")
    press("cw:save")
    press("cw:save")
    press("cw:drop", mid=56)
    assert len(n.created) == 1 and n.created[0]["Кластер"] == "МПП" and n.created[0]["Доказательство"] == "https://t.me/c/5/2"
    assert "Сохранено" in texts[1] and "Не сигнал" in texts[2] and st["chat_cards"] == {}
    assert st["chat_dropped"] == ["Т"]


def test_chat_cards_over_limit_wait_for_the_next_day(tmp_path):
    from app import chat_watch
    day = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    _export(tmp_path, day, *((-5, i, f"т{i}") for i in range(5)))
    st = MemState(chat_dropped=["Скрипт продаж"])
    cards = chat_watch.ChatCards(_chat_cfg(tmp_path, max_cards_per_run=2), SignalStore(FakeNotion(), CFG), st)
    ids = iter(range(1, 99))
    tg = SimpleNamespace(send_message=AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(message_id=next(ids))))
    llm = PickLLM([{**FOUND, "ids": [i], "title": f"С{i}"} for i in range(5)])
    assert "Ещё карточек из чатов: 3" in asyncio.run(cards.run(tg, llm))[0]
    assert llm.dropped == ["Скрипт продаж"] and tg.send_message.call_count == 2
    asyncio.run(cards.run(tg, llm))                # no new file: only the queue
    assert asyncio.run(cards.run(tg, llm)) == [] and st["chat_queue"] == []
    assert tg.send_message.call_count == 5 and len(st["chat_cards"]) == 5 and len(llm.calls) == 1


def test_chat_second_check_drops_refunds(tmp_path):
    from app import chat_watch
    _export(tmp_path, "2026-12-23", (-5, 1, "а"), (-5, 2, "б"))
    llm = PickLLM([{**FOUND, "ids": [0], "title": "возврат: импульсивная покупка"}, FOUND])
    res = chat_watch.scan(_chat_cfg(tmp_path), MemState(), llm, ["МПП"], today=dt.date(2026, 12, 24))
    assert [c["signal"]["title"] for c in res["cards"]] == ["Просят курс по ВЭД"]


# --- weekly digest of chat signals --------------------------------------------
def _weekly(items=(("a", "Курс устарел"), ("b", "Скидки по офферу")), pending=(), **kw):
    from app.chat_digest import ChatDigest
    from app.chat_watch import ChatCards
    cfg = {**CFG, "telegram": {**CFG["telegram"], "admin_chat_id": 7}, "chat_digest": {
        **CFG["chat_digest"], "enabled": True, "chat_id": -100, "first_issue": "2026-12-31", "moved": {}, **kw}}
    n = FakeNotion()

    def add(i, title, status="raw", link=None):
        n.rows.append({"id": i, "url": f"https://n/{i}", "created_time": "2026-12-24T10:00:00.000Z", "properties": {
            "Сигнал": txt(title, "title"), "Что увидели": txt("Факт"), "Доказательство": txt(link or f"https://t.me/c/5/{i}"),
            "Источник": txt("Рабочий чат «Отдел | Возвраты», 22.12.2026"),
            "Статус": {"type": "select", "select": {"name": status}}}})
    n.rows = []
    n.query = lambda db, **k: list(n.rows)
    for i, t in items:
        add(i, t)
    llm = SimpleNamespace(digest_chat=lambda its: {k: {"n": k, "title": i["title"], "seen": "Факт <1>", "why": "Важно"}
                                                  for k, i in enumerate(its)})
    st, sent = MemState(), []
    st["chat_cards"] = {str(m): {"key": f"-5:{m}", "signal": {
        "title": t, "observation": "Факт", "why": "", "cluster": "МПП", "evidence": f"https://t.me/c/5/{m}",
        "source": "Рабочий чат «Команда», 29.12.2026"}} for m, t in pending}

    async def send(chat, text, **k):
        sent.append((chat, text))
        return SimpleNamespace(message_id=len(sent), link="https://t.me/c/1/9")
    store = SignalStore(n, cfg)
    return SimpleNamespace(d=ChatDigest(cfg, store, st, llm), cards=ChatCards(cfg, store, st), st=st, sent=sent, add=add,
                           bot=SimpleNamespace(send_message=send),
                           at=lambda e, *a: asyncio.run(e.d.tick(e.bot, dt.datetime(*a))),
                           channel=lambda: [t for c, t in sent if c == -100])


def _tap(target, data, chat=7, mid=1):
    q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                        message=SimpleNamespace(chat=SimpleNamespace(id=chat), message_id=mid, reply_text=AsyncMock()))
    asyncio.run(target.on_button(SimpleNamespace(callback_query=q), None))


def test_weekly_preview_then_one_post():
    e = _weekly()
    e.add("old", "Из первого поста", link="https://t.me/c/1234567890/1")
    e.add("rej", "Отклонён", status="rejected")
    e.at(e, 2026, 12, 24, 13, 0)                     # before the first issue
    e.at(e, 2026, 12, 31, 10, 15)
    assert not e.sent
    e.at(e, 2026, 12, 31, 10, 30)
    assert {c for c, _ in e.sent} == {7} and "31.12 после 12:00" in e.sent[-1][1]
    e.at(e, 2026, 12, 31, 11, 45)
    assert not e.channel()
    e.at(e, 2026, 12, 31, 12, 0)
    e.at(e, 2026, 12, 31, 12, 15)
    post, = e.channel()
    assert "Курс устарел" in post and "Факт &lt;1&gt;" in post and "Скидки по офферу" in post
    assert '«Отдел | Возвраты», <a href="https://t.me/c/5/a">22.12</a>' in post and 'href="https://n/a"' in post
    assert "Из первого поста" not in post and "Отклонён" not in post and "Ещё не проверен" not in post
    e.at(e, 2027, 1, 7, 12, 0)                       # nothing new next week
    assert len(e.channel()) == 1 and "не будет" in e.sent[-1][1]


def test_weekly_undecided_cards_go_in_marked_and_only_once():
    e = _weekly(items=[], pending=[(1, "Ждёт решения"), (2, "Не сигнал после предпросмотра"), (3, "Сохранён позже")])
    e.at(e, 2026, 12, 31, 10, 30)
    assert "Ждёт решения (не проверен)" in e.sent[-1][1]
    _tap(e.cards, "cw:drop", mid=2)
    _tap(e.cards, "cw:save", mid=3)
    e.at(e, 2026, 12, 31, 12, 0)
    post, = e.channel()
    assert "Не сигнал после" not in post and post.count("Ещё не проверен человеком") == 1
    assert "Сохранён позже" in post and post.count("Сигнал в базе") == 1
    e.add("x", "Ждёт решения", link="https://t.me/c/5/1")      # saved a week after it came out
    e.at(e, 2027, 1, 7, 10, 30)
    e.at(e, 2027, 1, 7, 12, 0)
    assert len(e.channel()) == 1


def test_weekly_buttons_remove_add_cancel():
    e = _weekly()
    e.at(e, 2026, 12, 31, 10, 30)
    _tap(e.d, "cd:2026-12-31:0", chat=8)             # not the admin
    _tap(e.d, "cd:2026-12-31:0")
    _tap(e.d, "cd:2026-12-31:1")
    _tap(e.d, "cd:2026-12-31:1")
    e.at(e, 2026, 12, 31, 12, 0)
    assert "Скидки" in e.channel()[0] and "Курс устарел" not in e.channel()[0]
    e = _weekly()
    e.at(e, 2026, 12, 31, 10, 30)
    _tap(e.d, "cd:2026-12-31:cancel")
    e.at(e, 2026, 12, 31, 12, 0)
    assert not e.channel()
    e.at(e, 2027, 1, 7, 10, 30)                      # cancelled signals come back next week
    e.at(e, 2027, 1, 7, 12, 0)
    assert "Курс устарел" in e.channel()[0]


def test_weekly_late_mac_and_overflow():
    e = _weekly(max_signals=1)
    e.at(e, 2026, 12, 31, 19, 30)                    # Mac was off all day: preview, then an hour, but not at night
    assert "Не поместилось: 1" in e.sent[-1][1]
    e.at(e, 2026, 12, 31, 20, 45)
    assert not e.channel()
    e.at(e, 2027, 1, 1, 9, 0)
    e.at(e, 2027, 1, 7, 10, 30)
    e.at(e, 2027, 1, 7, 12, 0)
    assert "Курс устарел" in e.channel()[0] and "Скидки" in e.channel()[1]


def test_weekly_model_failure_and_lost_answer():
    import pytest
    from telegram.error import NetworkError, TimedOut
    e = _weekly()
    ok, e.d.llm = e.d.llm, SimpleNamespace(digest_chat=lambda i: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        e.at(e, 2026, 12, 31, 10, 30)
    assert not e.sent and "chat_digest" not in e.st
    e.d.llm = ok
    e.at(e, 2026, 12, 31, 10, 45)
    real, errors, tries = e.bot.send_message, [NetworkError("httpx.ConnectError: x"), TimedOut()], []

    async def flaky(chat, text, **k):
        if chat == -100:
            tries.append(1)
            raise errors.pop(0)
        return await real(chat, text, **k)
    e.bot.send_message = flaky
    with pytest.raises(NetworkError):
        e.at(e, 2026, 12, 31, 12, 0)                 # no connection: surely not sent, tried again
    e.at(e, 2026, 12, 31, 12, 15)                    # no answer: maybe sent, never repeated
    e.at(e, 2026, 12, 31, 12, 30)
    assert len(tries) == 2 and "Проверьте канал" in e.sent[-1][1]


def test_weekly_first_issue_moved_to_wednesday():
    real = CFG["chat_digest"]
    e = _weekly(first_issue=real["first_issue"], moved=real["moved"])
    e.at(e, 2026, 12, 29, 13, 0)
    assert not e.sent
    e.at(e, 2026, 12, 30, 10, 30)
    e.at(e, 2026, 12, 30, 12, 0)
    assert len(e.channel()) == 1 and "30.12" in e.channel()[0]
    e.add("c", "Новый сигнал")
    for d in (dt.datetime(2026, 12, 31, 10, 30), dt.datetime(2026, 12, 31, 12, 0), dt.datetime(2027, 1, 6, 12, 0)):
        asyncio.run(e.d.tick(e.bot, d))
    assert len(e.channel()) == 1                     # no issue on Thursday 31
    e.at(e, 2027, 1, 7, 10, 30)
    e.at(e, 2027, 1, 7, 12, 0)
    assert "Новый сигнал" in e.channel()[1] and "Курс устарел" not in e.channel()[1]
