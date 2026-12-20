from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "watchdog_under_test", Path(__file__).resolve().parent.parent / "scripts" / "watchdog.py"
)
wd = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = wd
_SPEC.loader.exec_module(wd)

MSK = timezone(timedelta(hours=3))
NOON = datetime(2026, 12, 20, 12, 0, tzinfo=MSK).astimezone(timezone.utc)
ORDER_PID = 4100
VACANCY_PID = 4200


class FakeSystem:
    def __init__(self, order_root: Path, vacancy_root: Path) -> None:
        self.locks: dict[Path, bool | None] = {
            order_root / "data" / "bot.lock": True,
            vacancy_root / "data" / "bot.lock": True,
        }
        self.alive = {ORDER_PID, VACANCY_PID}
        self.processes = [
            {"ProcessId": ORDER_PID, "ParentProcessId": 1, "CommandLine": f"\"{order_root}\\.venv\\Scripts\\python.exe\" -u -m bot.main", "ExecutablePath": ""},
            {"ProcessId": VACANCY_PID, "ParentProcessId": 1, "CommandLine": f"\"{vacancy_root}\\.venv\\Scripts\\python.exe\" -u bot.py", "ExecutablePath": ""},
        ]
        self.killed: list[int] = []
        self.launched: list[str] = []

    def lock_state(self, path):
        return self.locks.get(Path(path))

    def pid_alive(self, pid):
        return pid in self.alive

    def python_processes(self):
        return list(self.processes)

    def kill(self, pid):
        self.killed.append(pid)
        self.alive.discard(pid)
        return True

    def launch(self, spec):
        self.launched.append(spec.key)
        return "task"


class FakeTelegram:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[str] = []
        self.checks = 0

    def check(self):
        self.checks += 1
        return self.ok

    def send_all(self, texts):
        if not self.ok:
            return 0
        self.sent.extend(texts)
        return len(texts)


@pytest.fixture
def env(tmp_path):
    order_root = tmp_path / "order"
    vacancy_root = tmp_path / "vacancy"
    for root in (order_root, vacancy_root):
        (root / "data").mkdir(parents=True)
    ns = types.SimpleNamespace(
        order_root=order_root,
        vacancy_root=vacancy_root,
        state=tmp_path / "state" / "watchdog.json",
        system=FakeSystem(order_root, vacancy_root),
        telegram=FakeTelegram(),
        printed=[],
    )
    args = types.SimpleNamespace(
        order_root=str(order_root), vacancy_root=str(vacancy_root),
        start_order="start-order.ps1", start_vacancy="start-vacancy.ps1",
        order_task="", vacancy_task="",
    )
    ns.specs = wd.build_specs(args)

    def check(now: datetime, *, dry_run: bool = False) -> dict:
        dog = wd.Watchdog(
            ns.specs, ns.state, ns.system, ns.telegram,
            vacancy_root=vacancy_root, order_db=order_root / "data" / "order_hunter.db",
            dry_run=dry_run, now=now, out=ns.printed.append,
        )
        return dog.run()

    ns.check = check
    heartbeat(ns, NOON)
    return ns


def heartbeat(ns, now: datetime, *, poll_age: timedelta = timedelta(minutes=1), paused: bool = False,
              updated_age: timedelta = timedelta(0), order_pid: int = ORDER_PID) -> None:
    order = {
        "pid": order_pid,
        "updated_at": (now - updated_age).isoformat(),
        "last_kwork_poll_at": (now - poll_age).isoformat() if poll_age is not None else None,
        "kwork_interval_seconds": 300,
        "paused": paused,
        "telegram_ok": True,
    }
    (ns.order_root / "data" / "heartbeat.json").write_text(json.dumps(order), encoding="utf-8")
    vacancy = {"pid": VACANCY_PID, "updated_at": now.isoformat(), "telegram_ok": True}
    (ns.vacancy_root / "data" / "heartbeat.json").write_text(json.dumps(vacancy), encoding="utf-8")


def warm_up(ns, now: datetime) -> None:
    """A previous check five minutes earlier, so the next one is not treated as the first after a PC pause."""
    ns.check(now - timedelta(minutes=5))
    ns.telegram.sent.clear()


def test_running_bots_are_left_alone(env):
    warm_up(env, NOON)
    report = env.check(NOON)
    assert report["bots"]["order"]["status"] == "ok"
    assert report["bots"]["vacancy"]["status"] == "ok"
    assert env.system.launched == [] and env.system.killed == []
    assert not any("⚠️" in text for text in env.telegram.sent)


def test_stopped_bot_is_started_and_alert_is_not_repeated(env):
    warm_up(env, NOON)
    env.system.locks[env.order_root / "data" / "bot.lock"] = False
    env.check(NOON)
    env.check(NOON + timedelta(minutes=5))
    env.check(NOON + timedelta(minutes=10))
    assert env.system.launched == ["order", "order", "order"]
    alerts = [text for text in env.telegram.sent if "order-hunter не работал" in text]
    assert len(alerts) == 1


def test_recovery_message_is_sent_once(env):
    warm_up(env, NOON)
    lock = env.order_root / "data" / "bot.lock"
    env.system.locks[lock] = False
    env.check(NOON)
    env.system.locks[lock] = True
    heartbeat(env, NOON + timedelta(minutes=5))
    env.check(NOON + timedelta(minutes=5))
    heartbeat(env, NOON + timedelta(minutes=10))
    env.check(NOON + timedelta(minutes=10))
    recovered = [text for text in env.telegram.sent if "снова работает" in text]
    assert len(recovered) == 1
    assert "order-hunter" in recovered[0]
    assert json.loads(env.state.read_text(encoding="utf-8"))["incidents"] == {}


def test_hung_order_bot_is_killed_and_started(env):
    warm_up(env, NOON)
    heartbeat(env, NOON, poll_age=timedelta(minutes=16))
    report = env.check(NOON)
    assert report["bots"]["order"]["status"] == "hung"
    assert env.system.killed == [ORDER_PID]
    assert env.system.launched == ["order"]
    assert any("завис" in text and "нет опросов Kwork 16 мин" in text for text in env.telegram.sent)
    heartbeat(env, NOON + timedelta(minutes=5), poll_age=timedelta(minutes=21))
    env.system.alive.add(ORDER_PID)
    env.check(NOON + timedelta(minutes=5))
    assert sum("завис" in text for text in env.telegram.sent) == 1


def test_paused_bot_is_not_hung_and_stale_heartbeat_is(env):
    warm_up(env, NOON)
    heartbeat(env, NOON, poll_age=timedelta(hours=2), paused=True)
    assert env.check(NOON)["bots"]["order"]["status"] == "ok"
    heartbeat(env, NOON, paused=True, updated_age=timedelta(minutes=20))
    assert env.check(NOON + timedelta(minutes=1))["bots"]["order"]["status"] == "hung"


def test_kill_needs_matching_command_line(env):
    warm_up(env, NOON)
    env.system.processes[0]["CommandLine"] = "python.exe -u some_other_tool.py"
    heartbeat(env, NOON, poll_age=timedelta(minutes=30))
    report = env.check(NOON)
    assert report["bots"]["order"]["status"] == "hung_unverified"
    assert env.system.killed == [] and env.system.launched == []
    assert any("проверьте вручную" in text for text in env.telegram.sent)


def test_vacancy_bot_from_another_folder_is_not_killed(env, tmp_path):
    warm_up(env, NOON)
    env.system.processes[1]["CommandLine"] = f"\"{tmp_path}\\elsewhere\\python.exe\" -u bot.py"
    (env.vacancy_root / "data" / "heartbeat.json").write_text(
        json.dumps({"pid": VACANCY_PID, "updated_at": (NOON - timedelta(minutes=30)).isoformat()}), encoding="utf-8"
    )
    report = env.check(NOON)
    assert report["bots"]["vacancy"]["status"] == "hung_unverified"
    assert env.system.killed == []


def test_poll_never_happened_counts_from_first_sight(env):
    warm_up(env, NOON)
    heartbeat(env, NOON, poll_age=None)
    assert env.check(NOON)["bots"]["order"]["status"] == "ok"
    heartbeat(env, NOON + timedelta(minutes=16), poll_age=None)
    assert env.check(NOON + timedelta(minutes=16))["bots"]["order"]["status"] == "hung"


def test_broken_database_is_reported_and_not_restarted(env):
    warm_up(env, NOON)
    env.system.locks[env.order_root / "data" / "bot.lock"] = False
    (env.order_root / "data" / "wrapper_status.json").write_text(
        json.dumps({"state": "stopped", "exit_code": 4, "wrapper_pid": 1}), encoding="utf-8"
    )
    env.check(NOON)
    env.check(NOON + timedelta(minutes=5))
    assert env.system.launched == []
    assert sum("база" in text or "базы" in text for text in env.telegram.sent) == 1


def test_wrapper_in_backoff_is_not_duplicated(env):
    warm_up(env, NOON)
    env.system.locks[env.order_root / "data" / "bot.lock"] = False
    env.system.alive.add(777)
    (env.order_root / "data" / "wrapper_status.json").write_text(
        json.dumps({"state": "backoff", "exit_code": 1, "wrapper_pid": 777}), encoding="utf-8"
    )
    report = env.check(NOON)
    assert report["bots"]["order"]["action"] == "wait for wrapper"
    assert env.system.launched == []


def test_manual_stop_marker_is_respected(env):
    warm_up(env, NOON)
    env.system.locks[env.order_root / "data" / "bot.lock"] = False
    (env.order_root / "data" / "watchdog-skip").write_text("stopped", encoding="utf-8")
    assert env.check(NOON)["bots"]["order"]["status"] == "skipped"
    assert env.system.launched == []


def test_first_check_after_pc_pause_only_observes(env):
    env.check(NOON - timedelta(hours=10))
    env.system.locks[env.order_root / "data" / "bot.lock"] = False
    report = env.check(NOON)
    assert report["after_pause"] is True
    assert env.system.launched == []
    env.check(NOON + timedelta(minutes=5))
    assert env.system.launched == ["order"]


def test_fallback_to_process_list_without_lock_file(env):
    warm_up(env, NOON)
    env.system.locks = {}
    assert env.check(NOON)["bots"]["order"]["status"] == "ok"
    env.system.processes = []
    env.check(NOON + timedelta(minutes=5))
    assert env.system.launched == ["order", "vacancy"]


def test_telegram_down_queues_and_delivers_later(env):
    warm_up(env, NOON)
    env.telegram.ok = False
    env.system.locks[env.order_root / "data" / "bot.lock"] = False
    env.check(NOON)
    env.check(NOON + timedelta(minutes=5))
    state = json.loads(env.state.read_text(encoding="utf-8"))
    assert len([p for p in state["pending"] if "не работал" in p["text"]]) == 1
    assert env.telegram.sent == []
    env.telegram.ok = True
    env.system.locks[env.order_root / "data" / "bot.lock"] = True
    heartbeat(env, NOON + timedelta(minutes=30))
    report = env.check(NOON + timedelta(minutes=30))
    assert any("не работал" in text for text in env.telegram.sent)
    assert any("снова работает" in text for text in env.telegram.sent)
    assert any("Telegram был недоступен" in text for text in env.telegram.sent)
    assert report["delivered"] == len(env.telegram.sent)
    assert json.loads(env.state.read_text(encoding="utf-8"))["pending"] == []


def make_databases(env, now: datetime) -> None:
    order = sqlite3.connect(env.order_root / "data" / "order_hunter.db")
    order.execute("CREATE TABLE order_runs (source TEXT PRIMARY KEY, started_at TEXT, found INT, passed INT, new_sent INT, parked INT, auth_error TEXT, reasons_json TEXT)")
    order.execute("INSERT INTO order_runs VALUES ('kwork', ?, 12, 3, 1, 0, '', '{}')", (now.isoformat(),))
    order.execute("CREATE TABLE seen_orders (id INTEGER PRIMARY KEY, source TEXT, external_id TEXT, title TEXT, link TEXT, price TEXT, created_at TEXT)")
    for hours in (1, 5, 30):
        order.execute("INSERT INTO seen_orders (source, external_id, title, link, created_at) VALUES ('kwork', ?, 't', 'l', ?)",
                      (str(hours), (now - timedelta(hours=hours)).isoformat()))
    order.commit()
    order.close()
    vacancy = sqlite3.connect(env.vacancy_root / "data" / "seen_vacancies.db")
    vacancy.execute("CREATE TABLE runs (run_id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, collected_total INT, collected_by_source TEXT, passed INT, filtered INT, new_count INT, duplicates_count INT, digest_file TEXT)")
    vacancy.execute("INSERT INTO runs (started_at, collected_total, collected_by_source, new_count) VALUES (?, 0, ?, 0)",
                    ((now - timedelta(hours=6)).isoformat(), json.dumps({"hh": 0, "telegram": 0})))
    vacancy.execute("INSERT INTO runs (started_at, collected_total, collected_by_source, new_count) VALUES (?, 306, ?, 4)",
                    ((now - timedelta(hours=2)).isoformat(), json.dumps({"hh": 0, "telegram": 252, "habr": 54})))
    vacancy.commit()
    vacancy.close()
    (env.vacancy_root / "data" / "search_last.json").write_text(json.dumps({
        "status": "partial", "finished_at": (now - timedelta(hours=2)).isoformat(),
        "sources": {"hh": {"status": "error"}, "telegram": {"status": "ok"}},
    }), encoding="utf-8")


def test_daily_summary_once_per_day_after_nine_msk(env):
    morning = datetime(2026, 12, 20, 8, 50, tzinfo=MSK).astimezone(timezone.utc)
    heartbeat(env, morning)
    make_databases(env, morning)
    warm_up(env, morning)
    env.check(morning)
    assert not any("Сводка" in text for text in env.telegram.sent)
    after_nine = morning + timedelta(minutes=15)
    heartbeat(env, after_nine)
    env.check(after_nine)
    env.check(after_nine + timedelta(minutes=5))
    summaries = [text for text in env.telegram.sent if "Сводка" in text]
    assert len(summaries) == 1
    text = summaries[0]
    assert "отправлено заказов за 24 ч: 2" in text
    assert "найдено 12, прошло 3, отправлено 1" in text
    assert "прогонов поиска за 24 ч: 2, новых вакансий: 4, прогонов с 0 собранных: 1" in text
    assert "источники с ошибкой: hh" in text
    assert "Telegram: доступен" in text
    next_day = after_nine + timedelta(days=1)
    heartbeat(env, next_day)
    env.check(next_day - timedelta(minutes=5))
    env.check(next_day)
    assert len([t for t in env.telegram.sent if "Сводка" in t]) == 2


def test_summary_reads_databases_read_only(env):
    make_databases(env, NOON)
    db = env.order_root / "data" / "order_hunter.db"
    before = db.stat().st_mtime_ns
    warm_up(env, NOON)
    env.state.write_text(json.dumps({**json.loads(env.state.read_text(encoding="utf-8")), "summary_date": ""}), encoding="utf-8")
    env.check(NOON)
    assert db.stat().st_mtime_ns == before
    assert not (env.order_root / "data" / "order_hunter.db-journal").exists()


def test_dry_run_changes_nothing(env):
    warm_up(env, NOON)
    saved = env.state.read_text(encoding="utf-8")
    env.system.locks[env.order_root / "data" / "bot.lock"] = False
    report = env.check(NOON, dry_run=True)
    assert report["bots"]["order"]["action"] == "dry-run"
    assert env.system.launched == []
    assert env.telegram.sent == []
    assert env.state.read_text(encoding="utf-8") == saved
    assert any(line.startswith("[dry-run message]") for line in env.printed)


def test_real_lock_check_matches_msvcrt_locks(tmp_path):
    msvcrt = pytest.importorskip("msvcrt")
    lock = tmp_path / "bot.lock"
    system = wd.System()
    assert system.lock_state(lock) is None
    with open(lock, "a+", encoding="utf-8") as holder:
        holder.seek(0)
        msvcrt.locking(holder.fileno(), msvcrt.LK_NBLCK, 1)
        assert system.lock_state(lock) is True
        holder.seek(0)
        msvcrt.locking(holder.fileno(), msvcrt.LK_UNLCK, 1)
    assert system.lock_state(lock) is False


def test_telegram_client_uses_aiogram_and_counts_partial_delivery(monkeypatch):
    calls: list[tuple] = []

    class FakeSession:
        async def close(self):
            calls.append(("close",))

    class FakeBot:
        def __init__(self, token):
            self.session = FakeSession()

        async def get_me(self):
            raise OSError("network down")

        async def send_message(self, chat_id, text):
            if text == "second":
                raise OSError("network down")
            calls.append(("send", chat_id, text))

    monkeypatch.setitem(sys.modules, "aiogram", types.SimpleNamespace(Bot=FakeBot))
    client = wd.Telegram("123:abc", [1, 2], timeout=1)
    assert client.check() is False
    assert client.send_all(["first", "second", "third"]) == 1
    assert ("send", 1, "first") in calls and ("send", 2, "first") in calls
    assert not any(call[-1] == "third" for call in calls if call[0] == "send")
    assert wd.Telegram("", [1]).check() is False
