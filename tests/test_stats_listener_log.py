from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot import stats_listener
from bot.config import Settings

CONNECTED = "Telegram polling connected"


class _Session:
    async def close(self) -> None:
        return None


def _fake_bot(script: list, stop: asyncio.Event):
    class FakeBot:
        def __init__(self, token: str) -> None:
            self.session = _Session()

        async def get_updates(self, **_kwargs):
            step = script.pop(0)
            if not script:
                stop.set()
            if isinstance(step, Exception):
                raise step
            return step

    return FakeBot


def test_connection_is_logged_once_and_again_after_recovery(monkeypatch, caplog):
    async def scenario() -> None:
        stop = asyncio.Event()
        script = [[], [], OSError("network down"), []]
        monkeypatch.setattr(stats_listener, "Bot", _fake_bot(script, stop))
        monkeypatch.setattr(stats_listener, "POLL_BACKOFF_FIRST", 0)
        settings = Settings(_env_file=None, KWORK_TOKEN="t", TELEGRAM_BOT_TOKEN="1:test")
        await stats_listener.run_stats_listener(settings=settings, storage=None, commands=None, stop_event=stop)

    with caplog.at_level(logging.INFO, logger="order_hunter.stats_listener"):
        asyncio.run(scenario())
    messages = [record.getMessage() for record in caplog.records]
    assert sum(CONNECTED in message for message in messages) == 2
    assert any("polling error: OSError" in message for message in messages)
