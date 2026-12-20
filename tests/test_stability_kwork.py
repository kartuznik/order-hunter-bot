"""Kwork API failures and catch-up after downtime, against mocks and a local fake server only."""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from aiohttp import web

sys.path.append(str(Path(__file__).resolve().parents[1]))

import bot.kwork_api as kwork_api
import bot.kwork_imap as kwork_imap
from bot.config import Settings
from bot.database import SeenStorage
from bot.kwork_api import (
    KworkRejected,
    NOTICE_AUTH,
    NOTICE_LAST_MAX_ID,
    TransientBackoff,
    classify_response,
    parse_retry_after,
)
from bot.models import OrderCard

REPO = Path(__file__).resolve().parents[1]
OK_BODY = json.dumps({"success": True, "response": [{"id": 7, "title": "Бот", "price": 5000}]}).encode()


def test_classify_status_codes():
    with pytest.raises(KworkRejected) as caught:
        classify_response(429, "application/json", b"{}", "37")
    assert caught.value.kind == "rate_limit" and caught.value.transient and caught.value.retry_after == 37
    for status, ctype, body in ((500, "text/html", b"<html>oops</html>"), (503, "application/json", b"{}")):
        with pytest.raises(KworkRejected) as caught:
            classify_response(status, ctype, body, None)
        assert caught.value.kind == "server" and caught.value.transient
    with pytest.raises(KworkRejected) as caught:
        classify_response(403, "text/html", b"<html>blocked</html>", None)
    assert caught.value.kind == "html" and caught.value.transient
    with pytest.raises(KworkRejected) as caught:
        classify_response(401, "application/json", b'{"success": false}', None)
    assert caught.value.kind == "auth"
    with pytest.raises(KworkRejected) as caught:
        classify_response(200, "application/json", b'{"success": false, "error_code": 118}', None)
    assert caught.value.kind == "auth"
    with pytest.raises(KworkRejected) as caught:
        classify_response(403, "application/json", b'{"success": false, "error": "Invalid token"}', None)
    assert caught.value.kind == "auth"
    with pytest.raises(KworkRejected) as caught:
        classify_response(200, "application/json", b'{"success": false, "error_code": 999}', None)
    assert caught.value.kind == "api_error" and caught.value.transient
    assert classify_response(200, "application/json", OK_BODY, None)["success"] is True


def test_retry_after_and_exponential_backoff():
    assert parse_retry_after("120") == 120
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0
    assert parse_retry_after("garbage") is None
    clock = [0.0]
    backoff = TransientBackoff(clock=lambda: clock[0])
    assert [backoff.failed() for _ in range(5)] == [120, 240, 480, 900, 900]
    backoff.reset()
    assert backoff.failed(retry_after=600) == 600
    clock[0] = 100
    assert backoff.remaining() == 500
    assert backoff.failed(retry_after=5000) == 900


class Notifier:
    def __init__(self) -> None:
        self.alerts: list[str] = []

    async def send_owner_alert(self, text: str) -> None:
        self.alerts.append(text)


def _tick_settings(monkeypatch, **extra):
    settings = Settings(_env_file=None, KWORK_TOKEN="t", TELEGRAM_BOT_TOKEN="PLACEHOLDER", **extra)
    monkeypatch.setattr(kwork_api, "get_settings", lambda: settings)
    monkeypatch.setattr(kwork_api, "PAGE_PAUSE_SECONDS", 0)
    return settings


async def _accept(cards):
    return {"passed_filter": 0, "sent_notifications": 0, "parked": 0, "reasons": {}}


class FakeKwork:
    """Local HTTP stand-in for the projects endpoint; scripted status codes, then pages of projects."""

    def __init__(self, statuses, pages=None):
        self.statuses = list(statuses)
        self.pages = pages or {}
        self.calls: list[int] = []

    async def handle(self, request: web.Request) -> web.Response:
        page = int(request.query.get("page", "1"))
        self.calls.append(page)
        if self.statuses:
            status, headers, body, ctype = self.statuses.pop(0)
            return web.Response(status=status, headers=headers, body=body, content_type=ctype)
        payload = {"success": True, "response": [{"id": i, "title": f"Бот {i}"} for i in self.pages.get(page, [])]}
        return web.json_response(payload)


async def _with_server(fake: FakeKwork, monkeypatch, scenario):
    app = web.Application()
    app.router.add_post("/projects", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(kwork_api, "API_PROJECTS", f"http://127.0.0.1:{port}/projects")
    try:
        return await scenario()
    finally:
        await runner.cleanup()


def test_kwork_429_and_500_pause_without_token_alert(tmp_path, monkeypatch):
    """«Kwork 429/500»: the local server answers 429 with Retry-After, then an HTML 502, then 200."""
    _tick_settings(monkeypatch)
    storage = SeenStorage(tmp_path / "o.db")
    notifier = Notifier()
    backoff = TransientBackoff()
    fake = FakeKwork(
        [
            (429, {"Retry-After": "300"}, b"{}", "application/json"),
            (502, {}, b"<html>Bad gateway</html>", "text/html"),
        ],
        pages={1: [7]},
    )

    async def scenario():
        results = []
        for _ in range(3):
            results.append(
                await kwork_api._kwork_tick(storage=storage, notifier=notifier, accept_cards=_accept, backoff=backoff)
            )
            if backoff.failures:
                results[-1].metrics = {"remaining": backoff.remaining()}
        return results

    first, second, third = asyncio.run(_with_server(fake, monkeypatch, scenario))
    assert "HTTP 429" in first.auth_error and first.metrics["remaining"] >= 295
    assert "HTTP 502" in second.auth_error and second.metrics["remaining"] >= 235
    assert third.auth_error == "" and third.found == 1 and backoff.failures == 0
    assert notifier.alerts == []
    assert storage.get_notice(NOTICE_AUTH) is None


def test_real_auth_error_still_alerts(tmp_path, monkeypatch):
    _tick_settings(monkeypatch)
    storage = SeenStorage(tmp_path / "o.db")
    notifier = Notifier()
    fake = FakeKwork([(200, {}, b'{"success": false, "error_code": 118}', "application/json")])

    async def scenario():
        return await kwork_api._kwork_tick(
            storage=storage, notifier=notifier, accept_cards=_accept, backoff=TransientBackoff()
        )

    result = asyncio.run(_with_server(fake, monkeypatch, scenario))
    assert result.auth_error == "auth"
    assert notifier.alerts == [kwork_api.TOKEN_STALE]


def test_loop_waits_for_backoff_instead_of_normal_interval(monkeypatch):
    clock = [0.0]
    backoff = TransientBackoff(clock=lambda: clock[0])
    backoff.failed(retry_after=420)
    waits: list[float] = []
    stop = asyncio.Event()

    async def fake_wait_for(awaitable, timeout):
        waits.append(timeout)
        stop.set()
        awaitable.close()
        raise asyncio.TimeoutError

    async def run_once():
        return None

    monkeypatch.setattr(kwork_api.asyncio, "wait_for", fake_wait_for)
    asyncio.run(
        kwork_api.run_kwork_loop(
            stop_event=stop, run_once=run_once, should_pause=lambda: False, backoff=backoff
        )
    )
    assert waits == [420]


def _paged(ids: list[int], size: int = 20) -> dict[int, list[int]]:
    return {index + 1: ids[start:start + size] for index, start in enumerate(range(0, len(ids), size))}


def _catchup(tmp_path, monkeypatch, ids, last_max, *, fail_page=None, max_pages=5):
    _tick_settings(monkeypatch, KWORK_MAX_CATCHUP_PAGES=max_pages)
    tmp_path.mkdir(parents=True, exist_ok=True)
    storage = SeenStorage(tmp_path / "o.db")
    if last_max:
        storage.set_notice(NOTICE_LAST_MAX_ID, str(last_max))
    pages = _paged(ids)
    requested: list[int] = []

    async def fake_fetch(token, page=1):
        requested.append(page)
        if page == fail_page:
            raise KworkRejected("server", status=503)
        return [
            OrderCard("kwork_api", str(i), f"Бот {i}", f"https://kwork.ru/projects/{i}", "", "-")
            for i in pages.get(page, [])
        ]

    accepted: list[str] = []

    async def accept(cards):
        accepted.extend(card.external_id for card in cards)
        return await _accept(cards)

    monkeypatch.setattr(kwork_api, "fetch_kwork_projects", fake_fetch)
    result = asyncio.run(
        kwork_api._kwork_tick(storage=storage, notifier=Notifier(), accept_cards=accept, backoff=TransientBackoff())
    )
    return result, requested, accepted, storage.get_notice(NOTICE_LAST_MAX_ID)


def test_forty_new_projects_between_polls_are_all_read(tmp_path, monkeypatch):
    """«40 новых между опросами»: page 1 holds 20; the bot reads on until it meets project 1000."""
    ids = list(range(1040, 980, -1))
    result, requested, accepted, last_max = _catchup(tmp_path, monkeypatch, ids, 1000)
    assert requested == [1, 2, 3]
    new = {str(i) for i in range(1001, 1041)}
    assert new <= set(accepted)
    assert len(accepted) == len(set(accepted)) == result.found
    assert last_max == "1040"


def test_catchup_respects_page_limit_and_first_run(tmp_path, monkeypatch):
    ids = list(range(1300, 1000, -1))
    _result, requested, accepted, last_max = _catchup(tmp_path, monkeypatch, ids, 1000, max_pages=5)
    assert requested == [1, 2, 3, 4, 5] and len(accepted) == 100 and last_max == "1300"
    _result, requested, _accepted, last_max = _catchup(tmp_path / "first", monkeypatch, ids, 0)
    assert requested == [1] and last_max == "1300"


def test_catchup_failure_keeps_the_gap_open(tmp_path, monkeypatch):
    ids = list(range(1040, 980, -1))
    result, requested, accepted, last_max = _catchup(tmp_path, monkeypatch, ids, 1000, fail_page=2)
    assert requested == [1, 2] and len(accepted) == 20 and result.auth_error == ""
    assert last_max == "1000"


class _SilentImapServer:
    """Accepts TCP connections and never answers, like a mailbox that hangs during the TLS handshake."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.clients: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            self.clients.append(client)

    def close(self) -> None:
        for client in self.clients:
            client.close()
        self.sock.close()


def test_imap_socket_timeout_on_silent_server(monkeypatch):
    server = _SilentImapServer()
    settings = Settings(
        _env_file=None,
        ENABLE_KWORK_IMAP=True,
        IMAP_HOST="127.0.0.1",
        IMAP_PORT=server.port,
        IMAP_USERNAME="u",
        IMAP_APP_PASSWORD="p",
        IMAP_TIMEOUT_SECONDS=1,
    )
    monkeypatch.setattr(kwork_imap, "get_settings", lambda: settings)
    started = time.monotonic()
    try:
        cards, error = asyncio.run(kwork_imap.fetch_kwork_mail())
    finally:
        server.close()
    assert cards == [] and error.startswith("сбой почты")
    assert time.monotonic() - started < 5


def test_imap_hang_does_not_block_kwork_polling(monkeypatch):
    """«IMAP-зависание»: login blocks forever; mail gives up on time while Kwork ticks keep running."""
    settings = Settings(
        _env_file=None,
        ENABLE_KWORK_IMAP=True,
        IMAP_HOST="mail.invalid",
        IMAP_USERNAME="u",
        IMAP_APP_PASSWORD="p",
        IMAP_TIMEOUT_SECONDS=1,
    )
    monkeypatch.setattr(kwork_imap, "get_settings", lambda: settings)
    release = threading.Event()

    class HangingImap:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, *args):
            release.wait(30)

        def logout(self):
            pass

    monkeypatch.setattr(kwork_imap.imaplib, "IMAP4_SSL", HangingImap)

    async def scenario():
        ticks = 0

        async def kwork():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.05)

        task = asyncio.create_task(kwork())
        started = time.monotonic()
        cards, error = await kwork_imap.fetch_kwork_mail()
        elapsed = time.monotonic() - started
        second = await kwork_imap.fetch_kwork_mail()
        task.cancel()
        return cards, error, elapsed, ticks, second

    try:
        cards, error, elapsed, ticks, second = asyncio.run(scenario())
    finally:
        release.set()
    assert cards == [] and "нет ответа" in error
    assert 1.5 <= elapsed < 5
    assert ticks >= 20
    assert second == ([], "сбой почты: предыдущее чтение ещё висит")


def test_process_exit_does_not_wait_for_hung_imap_thread(tmp_path):
    script = tmp_path / "hang.py"
    script.write_text(
        "import asyncio, threading, sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "import bot.kwork_imap as m\n"
        "from bot.config import Settings\n"
        "s = Settings(_env_file=None, ENABLE_KWORK_IMAP=True, IMAP_HOST='x', IMAP_USERNAME='u',"
        " IMAP_APP_PASSWORD='p', IMAP_TIMEOUT_SECONDS=1)\n"
        "m.get_settings = lambda: s\n"
        "class H:\n"
        "    def __init__(self, *a, **k): pass\n"
        "    def login(self, *a): threading.Event().wait(600)\n"
        "    def logout(self): pass\n"
        "m.imaplib.IMAP4_SSL = H\n"
        "print(asyncio.run(m.fetch_kwork_mail()))\n",
        encoding="utf-8",
    )
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=25
    )
    assert result.returncode == 0, result.stderr[-1500:]
    assert "нет ответа" in result.stdout
    assert time.monotonic() - started < 15


def test_imap_off_by_default():
    assert Settings(_env_file=None).ENABLE_KWORK_IMAP is False
    assert Settings(_env_file=None).KWORK_MAX_CATCHUP_PAGES == 5
    assert ssl is not None
