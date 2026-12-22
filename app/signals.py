"""Writing signals into «Сигналы рынка» — shared by the bot and the legal watcher."""
from __future__ import annotations

import datetime as dt
import logging
import re
import time
from dataclasses import dataclass, field

from .notion import Notion, page_title, plain

log = logging.getLogger(__name__)

@dataclass
class Signal:
    title: str = ""
    observation: str = ""
    why: str = ""
    evidence: str = ""          # link (or where to find it)
    source: str = ""            # who/what published + date
    source_type: str = ""
    strength: str = ""
    cluster: str = ""
    niche: str = ""             # niche name, resolved to relation
    limitations: str = ""
    batch: str = ""
    extra_notes: list[str] = field(default_factory=list)
    author: str = ""            # who brought the signal: name as in Notion if known, else Telegram name
    author_handle: str = ""     # Telegram @nick, if any

    def missing(self) -> list[str]:
        """Regulation: what we saw → where (link) → date → why it is demand."""
        need = []
        if not self.observation:
            need.append("что увидели")
        if not self.evidence:
            need.append("ссылка или где найти")
        if not self.why:
            need.append("почему это спрос")
        if not self.cluster:
            need.append("кластер")
        return need

    def card(self) -> str:
        rows = [
            ("Название", self.title), ("Что увидели", self.observation),
            ("Почему это спрос", self.why), ("Доказательство", self.evidence),
            ("Источник", self.source), ("Тип источника", self.source_type),
            ("Сила сигнала", self.strength), ("Кластер", self.cluster),
            ("Ниша", self.niche), ("Ограничения", self.limitations),
        ]
        return "\n".join(f"<b>{k}:</b> {_esc(v)}" for k, v in rows if v)


def short(text: str, n: int = 80) -> str:
    text = " ".join(text.split())
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0]
    return cut.rstrip(",.;:—-") + "…"


URL_RE = re.compile(r"https?://\S+")


def first_url(text: str) -> str:
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(").,;»\"'") if m else ""


# «BOT-0012 Название», «MPP-L-50 Название»: a code in front of the title
CODE_RE = re.compile(r"^[A-ZА-ЯЁ]{2,6}(?:-[A-ZА-ЯЁ0-9]+)+\s+")


def strip_code(title: str) -> str:
    """Title without the leading code; titles that have no code stay as they are."""
    title = title or ""
    return CODE_RE.sub("", title, count=1) or title


_TR = dict(zip("абвгдеёзийклмнопрстуфыэ", "abvgdeeziiklmnoprstufye"))
_TR.update({"ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
            "ю": "iu", "я": "ia", "ъ": "", "ь": ""})


def _name_key(name: str) -> frozenset[str]:
    """«Александра Иванова», «Ivanova Aleksandra», «Alexandra Ivanova (@sasha)» → the same key."""
    s = re.sub(r"\(.*?\)|@\S+", " ", (name or "").lower())
    s = "".join(_TR.get(ch, ch) for ch in s)
    for a, b in (("x", "ks"), ("yu", "iu"), ("ya", "ia"), ("yo", "e"), ("kh", "h"),
                 ("j", "i"), ("y", "i"), ("ii", "i")):
        s = s.replace(a, b)
    return frozenset(re.findall(r"[a-z0-9]+", s))


def same_person(name: str, candidates: list[str]) -> str | None:
    """The candidate that is the same person as `name` (Cyrillic/Latin spelling and word
    order do not matter). A partial match counts only when it is the single one."""
    key = _name_key(name)
    if not key:
        return None
    keys = [(c, _name_key(c)) for c in candidates]
    for c, k in keys:
        if k == key:
            return c
    partial = [c for c, k in keys if len(k) >= 2 and len(key) >= 2 and (k <= key or key <= k)]
    return partial[0] if len(partial) == 1 else None


def _esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SignalStore:
    def __init__(self, notion: Notion, cfg: dict):
        self.n = notion
        self.cfg = cfg
        self.db = cfg["notion"]["signals_db"]
        self.f = cfg["signal_fields"]
        self._niches: tuple[float, dict[str, str]] | None = None
        self._users: tuple[float, list[dict]] | None = None

    # --- reference data --------------------------------------------------
    def clusters(self) -> list[str]:
        return self.n.options(self.db, self.f["cluster"]) or list(self.cfg.get("clusters", {}))

    def source_types(self) -> list[str]:
        return self.n.options(self.db, self.f["source_type"])

    def strengths(self) -> list[str]:
        return self.n.options(self.db, self.f["strength"])

    def niches(self) -> dict[str, str]:
        """Niche title → page id, cached for an hour."""
        if self._niches and time.time() - self._niches[0] < 3600:
            return self._niches[1]
        pages = self.n.query(self.cfg["notion"]["niches_db"])
        m = {page_title(p).strip(): p["id"] for p in pages if page_title(p).strip()}
        self._niches = (time.time(), m)
        return m

    # --- numbering -------------------------------------------------------
    def tech_field(self) -> str | None:
        """Name of the text column that holds the technical index (BOT-0012), or None when
        the base has no such column yet — then the index stays in front of the title."""
        name = self.f.get("tech_id")
        prop = self.n.schema(self.db).get(name) if name else None
        return name if prop and prop.get("type") == "rich_text" else None

    def next_id(self) -> str:
        prefix = self.cfg["signal_defaults"]["id_prefix"]
        # old records keep the index in the title, new ones in the index column: count both
        texts = [page_title(p) for p in self.n.query(self.db, filter={
            "property": self.f["title"], "title": {"starts_with": f"{prefix}-"}})]
        tech = self.tech_field()
        if tech:
            texts += [plain(p, tech).strip() for p in self.n.query(self.db, filter={
                "property": tech, "rich_text": {"starts_with": f"{prefix}-"}})]
        # strict: «BOT-0012 …» only, so other schemes like «SIG-2026-001» are ignored
        nums = [int(m.group(1)) for t in texts
                if (m := re.match(rf"{re.escape(prefix)}-(\d{{4}})(?=\s|$)", t))]
        return f"{prefix}-{(max(nums) if nums else 0) + 1:04d}"

    # --- who brought the signal --------------------------------------------
    def users(self) -> list[dict]:
        """Notion people, cached for an hour."""
        if not self._users or time.time() - self._users[0] > 3600:
            self._users = (time.time(), self.n.users())
        return self._users[1]

    def author_value(self, s: Signal):
        """Value for the «Кто внёс» field in the shape its type needs. None — the field
        cannot be filled (no field, no author, or no such person among Notion users)."""
        name = self.f.get("author")
        prop = self.n.schema(self.db).get(name) if name and s.author else None
        if not prop:
            return None
        t = prop.get("type")
        if t == "rich_text":
            return s.author + (f" ({s.author_handle})" if s.author_handle else "")
        if t in ("select", "multi_select"):
            options = [o["name"] for o in prop[t].get("options", [])]
            return same_person(s.author, options) or s.author
        if t == "people":
            try:
                users = self.users()
            except Exception:      # no «Read user information» capability, network…
                log.exception("не удалось получить пользователей Notion")
                return None
            if "@" in s.author and " " not in s.author:      # e-mail from telegram.authors
                hit = [u["id"] for u in users if u["email"].lower() == s.author.lower()]
                return hit[:1] or None
            who = same_person(s.author, [u["name"] for u in users])
            return [next(u["id"] for u in users if u["name"] == who)] if who else None
        return None

    def exists_with_evidence(self, url: str) -> bool:
        prop = self.n.schema(self.db).get(self.f["evidence"], {})
        kind = "url" if prop.get("type") == "url" else "rich_text"
        return bool(self.n.query(self.db, filter={
            "property": self.f["evidence"], kind: {"contains" if kind == "rich_text" else "equals": url}},
            limit=1))

    # --- save ------------------------------------------------------------
    def save(self, s: Signal) -> dict:
        sid = self.next_id()
        tech = self.tech_field()
        title = s.title or short(s.observation)
        author = self.author_value(s)
        notes = list(s.extra_notes)
        if s.author and author is None:
            # the «Кто внёс» field was not filled: keep the name where it used to be
            who = s.author + (f" ({s.author_handle})" if s.author_handle else "")
            notes.insert(0, f"[Кто внёс] {who}, через бота {dt.date.today():%d.%m.%Y}")
        limitations = "\n".join(x for x in [s.limitations, *notes] if x)
        niche_rel = None
        if s.niche:
            niche_rel = self.niches().get(s.niche.strip())
            if not niche_rel:
                limitations = (limitations + "\n" if limitations else "") + f"[Ниша, не найдена в базе] {s.niche}"
        values = {
            self.f["title"]: title if tech else f"{sid} {title}",
            self.f["observation"]: s.observation,
            self.f["why"]: s.why,
            self.f["evidence"]: s.evidence,
            self.f["source"]: s.source,
            self.f["source_type"]: s.source_type,
            # empty strength hides the record from views filtered by strength
            self.f["strength"]: s.strength or self.cfg["signal_defaults"].get("strength", "weak"),
            self.f["status"]: self.cfg["signal_defaults"]["status"],
            self.f["cluster"]: s.cluster,
            self.f["niche"]: [niche_rel] if niche_rel else None,
            self.f["limitations"]: limitations,
            self.f["date"]: dt.date.today().isoformat(),
            self.f["batch"]: s.batch,
        }
        if tech:
            values[tech] = sid
        if author is not None:
            values[self.f["author"]] = author
        page = self.n.create(self.db, values)
        page["_sid"] = sid
        page["_title"] = title
        # the field exists, but the person was not found among Notion users
        page["_author_missing"] = bool(
            s.author and author is None and self.f.get("author") in self.n.schema(self.db))
        return page

    # --- read for digest -------------------------------------------------
    def since(self, days: int) -> list[dict]:
        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        return self.between(start, None)

    def between(self, start: dt.datetime, end: dt.datetime | None) -> list[dict]:
        """Signals in [start, end), without rejected ones. The period is taken from the
        «Дата» field (when the signal was seen/added); records with an empty «Дата»
        fall back to the Notion creation time. Imports keep their original dates."""
        date_f = self.f["date"]
        by_date = [{"property": date_f, "date": {"on_or_after": start.date().isoformat()}}]
        by_created = [{"property": date_f, "date": {"is_empty": True}},
                      {"timestamp": "created_time", "created_time": {"on_or_after": start.isoformat()}}]
        if end:
            by_date.append({"property": date_f, "date": {"before": end.date().isoformat()}})
            by_created.append({"timestamp": "created_time", "created_time": {"before": end.isoformat()}})
        pages = self.n.query(self.db, filter={"or": [{"and": by_date}, {"and": by_created}]})
        out = []
        for p in pages:
            if plain(p, self.f["status"]).lower() == "rejected":
                continue
            out.append({
                "id": p["id"], "url": p.get("url", ""), "title": page_title(p),
                "observation": plain(p, self.f["observation"]),
                "why": plain(p, self.f["why"]),
                "evidence": plain(p, self.f["evidence"]),
                "source": plain(p, self.f["source"]),
                "cluster": plain(p, self.f["cluster"]),
                "niche_ids": plain(p, self.f["niche"]),
                "strength": plain(p, self.f["strength"]),
                "batch": plain(p, self.f["batch"]),
                "source_type": plain(p, self.f["source_type"]),
            })
        return out
