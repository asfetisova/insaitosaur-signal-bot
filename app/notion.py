"""Thin Notion API client (API version 2025-09-03, data sources)."""
from __future__ import annotations

import time
from typing import Any

import requests

API = "https://api.notion.com/v1"
VERSION = "2025-09-03"


def _dash(uid: str) -> str:
    u = uid.replace("-", "")
    return f"{u[:8]}-{u[8:12]}-{u[12:16]}-{u[16:20]}-{u[20:]}" if len(u) == 32 else uid


class NotionError(RuntimeError):
    pass


class Notion:
    def __init__(self, token: str, session: requests.Session | None = None):
        if not token:
            raise NotionError("Нет NOTION_TOKEN в .env")
        self.s = session or requests.Session()
        self.s.headers.update({
            "Authorization": f"Bearer {token}",
            "Notion-Version": VERSION,
            "Content-Type": "application/json",
        })
        self._ds_cache: dict[str, str] = {}
        self._schema_cache: dict[str, dict] = {}

    # --- transport -------------------------------------------------------
    def _req(self, method: str, path: str, **kw) -> dict:
        for attempt in range(5):
            r = self.s.request(method, API + path, timeout=60, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("Retry-After", 1 + attempt * 2)))
                continue
            if r.status_code >= 400:
                try:
                    msg = r.json().get("message", r.text)
                except ValueError:
                    msg = r.text
                raise NotionError(f"Notion {r.status_code}: {msg}")
            return r.json()
        raise NotionError(f"Notion не отвечает: {method} {path}")

    # --- schema ----------------------------------------------------------
    def data_source(self, database_id: str) -> str:
        """Database id → id of its first data source."""
        if database_id not in self._ds_cache:
            self._ds_cache[database_id] = self._resolve(database_id)
        return self._ds_cache[database_id]

    def _resolve(self, any_id: str) -> str:
        """Accepts a database id, a data source id, or a page that holds exactly
        one database (a «full-page» database copied by link usually is one)."""
        uid = _dash(any_id)
        try:
            db = self._req("GET", f"/databases/{uid}")
            sources = db.get("data_sources") or []
            if sources:
                return sources[0]["id"]
        except NotionError as e:
            if "is a page" not in str(e) and "404" not in str(e) and "400" not in str(e):
                raise
            first_error = e
        else:
            first_error = NotionError(f"У базы {any_id} нет источников данных")
        # maybe it is already a data source id
        try:
            self._req("GET", f"/data_sources/{uid}")
            return uid
        except NotionError:
            pass
        # a page: look for databases among its child blocks
        found, cursor = [], None
        try:
            while True:
                q = f"?page_size=100&start_cursor={cursor}" if cursor else "?page_size=100"
                r = self._req("GET", f"/blocks/{uid}/children{q}")
                for b in r["results"]:
                    if b["type"] == "child_database":
                        found.append((b["id"], b["child_database"].get("title", "")))
                if not r.get("has_more"):
                    break
                cursor = r["next_cursor"]
        except NotionError:
            raise first_error
        if len(found) == 1:
            db = self._req("GET", f"/databases/{found[0][0]}")
            if db.get("data_sources"):
                return db["data_sources"][0]["id"]
        if len(found) > 1:
            names = "; ".join(f"«{t}» {i.replace('-', '')}" for i, t in found)
            raise NotionError(f"На странице {any_id} несколько баз, впишите в config.yaml id нужной: {names}")
        raise NotionError(f"По ссылке {any_id} страница без базы внутри (или база — связанное "
                          "представление другой базы). Откройте исходную базу и возьмите её ссылку.")

    def schema(self, database_id: str) -> dict[str, dict]:
        """Property name → property definition (type, options…)."""
        if database_id not in self._schema_cache:
            ds = self._req("GET", f"/data_sources/{self.data_source(database_id)}")
            self._schema_cache[database_id] = ds["properties"]
        return self._schema_cache[database_id]

    def options(self, database_id: str, prop: str) -> list[str]:
        p = self.schema(database_id).get(prop) or {}
        t = p.get("type")
        if t in ("select", "multi_select", "status"):
            return [o["name"] for o in p[t].get("options", [])]
        return []

    def title_prop(self, database_id: str) -> str:
        for name, p in self.schema(database_id).items():
            if p["type"] == "title":
                return name
        raise NotionError("В базе нет поля-заголовка")

    # --- read ------------------------------------------------------------
    def query(self, database_id: str, filter: dict | None = None,
              sorts: list | None = None, limit: int | None = None) -> list[dict]:
        ds = self.data_source(database_id)
        out, cursor = [], None
        while True:
            body: dict[str, Any] = {"page_size": 100}
            if filter:
                body["filter"] = filter
            if sorts:
                body["sorts"] = sorts
            if cursor:
                body["start_cursor"] = cursor
            r = self._req("POST", f"/data_sources/{ds}/query", json=body)
            out.extend(r["results"])
            if limit and len(out) >= limit:
                return out[:limit]
            if not r.get("has_more"):
                return out
            cursor = r["next_cursor"]

    # --- write -----------------------------------------------------------
    def _props(self, database_id: str, values: dict[str, Any]) -> tuple[dict, list[str]]:
        schema = self.schema(database_id)
        props, skipped = {}, []
        for name, value in values.items():
            if value in (None, "", []):
                continue
            if name not in schema:
                skipped.append(name)
                continue
            built = build_value(schema[name], value)
            if built is None:
                skipped.append(name)
            else:
                props[name] = built
        return props, skipped

    def create(self, database_id: str, values: dict[str, Any]) -> dict:
        """values: {property name: python value}. Unknown properties are skipped
        and reported in the returned dict under '_skipped'."""
        props, skipped = self._props(database_id, values)
        page = self._req("POST", "/pages", json={
            "parent": {"type": "data_source_id", "data_source_id": self.data_source(database_id)},
            "properties": props,
        })
        page["_skipped"] = skipped
        return page

    def update(self, page_id: str, database_id: str, values: dict[str, Any]) -> dict:
        """Change properties of an existing page; same value rules as create()."""
        props, skipped = self._props(database_id, values)
        page = self._req("PATCH", f"/pages/{page_id}", json={"properties": props})
        page["_skipped"] = skipped
        return page

    def users(self) -> list[dict]:
        """People of the workspace: [{id, name, email}]. The integration needs the
        «Read user information» capability; e-mail comes only with the e-mail capability."""
        out, cursor = [], None
        while True:
            q = "?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
            r = self._req("GET", "/users" + q)
            out += [{"id": u["id"], "name": u.get("name") or "",
                     "email": (u.get("person") or {}).get("email") or ""}
                    for u in r["results"] if u.get("type") == "person"]
            if not r.get("has_more"):
                return out
            cursor = r["next_cursor"]


# --- value helpers -------------------------------------------------------
def _rich(text: str) -> list[dict]:
    text = str(text)
    return [{"type": "text", "text": {"content": text[i:i + 1900]}}
            for i in range(0, min(len(text), 1900 * 50), 1900)]


def build_value(prop: dict, value: Any) -> dict | None:
    t = prop["type"]
    if t == "title":
        return {"title": _rich(value)}
    if t == "rich_text":
        return {"rich_text": _rich(value)}
    if t == "url":
        return {"url": str(value)}
    if t == "number":
        return {"number": float(value)}
    if t == "checkbox":
        return {"checkbox": bool(value)}
    if t == "date":
        return {"date": {"start": str(value)}}
    if t in ("select", "status"):
        names = [o["name"] for o in prop[t].get("options", [])]
        match = _match_option(str(value), names)
        if match is None and t == "status":
            return None          # status options cannot be created via API
        return {t: {"name": match or str(value)}}
    if t == "multi_select":
        vals = value if isinstance(value, list) else [value]
        names = [o["name"] for o in prop[t].get("options", [])]
        return {t: [{"name": _match_option(str(v), names) or str(v)} for v in vals]}
    if t == "relation":
        ids = value if isinstance(value, list) else [value]
        return {"relation": [{"id": i} for i in ids]}
    if t == "people":   # value: Notion user id(s)
        ids = value if isinstance(value, list) else [value]
        return {"people": [{"id": i} for i in ids]}
    return None   # formula, created_by… — not writable here


def _match_option(value: str, names: list[str]) -> str | None:
    v = value.strip().lower()
    for n in names:
        if n.lower() == v:
            return n
    return None


def plain(page: dict, prop: str) -> str:
    p = page.get("properties", {}).get(prop)
    if not p:
        return ""
    t = p["type"]
    v = p.get(t)
    if t in ("title", "rich_text"):
        return "".join(x.get("plain_text", "") for x in v or [])
    if t in ("select", "status"):
        return (v or {}).get("name", "")
    if t == "multi_select":
        return ", ".join(x["name"] for x in v or [])
    if t == "date":
        return (v or {}).get("start", "") or ""
    if t in ("url", "email", "phone_number"):
        return v or ""
    if t == "number":
        return "" if v is None else str(v)
    if t == "relation":
        return ",".join(x["id"] for x in v or [])
    if t == "people":
        return ", ".join(x.get("name") or x.get("id", "") for x in v or [])
    if t == "checkbox":
        return "true" if v else ""
    if t == "formula":
        return str((v or {}).get((v or {}).get("type", ""), "") or "")
    return ""


def page_title(page: dict) -> str:
    for p in page.get("properties", {}).values():
        if p["type"] == "title":
            return "".join(x.get("plain_text", "") for x in p["title"])
    return ""
