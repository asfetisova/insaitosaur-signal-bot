from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def load_env(path: Path = ROOT / ".env") -> None:
    """Minimal .env reader: KEY=value lines, no export, # comments."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config(path: Path = ROOT / "config.yaml") -> dict:
    load_env()
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    prof = path.parent / "clusters.yaml"
    cfg["profiles"] = (yaml.safe_load(prof.read_text(encoding="utf-8")) or {}) if prof.exists() else {}
    cfg["secrets"] = {
        "notion": os.environ.get("NOTION_TOKEN", ""),
        "telegram": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "anthropic": os.environ.get("ANTHROPIC_API_KEY", ""),
    }
    return cfg


class State:
    """Small JSON file for things the bot must remember between runs."""

    def __init__(self, path: Path = DATA / "state.json"):
        self.path = path
        self._lock = threading.Lock()      # the bot and the scheduled jobs write from different threads
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        with self._lock:
            self.data[key] = value
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
