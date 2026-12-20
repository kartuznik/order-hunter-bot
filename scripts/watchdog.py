"""One watchdog check of both hunters; a scheduler task runs it every few minutes.

All machine-specific paths and task names arrive as arguments, so nothing local lives in the repository.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None

MSK = timezone(timedelta(hours=3))
HEARTBEAT_STALE = timedelta(minutes=15)
POLL_STALE_FACTOR = 3
ORPHAN_HEARTBEAT_LIMIT = timedelta(minutes=20)
GAP_AFTER_PAUSE = timedelta(minutes=15)
TELEGRAM_OUTAGE_REPORT = timedelta(minutes=15)
SUMMARY_HOUR_MSK = 9
PENDING_LIMIT = 50
HISTORY_KEEP = timedelta(days=3)
EXIT_BROKEN_DB = 4
COMMAND_TIMEOUT = 45


@dataclass(frozen=True)
class BotSpec:
    key: str
    label: str
    root: Path
    start_script: Path | None
    task_name: str
    pattern: str
    exclude: str = ""

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def lock_file(self) -> Path:
        return self.data / "bot.lock"


@dataclass
class Observation:
    status: str  # ok | down | hung | hung_unverified | broken_db | skipped
    detail: str = ""
    pid: int | None = None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def msk(moment: datetime) -> str:
    return moment.astimezone(MSK).strftime("%d.%m %H:%M")


def minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, path)


class System:
    """Real OS operations; tests replace this object."""

    def lock_state(self, path: Path) -> bool | None:
        """True: held by a running process; False: free; None: no lock file yet."""
        if not path.exists():
            return None
        try:
            handle = open(path, "a+", encoding="utf-8")
        except OSError:
            return None
        with handle:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            return False

    def pid_alive(self, pid: int) -> bool:
        if not pid or pid <= 0:
            return False
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    def python_processes(self) -> list[dict]:
        command = (
            "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | "
            "Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
        )
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=COMMAND_TIMEOUT,
        )
        text = result.stdout.strip()
        if not text:
            return []
        data = json.loads(text)
        return data if isinstance(data, list) else [data]

    def kill(self, pid: int) -> bool:
        result = subprocess.run(
            ["taskkill.exe", "/F", "/PID", str(int(pid))],
            capture_output=True,
            timeout=COMMAND_TIMEOUT,
        )
        return result.returncode == 0

    def launch(self, spec: BotSpec) -> str:
        if spec.task_name:
            result = subprocess.run(
                ["schtasks.exe", "/Run", "/TN", spec.task_name],
                capture_output=True,
                timeout=COMMAND_TIMEOUT,
            )
            if result.returncode == 0:
                return "task"
        if spec.start_script is None:
            raise RuntimeError("no start script")
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        args = [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden", "-File", str(spec.start_script),
        ]
        try:
            subprocess.Popen(args, creationflags=flags | 0x01000000, close_fds=True)  # + BREAKAWAY_FROM_JOB
        except OSError:
            subprocess.Popen(args, creationflags=flags, close_fds=True)
        return "script"


class Telegram:
    """Owner notifications through aiogram; the token is never printed."""

    def __init__(self, token: str, chat_ids: list[int], timeout: float = 20.0) -> None:
        self._token = token
        self.chat_ids = chat_ids
        self.timeout = timeout

    def _run(self, work: Callable) -> Any:
        async def runner():
            from aiogram import Bot

            bot = Bot(token=self._token)
            try:
                return await work(bot)
            finally:
                await bot.session.close()

        return asyncio.run(runner())

    def check(self) -> bool:
        if not self._token:
            return False

        async def work(bot):
            await asyncio.wait_for(bot.get_me(), self.timeout)
            return True

        try:
            return bool(self._run(work))
        except Exception:
            return False

    def send_all(self, texts: list[str]) -> int:
        """Sends in order and returns how many leading messages were delivered to every chat."""
        if not texts or not self.chat_ids:
            return 0

        sent = 0

        async def counting(bot):
            nonlocal sent
            for text in texts:
                for chat_id in self.chat_ids:
                    await asyncio.wait_for(bot.send_message(chat_id, text), self.timeout)
                sent += 1
            return sent

        try:
            self._run(counting)
        except Exception:
            pass
        return sent


def find_bot_pids(spec: BotSpec, processes: list[dict]) -> list[int]:
    return [int(proc["ProcessId"]) for proc in processes if _belongs(spec, proc, processes)]


def _belongs(spec: BotSpec, proc: dict, processes: list[dict]) -> bool:
    command = str(proc.get("CommandLine") or "")
    if spec.exclude and re.search(spec.exclude, command):
        return False
    if not re.search(spec.pattern, command):
        return False
    root = str(spec.root).lower()
    if _mentions_root(proc, root):
        return True
    parent_id = proc.get("ParentProcessId")
    for parent in processes:
        if parent.get("ProcessId") == parent_id:
            parent_command = str(parent.get("CommandLine") or "")
            return _mentions_root(parent, root) and bool(re.search(spec.pattern, parent_command))
    return False


def _mentions_root(proc: dict, root: str) -> bool:
    exe = str(proc.get("ExecutablePath") or "").lower()
    command = str(proc.get("CommandLine") or "").lower()
    return exe.startswith(root) or root in command


class Watchdog:
    def __init__(
        self,
        bots: list[BotSpec],
        state_path: Path,
        system: System,
        telegram: Telegram,
        *,
        vacancy_root: Path,
        order_db: Path,
        dry_run: bool = False,
        now: datetime | None = None,
        out: Callable[[str], None] = print,
    ) -> None:
        self.bots = bots
        self.state_path = state_path
        self.system = system
        self.telegram = telegram
        self.vacancy_root = vacancy_root
        self.order_db = order_db
        self.dry_run = dry_run
        self.now = now or utc_now()
        self.out = out
        self.state = self._load_state()
        self._processes: list[dict] | None = None

    def _load_state(self) -> dict:
        state = read_json(self.state_path) or {}
        state.setdefault("incidents", {})
        state.setdefault("pending", [])
        state.setdefault("restarts", [])
        state.setdefault("telegram", {})
        state.setdefault("telegram_failures", [])
        state.setdefault("checks", [])
        state.setdefault("orphan_since", {})
        state.setdefault("poll_null_since", {})
        return state

    def processes(self) -> list[dict]:
        if self._processes is None:
            try:
                self._processes = self.system.python_processes()
            except Exception as exc:
                self.out(f"process list failed: {type(exc).__name__}")
                self._processes = []
        return self._processes

    def queue(self, text: str) -> None:
        pending = self.state["pending"]
        pending.append({"text": text, "queued_at": self.now.isoformat()})
        del pending[:-PENDING_LIMIT]

    # --- one check -------------------------------------------------------

    def run(self) -> dict:
        previous = parse_ts(self.state.get("last_check_at"))
        after_pause = previous is None or self.now - previous > GAP_AFTER_PAUSE
        telegram_ok = self.telegram.check()
        self._track_telegram(telegram_ok)
        report: dict[str, Any] = {"telegram_ok": telegram_ok, "after_pause": after_pause, "bots": {}}
        for spec in self.bots:
            observation = self.inspect(spec)
            action = self.act(spec, observation, after_pause)
            report["bots"][spec.key] = {"status": observation.status, "detail": observation.detail, "action": action}
            self.out(f"{spec.key}: {observation.status} {observation.detail} -> {action}".rstrip())
        self._maybe_summary(report)
        report["delivered"] = self._deliver(telegram_ok)
        self.state["last_check_at"] = self.now.isoformat()
        self._prune()
        if not self.dry_run:
            write_json_atomic(self.state_path, self.state)
        return report

    def inspect(self, spec: BotSpec) -> Observation:
        if (spec.data / "watchdog-skip").exists():
            return Observation("skipped", "остановлен вручную")
        lock = self.system.lock_state(spec.lock_file)
        if lock is None:
            running = bool(find_bot_pids(spec, self.processes()))
        else:
            running = lock
        if not running:
            self.state["orphan_since"].pop(spec.key, None)
            wrapper = read_json(spec.data / "wrapper_status.json") or {}
            if wrapper.get("state") == "stopped" and wrapper.get("exit_code") == EXIT_BROKEN_DB:
                return Observation("broken_db", "файл базы пустой или повреждён")
            if wrapper.get("state") == "backoff" and self.system.pid_alive(int(wrapper.get("wrapper_pid") or 0)):
                return Observation("down", "обёртка ждёт перед перезапуском", None)
            return Observation("down")
        heartbeat = read_json(spec.data / "heartbeat.json")
        if heartbeat is None:
            return Observation("ok", "нет heartbeat")
        pid = int(heartbeat.get("pid") or 0)
        if not self.system.pid_alive(pid):
            # A fresh process may not have written its first heartbeat yet.
            since = parse_ts(self.state["orphan_since"].setdefault(spec.key, self.now.isoformat())) or self.now
            if self.now - since > ORPHAN_HEARTBEAT_LIMIT:
                return Observation("hung_unverified", f"heartbeat {minutes(self.now - since)} мин от завершённого процесса")
            return Observation("ok", "ждёт первый heartbeat")
        self.state["orphan_since"].pop(spec.key, None)
        reason = self._hang_reason(spec, heartbeat, pid)
        if not reason:
            return Observation("ok", "", pid)
        if pid in find_bot_pids(spec, self.processes()):
            return Observation("hung", reason, pid)
        return Observation("hung_unverified", reason + "; pid не совпал с процессом бота", pid)

    def _hang_reason(self, spec: BotSpec, heartbeat: dict, pid: int) -> str:
        updated = parse_ts(heartbeat.get("updated_at"))
        if updated is None or self.now - updated > HEARTBEAT_STALE:
            age = "нет времени" if updated is None else f"{minutes(self.now - updated)} мин"
            return f"heartbeat не обновлялся ({age})"
        if spec.key != "order" or heartbeat.get("paused"):
            self.state["poll_null_since"].pop(spec.key, None)
            return ""
        interval = int(heartbeat.get("kwork_interval_seconds") or 0)
        if interval <= 0:
            return ""
        limit = timedelta(seconds=interval * POLL_STALE_FACTOR)
        last_poll = parse_ts(heartbeat.get("last_kwork_poll_at"))
        if last_poll is None:
            key = f"{spec.key}:{pid}"
            nulls = self.state["poll_null_since"]
            since = parse_ts(nulls.setdefault(key, self.now.isoformat())) or self.now
            for stale in [k for k in nulls if k.startswith(f"{spec.key}:") and k != key]:
                nulls.pop(stale)
            if self.now - since > limit:
                return f"ни одного опроса Kwork за {minutes(self.now - since)} мин после старта"
            return ""
        self.state["poll_null_since"].pop(f"{spec.key}:{pid}", None)
        if self.now - last_poll > limit:
            return f"нет опросов Kwork {minutes(self.now - last_poll)} мин (норма до {minutes(limit)} мин)"
        return ""

    def act(self, spec: BotSpec, observation: Observation, after_pause: bool) -> str:
        incidents = self.state["incidents"]
        status = observation.status
        if status in ("ok", "skipped"):
            incident = incidents.pop(spec.key, None)
            if incident and status == "ok" and incident.get("alerted"):
                since = parse_ts(incident.get("since")) or self.now
                self.queue(f"✅ {spec.label} снова работает (проблема была с {msk(since)} МСК).")
            return "none"
        if after_pause:
            return "observe (первая проверка после простоя ПК)"
        incident = incidents.get(spec.key)
        fresh = incident is None or incident.get("kind") != status
        action = "none"
        if status == "broken_db":
            if fresh:
                self.queue(
                    f"❌ {spec.label} остановлен: файл базы пустой или повреждён. "
                    "Автоперезапуск не выполняется, нужна проверка базы."
                )
        elif status == "hung_unverified":
            if fresh:
                self.queue(
                    f"⚠️ {spec.label}, похоже, завис ({observation.detail}). "
                    "Процесс не подтверждён, сторож его не трогает — проверьте вручную."
                )
        elif status == "down":
            if observation.detail == "обёртка ждёт перед перезапуском":
                action = "wait for wrapper"
            else:
                action = self._launch(spec)
            if fresh:
                self.queue(f"⚠️ {spec.label} не работал. Сторож: {self._human(action)}.")
        elif status == "hung":
            killed = self._kill(observation.pid)
            action = f"kill {observation.pid}: {killed}; " + self._launch(spec)
            if fresh:
                self.queue(
                    f"⚠️ {spec.label} завис ({observation.detail}). "
                    f"Процесс {observation.pid} завершён, сторож: {self._human(action)}."
                )
        if fresh:
            incidents[spec.key] = {"kind": status, "since": self.now.isoformat(), "alerted": True}
        return action

    @staticmethod
    def _human(action: str) -> str:
        if "launched" in action:
            return "запущен заново"
        if action == "wait for wrapper":
            return "обёртка перезапустит его сама"
        if action == "dry-run":
            return "перезапуск пропущен (пробный режим)"
        return "запуск не удался"

    def _launch(self, spec: BotSpec) -> str:
        if self.dry_run:
            return "dry-run"
        try:
            how = self.system.launch(spec)
        except Exception as exc:
            return f"launch failed: {type(exc).__name__}"
        self.state["restarts"].append({"at": self.now.isoformat(), "bot": spec.key})
        return f"launched via {how}"

    def _kill(self, pid: int | None) -> str:
        if self.dry_run or not pid:
            return "dry-run" if self.dry_run else "no pid"
        try:
            return "ok" if self.system.kill(pid) else "failed"
        except Exception as exc:
            return f"failed: {type(exc).__name__}"

    # --- telegram and delivery -------------------------------------------

    def _track_telegram(self, ok: bool) -> None:
        self.state["checks"].append(self.now.isoformat())
        info = self.state["telegram"]
        if not ok:
            self.state["telegram_failures"].append(self.now.isoformat())
            info.setdefault("down_since", self.now.isoformat())
            return
        since = parse_ts(info.pop("down_since", None))
        if since and self.now - since >= TELEGRAM_OUTAGE_REPORT:
            self.queue(f"ℹ️ Telegram был недоступен с этого ПК с {msk(since)} до {msk(self.now)} МСК.")

    def _deliver(self, telegram_ok: bool) -> int:
        pending = self.state["pending"]
        if not pending:
            return 0
        texts = [item["text"] for item in pending]
        if self.dry_run:
            for text in texts:
                self.out("[dry-run message] " + text)
            return 0
        if not telegram_ok:
            return 0
        sent = self.telegram.send_all(texts)
        del pending[:sent]
        return sent

    def _prune(self) -> None:
        border = self.now - HISTORY_KEEP
        for key in ("restarts",):
            self.state[key] = [r for r in self.state[key] if (parse_ts(r.get("at")) or self.now) >= border]
        for key in ("telegram_failures", "checks"):
            self.state[key] = [t for t in self.state[key] if (parse_ts(t) or self.now) >= border]

    # --- daily summary ---------------------------------------------------

    def _maybe_summary(self, report: dict) -> None:
        local = self.now.astimezone(MSK)
        today = local.date().isoformat()
        if local.hour < SUMMARY_HOUR_MSK or self.state.get("summary_date") == today:
            return
        self.queue(self.summary_text(report))
        self.state["summary_date"] = today

    def summary_text(self, report: dict) -> str:
        day_ago = self.now - timedelta(hours=24)
        lines = [f"📊 Сводка хантеров за 24 ч (на {msk(self.now)} МСК)", ""]
        state_names = {
            "ok": "работает", "down": "не работает", "hung": "завис", "hung_unverified": "похоже, завис",
            "broken_db": "остановлен: база повреждена", "skipped": "остановлен вручную",
        }
        for spec in self.bots:
            status = report["bots"].get(spec.key, {}).get("status", "?")
            lines.append(f"{spec.label}: сейчас {state_names.get(status, status)}")
            lines.extend(self._order_lines(spec, day_ago) if spec.key == "order" else self._vacancy_lines(day_ago))
            lines.append("")
        restarts = [r for r in self.state["restarts"] if (parse_ts(r.get("at")) or self.now) >= day_ago]
        per_bot = {spec.key: sum(1 for r in restarts if r.get("bot") == spec.key) for spec in self.bots}
        lines.append("Сторож: перезапусков — " + ", ".join(f"{spec.label} {per_bot[spec.key]}" for spec in self.bots))
        checks = [t for t in self.state["checks"] if (parse_ts(t) or self.now) >= day_ago]
        failures = [t for t in self.state["telegram_failures"] if (parse_ts(t) or self.now) >= day_ago]
        lines.append(
            f"Telegram: {'доступен' if report.get('telegram_ok') else 'недоступен'}; "
            f"недоступен в {len(failures)} из {len(checks)} проверок"
        )
        return "\n".join(lines).strip()

    def _order_lines(self, spec: BotSpec, day_ago: datetime) -> list[str]:
        lines: list[str] = []
        heartbeat = read_json(spec.data / "heartbeat.json") or {}
        last_poll = parse_ts(heartbeat.get("last_kwork_poll_at"))
        if last_poll:
            lines.append(f"• последний опрос Kwork: {msk(last_poll)} МСК ({minutes(self.now - last_poll)} мин назад)")
        try:
            with _readonly(self.order_db) as conn:
                tables = _tables(conn)
                if "order_runs" in tables:
                    row = conn.execute(
                        "SELECT started_at, found, passed, new_sent, auth_error FROM order_runs WHERE source = 'kwork'"
                    ).fetchone()
                    if row:
                        started, found, passed, sent, auth_error = row
                        when = parse_ts(started)
                        text = f"• последний проход Kwork: {msk(when) if when else started}: найдено {found}, прошло {passed}, отправлено {sent}"
                        if auth_error:
                            text += f"; ошибка источника: {str(auth_error)[:80]}"
                        lines.append(text)
                if "order_run_hours" in tables:
                    since = (day_ago.astimezone(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H")
                    polls, failed = conn.execute(
                        "SELECT COALESCE(SUM(polls), 0), COALESCE(SUM(failed), 0) FROM order_run_hours "
                        "WHERE source = 'kwork' AND hour >= ?",
                        (since,),
                    ).fetchone()
                    lines.append(f"• опросов Kwork за 24 ч: {polls} (со сбоем источника: {failed})")
                if "seen_orders" in tables:
                    count = conn.execute(
                        "SELECT COUNT(*) FROM seen_orders WHERE created_at >= ?", (day_ago.isoformat(),)
                    ).fetchone()[0]
                    lines.append(f"• отправлено заказов за 24 ч: {count}")
        except sqlite3.Error as exc:
            lines.append(f"• база недоступна для чтения: {type(exc).__name__}")
        return lines

    def _vacancy_lines(self, day_ago: datetime) -> list[str]:
        lines: list[str] = []
        db = self.vacancy_root / "data" / "seen_vacancies.db"
        try:
            with _readonly(db) as conn:
                if "runs" in _tables(conn):
                    rows = conn.execute(
                        "SELECT started_at, collected_total, collected_by_source, new_count FROM runs "
                        "WHERE started_at >= ? ORDER BY started_at",
                        (day_ago.isoformat(),),
                    ).fetchall()
                    empty = sum(1 for row in rows if not row[1])
                    new = sum(int(row[3] or 0) for row in rows)
                    lines.append(f"• прогонов поиска за 24 ч: {len(rows)}, новых вакансий: {new}, прогонов с 0 собранных: {empty}")
                    if rows:
                        started, _, by_source, _ = rows[-1]
                        when = parse_ts(started)
                        lines.append(f"• последний прогон: {msk(when) if when else started}; источники: {_sources_text(by_source)}")
                    else:
                        lines.append("• за 24 ч не было ни одного прогона поиска")
        except sqlite3.Error as exc:
            lines.append(f"• база недоступна для чтения: {type(exc).__name__}")
        last = read_json(self.vacancy_root / "data" / "search_last.json")
        if last:
            status = last.get("status", "?")
            finished = parse_ts(last.get("finished_at"))
            lines.append(f"• итог последнего поиска: {status}" + (f" ({msk(finished)} МСК)" if finished else ""))
            sources = last.get("sources") or last.get("collected")
            if isinstance(sources, dict):
                failed = [name for name, info in sources.items() if isinstance(info, dict) and info.get("status") not in (None, "ok", "empty")]
                if failed:
                    lines.append("• источники с ошибкой: " + ", ".join(sorted(failed)))
        return lines


def _sources_text(raw: Any) -> str:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return str(raw)[:120]
    if not isinstance(data, dict):
        return str(raw)[:120]
    return ", ".join(f"{name} {value}" for name, value in data.items())


class _readonly:
    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> sqlite3.Connection:
        if not self.path.exists():
            raise sqlite3.OperationalError("missing")
        self.conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        return self.conn

    def __exit__(self, *exc) -> None:
        self.conn.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def load_order_settings(order_root: Path) -> tuple[str, list[int], Path]:
    """Token, notify chat ids and DB path from the order bot settings (.env is read from its folder)."""
    sys.path.insert(0, str(order_root))
    previous = Path.cwd()
    os.chdir(order_root)
    try:
        from bot.config import Settings

        settings = Settings()
        db = Path(settings.DB_PATH)
        if not db.is_absolute():
            db = order_root / db
        token = "" if settings.dry_run else settings.TELEGRAM_BOT_TOKEN.strip()
        return token, settings.notify_chat_ids, db
    finally:
        os.chdir(previous)


def build_specs(args: argparse.Namespace) -> list[BotSpec]:
    return [
        BotSpec(
            key="order",
            label="order-hunter",
            root=Path(args.order_root),
            start_script=Path(args.start_order) if args.start_order else None,
            task_name=args.order_task or "",
            pattern=r"-m\s+bot\.main",
        ),
        BotSpec(
            key="vacancy",
            label="vacancy-hunter",
            root=Path(args.vacancy_root),
            start_script=Path(args.start_vacancy) if args.start_vacancy else None,
            task_name=args.vacancy_task or "",
            pattern=r"(^|\s|\\|/|\")bot\.py(\s|\"|$)",
            exclude=r"hunter\.py",
        ),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--order-root", required=True)
    parser.add_argument("--vacancy-root", required=True)
    parser.add_argument("--start-order", default="")
    parser.add_argument("--start-vacancy", default="")
    parser.add_argument("--order-task", default="", help="scheduler task to run instead of the script")
    parser.add_argument("--vacancy-task", default="")
    parser.add_argument("--state", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--offline", action="store_true", help="skip Telegram entirely (treated as unavailable)")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    order_root = Path(args.order_root).resolve()
    token, chat_ids, order_db = load_order_settings(order_root)
    if args.offline:
        token = ""
    watchdog = Watchdog(
        build_specs(args),
        Path(args.state),
        System(),
        Telegram(token, chat_ids),
        vacancy_root=Path(args.vacancy_root).resolve(),
        order_db=order_db,
        dry_run=args.dry_run,
    )
    stamp = watchdog.now.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S%z")
    print(f"{stamp} watchdog check")
    watchdog.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
