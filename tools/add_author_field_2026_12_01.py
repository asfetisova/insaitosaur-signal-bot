"""One-off: add text field «Автор (Telegram)» to «Сигналы рынка» if it is missing."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import load_config
from app.notion import Notion
cfg = load_config()
n = Notion(cfg["secrets"]["notion"])
db = cfg["notion"]["signals_db"]
name = cfg["signal_fields"]["author"]
if name not in n.schema(db):
    n._req("PATCH", f"/data_sources/{n.data_source(db)}", json={"properties": {name: {"rich_text": {}}}})
    print("добавлено поле:", name)
n._schema_cache.clear()
print(f"{name}: {n.schema(db)[name]['type']}")
