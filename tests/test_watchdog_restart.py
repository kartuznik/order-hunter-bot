"""Watchdog restarts: changed code, Telegram requests, one copy only, no restart loops. No real processes."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "watchdog_restart_under_test", Path(__file__).resolve().parent.parent / "scripts" / "watchdog.py"
)
wd = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = wd
_SPEC.loader.exec_module(wd)

NOON = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
STARTED = NOON - timedelta(hours=1)


class RestartSystem:
    """Each bot is a launcher parent plus a child python.exe, as a venv starts it on Windows."""

    def __init__(self, roots: dict[str, Path]) -> None:
        self.roots = roots
        self.next_pid = 5000
        self.processes: list[dict] = []
        self.locks: dict[Path, bool] = {}
        self.stopped_tasks: list[str] = []
        self.killed: list[int] = []
        self.launched: list[str] = []
        self.start_works = True
        self.stop_works = True
        for key in roots:
            self._spawn(key, STARTED)

    def _command(self, key: str) -> str:
        root = self.roots[key]
        tail = "-u -m bot.main" if key == "order" else "-u bot.py"
        return f"\"{root}\\.venv\\Scripts\\python.exe\" {tail}"

    def _spawn(self, key: str, created: datetime) -> None:
        parent, child = self.next_pid, self.next_pid + 1
        self.next_pid += 2
        command = self._command(key)
        self.processes.append({"ProcessId": parent, "ParentProcessId": 1, "CommandLine": command,
                               "ExecutablePath": "", "Created": created.isoformat(), "bot": key})
        self.processes.append({"ProcessId": child, "ParentProcessId": parent, "CommandLine": command,
                               "ExecutablePath": "",
                               "Created": (created + timedelta(seconds=1)).isoformat(), "bot": key})
        self.locks[self.roots[key] / "data" / "bot.lock"] = True

    def pids(self, key: str) -> list[int]:
        return [proc["ProcessId"] for proc in self.processes if proc["bot"] == key]

    def lock_state(self, path):
        return self.locks.get(Path(path))

    def pid_alive(self, pid):
        return any(proc["ProcessId"] == pid for proc in self.processes)

    def python_processes(self):
        return [dict(proc) for proc in self.processes]

    def kill(self, pid):
        return self.kill_tree(pid)

    def kill_tree(self, pid):
        self.killed.append(pid)
        if not self.stop_works:
            return False
        victims = {pid} | {proc["ProcessId"] for proc in self.processes if proc["ParentProcessId"] == pid}
        keys = {proc["bot"] for proc in self.processes if proc["ProcessId"] in victims}
        self.processes = [proc for proc in self.processes if proc["ProcessId"] not in victims]
        for key in keys:
            if not self.pids(key):
                self.locks[self.roots[key] / "data" / "bot.lock"] = False
        return bool(victims)

    def stop_task(self, spec):
        self.stopped_tasks.append(spec.key)

    def sleep(self, seconds):
        pass

    def launch(self, spec):
        self.launched.append(spec.key)
        if self.pids(spec.key):
            raise AssertionError("launch while the bot is still running would make a second copy")
        if self.start_works:
            self._spawn(spec.key, NOON + timedelta(seconds=5))
        return "task"


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def check(self):
        return True

    def send_all(self, texts):
        self.sent.extend(texts)
        return len(texts)


def _touch(path: Path, moment: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("x = 1\n", encoding="utf-8")
    os.utime(path, (moment.timestamp(), moment.timestamp()))


@pytest.fixture
def env(tmp_path):
    roots = {"order": tmp_path / "order", "vacancy": tmp_path / "vacancy"}
    for key, root in roots.items():
        (root / "data").mkdir(parents=True)
        _touch(root / ("bot/main.py" if key == "order" else "bot.py"), STARTED - timedelta(days=1))
    ops = tmp_path / "ops"
    ns = types.SimpleNamespace(roots=roots, ops=ops, state=tmp_path / "state.json",
                               system=RestartSystem(roots), telegram=FakeTelegram(), printed=[])
    args = types.SimpleNamespace(
        order_root=str(roots["order"]), vacancy_root=str(roots["vacancy"]),
        start_order=str(ops / "start-order-hunter.ps1"), start_vacancy=str(ops / "start-vacancy-bot.ps1"),
        order_task="OrderHunter-Bot", vacancy_task="VacancyHunter-Bot",
    )
    ns.specs = wd.build_specs(args)

    def check(now: datetime, *, dry_run: bool = False) -> dict:
        for key, root in roots.items():
            beat = {"pid": ns.system.pids(key)[0] if ns.system.pids(key) else 0, "updated_at": now.isoformat(),
                    "last_kwork_poll_at": now.isoformat(), "kwork_interval_seconds": 300}
            (root / "data" / "heartbeat.json").write_text(json.dumps(beat), encoding="utf-8")
        dog = wd.Watchdog(ns.specs, ns.state, ns.system, ns.telegram, vacancy_root=roots["vacancy"],
                          order_db=roots["order"] / "data" / "order.db", dry_run=dry_run, now=now,
                          out=ns.printed.append)
        return dog.run()

    ns.check = check
    check(NOON - timedelta(minutes=5))
    ns.printed.clear()
    return ns


def _log(ns) -> str:
    return "\n".join(ns.printed)


def test_unchanged_code_is_left_alone(env):
    report = env.check(NOON)
    assert "restart" not in report["bots"]["vacancy"]
    assert env.system.launched == [] and env.system.killed == []


def test_changed_code_restarts_only_that_bot_after_quiet_period(env):
    _touch(env.roots["vacancy"] / "vacancy_hunter" / "core.py", NOON - timedelta(minutes=3))
    old = env.system.pids("vacancy")
    report = env.check(NOON)
    assert report["bots"]["vacancy"]["restart"].startswith("запущен заново через task")
    assert "restart" not in report["bots"]["order"]
    assert env.system.stopped_tasks == ["vacancy"]
    assert env.system.launched == ["vacancy"]
    assert set(env.system.killed) <= set(old) and old[0] in env.system.killed
    assert len(env.system.pids("vacancy")) == 2 and not set(env.system.pids("vacancy")) & set(old)
    log = _log(env)
    assert "vacancy: перезапуск, причина: код обновлён (vacancy_hunter" in log
    assert "перезапуск (код обновлён) выполнен" in log
    notice = json.loads((env.roots["vacancy"] / "data" / "restart_notice.json").read_text(encoding="utf-8"))
    assert notice["reason"] == "код обновлён"


def test_recent_edit_waits_two_quiet_minutes(env):
    _touch(env.roots["order"] / "bot" / "main.py", NOON - timedelta(seconds=50))
    report = env.check(NOON)
    assert "restart" not in report["bots"]["order"]
    assert env.system.launched == []
    assert "жду 2 мин без изменений файлов" in _log(env)
    report = env.check(NOON + timedelta(minutes=5))
    assert report["bots"]["order"]["restart"].startswith("запущен заново")


def test_logs_databases_heartbeat_cache_and_tests_do_not_count(env):
    root = env.roots["vacancy"]
    fresh = NOON - timedelta(minutes=10)
    for name in ("data/heartbeat.json", "data/seen_vacancies.db", "data/logs/bot.out.log",
                 "vacancy_hunter/__pycache__/core.cpython-312.pyc", "tests/test_new.py",
                 "data/notes.py", ".venv/Lib/site.py", "README.md"):
        _touch(root / name, fresh)
    env.check(NOON)
    assert env.system.launched == []


def test_start_scripts_count_as_code(env):
    _touch(env.ops / "hunter-supervisor.ps1", NOON - timedelta(minutes=10))
    report = env.check(NOON)
    assert report["bots"]["order"]["restart"].startswith("запущен заново")
    assert report["bots"]["vacancy"]["restart"].startswith("запущен заново")


def test_parent_and_child_are_one_bot(env):
    spec = next(spec for spec in env.specs if spec.key == "vacancy")
    processes = env.system.python_processes()
    assert len(wd.find_bot_pids(spec, processes)) == 2
    assert wd.bot_started(spec, processes) == STARTED
    _touch(env.roots["vacancy"] / "bot.py", STARTED + timedelta(milliseconds=500))
    env.check(NOON)
    assert env.system.launched == ["vacancy"]


def test_never_launches_second_copy_when_old_one_survives(env):
    env.system.stop_works = False
    _touch(env.roots["vacancy"] / "bot.py", NOON - timedelta(minutes=3))
    report = env.check(NOON)
    assert env.system.launched == []
    assert "не остановился" in report["bots"]["vacancy"]["restart"]
    assert "новый не запускаю" in _log(env)


def test_failed_start_is_not_retried_for_the_same_code(env):
    env.system.start_works = False
    _touch(env.roots["vacancy"] / "bot.py", NOON - timedelta(minutes=3))
    report = env.check(NOON)
    assert "бот не запустился" in report["bots"]["vacancy"]["restart"]
    assert env.system.launched == ["vacancy"]
    assert any("не запустился" in text for text in env.telegram.sent)
    # The usual «bot is down» path may start it again; the code change itself must not trigger restarts.
    env.system.start_works = True
    env.system._spawn("vacancy", STARTED)  # the old build came back (e.g. started by hand)
    env.system.launched.clear()
    env.check(NOON + timedelta(minutes=5))
    env.check(NOON + timedelta(minutes=10))
    assert env.system.launched == []
    log = _log(env)
    assert log.count("Повторно из-за этого изменения не перезапускаю") == 1


def test_newer_edit_after_failed_restart_is_tried_again(env):
    env.system.start_works = False
    _touch(env.roots["vacancy"] / "bot.py", NOON - timedelta(minutes=3))
    env.check(NOON)
    env.system.start_works = True
    env.system._spawn("vacancy", STARTED)
    env.system.launched.clear()
    _touch(env.roots["vacancy"] / "bot.py", NOON + timedelta(minutes=1))
    report = env.check(NOON + timedelta(minutes=5))
    assert report["bots"]["vacancy"]["restart"].startswith("запущен заново")


def _request(env, bot: str, target: str, name: str = "20261220T090000-abcd1234") -> Path:
    folder = env.roots[bot] / "data" / "restart_requests"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    path.write_text(json.dumps({"id": name, "target": target, "via": bot}), encoding="utf-8")
    return path


def test_telegram_request_restarts_target_once(env):
    path = _request(env, "vacancy", "order")
    report = env.check(NOON)
    assert report["bots"]["order"]["restart"].startswith("запущен заново")
    assert env.system.launched == ["order"]
    assert not path.exists()
    done = json.loads(path.with_suffix(".done").read_text(encoding="utf-8"))
    assert done["results"]["order"].startswith("запущен заново") and done["done_at"]
    assert "запрос из Telegram" in _log(env)
    notice = json.loads((env.roots["order"] / "data" / "restart_notice.json").read_text(encoding="utf-8"))
    assert notice["reason"] == "запрос из Telegram"
    env.check(NOON + timedelta(minutes=5))
    assert env.system.launched == ["order"]


def test_both_request_restarts_each_bot_once(env):
    _request(env, "order", "both", "a")
    _request(env, "vacancy", "vacancy", "b")
    env.check(NOON)
    assert sorted(env.system.launched) == ["order", "vacancy"]


def test_bot_may_request_its_own_restart(env):
    _request(env, "vacancy", "vacancy")
    env.check(NOON)
    assert env.system.launched == ["vacancy"]


def test_request_and_code_change_make_one_restart(env):
    _request(env, "order", "vacancy")
    _touch(env.roots["vacancy"] / "bot.py", NOON - timedelta(minutes=3))
    env.check(NOON)
    assert env.system.launched == ["vacancy"]
    notice = json.loads((env.roots["vacancy"] / "data" / "restart_notice.json").read_text(encoding="utf-8"))
    assert notice["reason"] == "запрос из Telegram, код обновлён"


def test_claimed_request_is_never_executed_twice(env):
    path = _request(env, "vacancy", "order")
    taken = path.with_suffix(".taken")
    os.replace(path, taken)  # another watchdog run already claimed it
    env.check(NOON)
    assert env.system.launched == []


def test_dry_run_does_not_claim_requests(env):
    path = _request(env, "vacancy", "order")
    env.check(NOON, dry_run=True)
    assert path.exists() and env.system.launched == []


# --- status file for the «Статус» button ------------------------------------

SHA = "0123456789abcdef0123456789abcdef01234567"


def _status(env, bot: str = "order") -> dict:
    return json.loads((env.roots[bot] / "data" / wd.STATUS_FILE).read_text(encoding="utf-8"))


def _git(root: Path, *, packed: bool = False) -> None:
    git = root / ".git"
    (git / "refs" / "heads" / "feature").mkdir(parents=True, exist_ok=True)
    (git / "HEAD").write_text("ref: refs/heads/feature/x\n", encoding="utf-8")
    if packed:
        (git / "packed-refs").write_text(f"# pack-refs\n{SHA} refs/heads/feature/x\n", encoding="utf-8")
    else:
        (git / "refs" / "heads" / "feature" / "x").write_text(SHA + "\n", encoding="utf-8")


def test_status_file_written_to_both_bots(env):
    env.check(NOON)
    order, vacancy = _status(env, "order"), _status(env, "vacancy")
    assert order == vacancy
    assert order["checked_at"] == NOON.isoformat()
    for key in ("order", "vacancy"):
        info = order["bots"][key]
        assert info["running"] is True and info["status"] == "ok"
        assert info["started_at"] == STARTED.isoformat()
        assert info["commit"] is None and info["last_restart"] is None
        assert info["data_dir"] == str(env.roots[key] / "data")


def test_status_records_code_restart_reason_and_new_start(env):
    _touch(env.roots["vacancy"] / "bot.py", NOON - timedelta(minutes=3))
    env.check(NOON)
    info = _status(env)["bots"]["vacancy"]
    assert info["last_restart"] == {"at": NOON.isoformat(), "reason": "код обновлён"}
    assert info["started_at"] == (NOON + timedelta(seconds=5)).isoformat()
    assert _status(env)["bots"]["order"]["last_restart"] is None


def test_status_records_launch_of_down_bot(env):
    for pid in env.system.pids("order"):
        env.system.kill_tree(pid)
    env.check(NOON)
    assert _status(env)["bots"]["order"]["last_restart"] == {"at": NOON.isoformat(), "reason": "бот не работал"}


def test_status_commit_from_git_files(env):
    _git(env.roots["order"])
    _git(env.roots["vacancy"], packed=True)
    env.check(NOON)
    bots = _status(env)["bots"]
    assert bots["order"]["commit"] == {"hash": SHA[:7], "branch": "feature/x", "note": ""}
    assert bots["vacancy"]["commit"]["hash"] == SHA[:7]


def test_status_commit_flags_code_newer_than_process_and_dirty_tree(env):
    _git(env.roots["order"])
    _git(env.roots["vacancy"])
    _touch(env.roots["order"] / "bot" / "main.py", NOON - timedelta(seconds=30))
    env.system.git_dirty = lambda root: Path(root) == env.roots["vacancy"]
    env.check(NOON)
    bots = _status(env)["bots"]
    assert bots["order"]["commit"]["note"] == "код изменён после запуска, бот работает на прежней версии"
    assert bots["vacancy"]["commit"]["note"] == "есть правки кода вне коммита"


def test_dry_run_writes_no_status(env):
    path = env.roots["order"] / "data" / wd.STATUS_FILE
    path.unlink()
    env.check(NOON, dry_run=True)
    assert not path.exists()


def test_last_restart_seeded_from_old_history(env):
    state = json.loads(env.state.read_text(encoding="utf-8"))
    state.pop("last_restart", None)
    state["restarts"] = [
        {"at": (NOON - timedelta(hours=2)).isoformat(), "bot": "order"},
        {"at": (NOON - timedelta(hours=1)).isoformat(), "bot": "order", "reason": "код обновлён"},
        {"at": (NOON - timedelta(hours=3)).isoformat(), "bot": "vacancy"},
    ]
    env.state.write_text(json.dumps(state), encoding="utf-8")
    env.check(NOON)
    bots = _status(env)["bots"]
    assert bots["order"]["last_restart"]["reason"] == "код обновлён"
    assert bots["vacancy"]["last_restart"]["reason"] == "бот не работал или завис"


def _wrapper(env, bot: str, **data) -> None:
    (env.roots[bot] / "data" / wd.WRAPPER_STATUS).write_text(json.dumps(data), encoding="utf-8")


def test_status_shows_whether_supervisor_is_alive(env):
    alive = env.system.pids("order")[0]
    _wrapper(env, "order", state="running", wrapper_pid=alive)
    _wrapper(env, "vacancy", state="running", wrapper_pid=99999)
    env.check(NOON)
    bots = _status(env)["bots"]
    assert bots["order"]["supervised"] is True
    assert bots["vacancy"]["supervised"] is False
    _wrapper(env, "order", state="stopped", wrapper_pid=alive)
    (env.roots["vacancy"] / "data" / wd.WRAPPER_STATUS).unlink()
    env.check(NOON + timedelta(minutes=5))
    bots = _status(env)["bots"]
    assert bots["order"]["supervised"] is False
    assert bots["vacancy"]["supervised"] is None


def test_supervisor_pid_must_be_powershell(env):
    _wrapper(env, "order", state="running", wrapper_pid=4242)
    env.system.pid_image = lambda pid: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" if pid == 4242 else ""
    env.check(NOON)
    assert _status(env)["bots"]["order"]["supervised"] is True
    env.system.pid_image = lambda pid: r"C:\Program Files\Some\python.exe"
    env.check(NOON + timedelta(minutes=5))
    assert _status(env)["bots"]["order"]["supervised"] is False


def test_cyrillic_root_is_matched(tmp_path):
    root = tmp_path / "Ефим" / "Hunter" / "order-hunter-bot"
    spec = wd.BotSpec(key="order", label="order-hunter", root=root, start_script=None, task_name="",
                      pattern=r"-m\s+bot\.main")
    parent = {"ProcessId": 10, "ParentProcessId": 1, "ExecutablePath": str(root / ".venv" / "Scripts" / "python.exe"),
              "CommandLine": f"\"{root}\\.venv\\Scripts\\python.exe\" -u -m bot.main", "Created": STARTED.isoformat()}
    child = {"ProcessId": 11, "ParentProcessId": 10, "ExecutablePath": r"C:\Python312\python.exe",
             "CommandLine": r'"C:\Python312\python.exe" -u -m bot.main', "Created": STARTED.isoformat()}
    assert wd.find_bot_pids(spec, [parent, child]) == [10, 11]
    assert wd.bot_started(spec, [parent, child]) == STARTED


def test_every_console_call_is_hidden_and_utf8(monkeypatch):
    calls: list[tuple[list[str], dict]] = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return types.SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    system = wd.System()
    spec = wd.BotSpec(key="order", label="o", root=Path("x"), start_script=None, task_name="T", pattern="p")
    system.python_processes()
    system.kill(1)
    system.kill_tree(1)
    system.stop_task(spec)
    system.launch(spec)
    system.git_dirty(Path("x"))
    assert [args[0] for args, _ in calls] == ["powershell.exe", "taskkill.exe", "taskkill.exe", "schtasks.exe",
                                             "schtasks.exe", "git"]
    for _, kwargs in calls:
        assert kwargs["creationflags"] & wd.CREATE_NO_WINDOW
    assert calls[0][0][-1].startswith("[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding")


def test_second_check_is_skipped_while_first_holds_lock(tmp_path):
    first = wd.acquire_run_lock(tmp_path / "watchdog.lock")
    assert first is not None
    assert wd.acquire_run_lock(tmp_path / "watchdog.lock") is None
    first.close()
    again = wd.acquire_run_lock(tmp_path / "watchdog.lock")
    assert again is not None
    again.close()


def test_read_commit_handles_missing_and_detached(tmp_path):
    assert wd.read_commit(tmp_path) is None
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text(SHA, encoding="utf-8")
    assert wd.read_commit(tmp_path) == {"hash": SHA, "branch": None}
