"""Telegram sending with patience: longer timeouts and a few retries."""
from __future__ import annotations

import asyncio
import logging

from telegram.error import ChatMigrated, NetworkError, RetryAfter, TimedOut
from telegram.request import HTTPXRequest

log = logging.getLogger(__name__)


def request() -> HTTPXRequest:
    return HTTPXRequest(connect_timeout=20, read_timeout=60, write_timeout=60, pool_timeout=20)


def _remember_migration(old, new) -> None:
    """A group became a supergroup: swap its id in config.yaml so it sticks."""
    from pathlib import Path
    cfg = Path(__file__).resolve().parent.parent / "config.yaml"
    try:
        text = cfg.read_text(encoding="utf-8")
        if str(old) in text:
            cfg.write_text(text.replace(str(old), str(new)), encoding="utf-8")
            log.warning("chat %s migrated to %s, config.yaml updated", old, new)
    except OSError:
        log.exception("could not update config.yaml after chat migration")


async def send(bot, chat, text: str, **kw):
    try:
        return await _retry(lambda: bot.send_message(chat, text, **kw))
    except ChatMigrated as e:
        new = e.new_chat_id
    _remember_migration(chat, new)
    return await _retry(lambda: bot.send_message(new, text, **kw))


async def send_photo(bot, chat, path, caption: str = "", **kw):
    def call(target):
        with open(path, "rb") as f:
            data = f.read()
        return bot.send_photo(target, data, caption=caption or None, **kw)
    try:
        return await _retry(lambda: call(chat))
    except ChatMigrated as e:
        new = e.new_chat_id
    _remember_migration(chat, new)
    return await _retry(lambda: call(new))


async def _retry(make_call):
    for attempt in range(4):
        try:
            return await make_call()
        except RetryAfter as e:
            await asyncio.sleep(float(getattr(e, "retry_after", 5)) + 1)
        except (TimedOut, NetworkError) as e:
            if attempt == 3:
                raise
            log.warning("telegram send failed (%s), retry %s", e.__class__.__name__, attempt + 1)
            await asyncio.sleep(3 * (attempt + 1))
