"""One-off: clean up two fields added by mistake on 01.12.2026 and add «Технический индекс».
Deletes ONLY «Rejected (1)» (checkbox, copy of Rejected) and «Person» (people), both created by mistake."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import load_config
from app.notion import Notion

cfg = load_config()
n = Notion(cfg["secrets"]["notion"])
db = cfg["notion"]["signals_db"]
ds = n.data_source(db)
schema = n.schema(db)
patch = {}
for name, typ in (("Rejected (1)", "checkbox"), ("Person", "people")):
    if name in schema and schema[name]["type"] == typ:
        patch[name] = None
        print("удаляю лишнее поле:", name)
if "Технический индекс" not in schema:
    patch["Технический индекс"] = {"rich_text": {}}
    print("добавляю поле: Технический индекс (текст)")
if patch:
    n._req("PATCH", f"/data_sources/{ds}", json={"properties": patch})
n._schema_cache.clear()
after = n.schema(db)
print("Теперь полей:", len(after))
for k in ("Технический индекс", "Кто внёс", "Rejected", "Метка партии", "Rejected (1)", "Person"):
    print(f"  {k}: {after[k]['type'] if k in after else 'нет'}")
