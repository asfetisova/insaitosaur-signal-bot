"""Which Notion token the bot uses and whether it may read users."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import load_config
from app.notion import Notion, NotionError
n = Notion(load_config()["secrets"]["notion"])
me = n._req("GET", "/users/me")
kind = me.get("type")
if kind == "bot":
    owner = (me.get("bot") or {}).get("owner", {})
    print(f"Токен: интеграция «{me.get('name')}», владелец: {owner.get('type')}"
          + (f" ({owner.get('user', {}).get('name', '')})" if owner.get("type") == "user" else ""))
else:
    print(f"Токен: личный (Personal access token) пользователя {me.get('name')}")
try:
    r = n._req("GET", "/users?page_size=5")
    print("Читать пользователей: можно,", len(r.get("results", [])), "в первой выдаче")
except NotionError as e:
    print("Читать пользователей: нельзя —", e)
