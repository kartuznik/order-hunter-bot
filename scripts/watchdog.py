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
import time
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
# Code restart: files must be quiet this long, so a bot is not restarted in the middle of an edit.
CODE_QUIET = timedelta(minutes=2)
CODE_SKIP_DIRS = {"data", "logs", "digests", "tests", "scripts", "docs", "deploy", "__pycache__", "venv", "env"}
STOP_WAIT_SECONDS = 20
START_WAIT_SECONDS = 45
WAIT_STEP_SECONDS = 2
# Shared with the bots (bot/restart_requests.py, vacancy_hunter/restart_requests.py).
REQUESTS_DIR = "restart_requests"
NOTICE_FILE = "restart_notice.json"
STATUS_FILE = "hunters_status.json"
REQUEST_TARGETS = {"vacancy": ("vacancy",), "order": ("order",), "both": ("order", "vacancy")}
REASON_CODE = "код обновлён"
REASON_TELEGRAM = "запрос из Telegram"
REASON_DOWN = "бот не работал"
REASON_HUNG = "бот завис"
REASON_UNKNOWN = "бот не работал или завис"
_SHA = re.compile(r"[0-9a-f]{40}")
WRAPPER_STATUS = "wrapper_status.json"
# Console tools get no window even when the watchdog itself runs without a console.
CREATE_NO_WINDOW = 0x08000000
# The scheduler's hidden console uses the OEM code page; Cyrillic paths must arrive intact.
_UTF8_OUTPUT = "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; "


@dataclass(frozen=True)
class BotSpec:
    key: str
    label: str
    root: Path
    start_script: Path | None
    task_name: str
    pattern: str
    exclude: str = ""
    extra_code: tuple[Path, ...] = ()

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


def run_hidden(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run that never opens a console window."""
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | CREATE_NO_WINDOW
    return subprocess.run(args, **kwargs)


def acquire_run_lock(path: Path):
    """Open handle holding the lock, or None while another check runs."""
    if msvcrt is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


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

    def pid_image(self, pid: int) -> str:
        """Executable path of a running process, "" if it is gone or not accessible."""
        if not pid or pid <= 0:
            return ""
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = ctypes.c_ulong(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
            return buffer.value
        finally:
            kernel32.CloseHandle(handle)

    def python_processes(self) -> list[dict]:
        command = _UTF8_OUTPUT + (
            "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | "
            "Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine,"
            "@{n='Created';e={$_.CreationDate.ToUniversalTime().ToString('o')}} | ConvertTo-Json -Compress"
        )
        result = run_hidden(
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
        result = run_hidden(
            ["taskkill.exe", "/F", "/PID", str(int(pid))],
            capture_output=True,
            timeout=COMMAND_TIMEOUT,
        )
        return result.returncode == 0

    def kill_tree(self, pid: int) -> bool:
        result = run_hidden(
            ["taskkill.exe", "/T", "/F", "/PID", str(int(pid))],
            capture_output=True,
            timeout=COMMAND_TIMEOUT,
        )
        return result.returncode == 0

    def stop_task(self, spec: BotSpec) -> None:
        """Ends the scheduler task so its wrapper does not start the bot again on its own."""
        if spec.task_name:
            run_hidden(["schtasks.exe", "/End", "/TN", spec.task_name], capture_output=True, timeout=COMMAND_TIMEOUT)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def launch(self, spec: BotSpec) -> str:
        if spec.task_name:
            result = run_hidden(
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

    def git_dirty(self, root: Path) -> bool | None:
        """True if tracked .py files differ from the commit; None if git could not tell."""
        try:
            result = run_hidden(
                ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no", "--", "*.py"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=COMMAND_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        return bool(result.stdout.strip())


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


def code_files(spec: BotSpec) -> list[Path]:
    """.py files the bot runs plus its start scripts; logs, databases, heartbeat, caches and tests are skipped."""
    found: list[Path] = []
    if spec.root.is_dir():
        for folder, dirs, files in os.walk(spec.root):
            dirs[:] = [name for name in dirs if not name.startswith(".") and name.lower() not in CODE_SKIP_DIRS]
            found.extend(Path(folder) / name for name in files if name.endswith(".py"))
    found.extend(path for path in spec.extra_code if path.is_file())
    return found


def newest_code(spec: BotSpec) -> tuple[datetime, Path] | None:
    newest: tuple[datetime, Path] | None = None
    for path in code_files(spec):
        try:
            changed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        except OSError:
            continue
        if newest is None or changed > newest[0]:
            newest = (changed, path)
    return newest


def bot_started(spec: BotSpec, processes: list[dict]) -> datetime | None:
    """Start of the bot: the earliest of its python.exe processes (launcher parent and child are one bot)."""
    pids = set(find_bot_pids(spec, processes))
    times = [parse_ts(proc.get("Created")) for proc in processes if int(proc.get("ProcessId") or 0) in pids]
    known = [moment for moment in times if moment is not None]
    return min(known) if known else None


def clock(moment: datetime) -> str:
    return moment.astimezone(MSK).strftime("%d.%m %H:%M:%S")


def read_commit(root: Path) -> dict | None:
    """HEAD commit and branch read from .git files, without running git."""
    git = root / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return {"hash": head, "branch": None} if _SHA.fullmatch(head) else None
    ref = head[4:].strip()
    try:
        value = (git / ref).read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
        try:
            for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    value = parts[0]
        except OSError:
            pass
    if not _SHA.fullmatch(value):
        return None
    return {"hash": value, "branch": ref.removeprefix("refs/heads/")}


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
        state.setdefault("code_restarts", {})
        last = state.setdefault("last_restart", {})
        for entry in reversed(state["restarts"]):
            key = entry.get("bot")
            if key and key not in last:
                last[key] = {"at": entry.get("at"), "reason": entry.get("reason") or REASON_UNKNOWN}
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
        requests = self.take_requests()
        for spec in self.bots:
            observation = self.inspect(spec)
            action = self.act(spec, observation, after_pause)
            report["bots"][spec.key] = {"status": observation.status, "detail": observation.detail, "action": action}
            self.out(f"{spec.key}: {observation.status} {observation.detail} -> {action}".rstrip())
            asked = [item for item in requests if spec.key in item["keys"]]
            restart = self.restart_if_needed(spec, observation, action, bool(asked))
            if restart:
                report["bots"][spec.key]["restart"] = restart
                for item in asked:
                    item["results"][spec.key] = restart
        self.finish_requests(requests)
        if not self.dry_run:
            self.write_status(report)
        self._maybe_summary(report)
        report["delivered"] = self._deliver(telegram_ok)
        self.state["last_check_at"] = self.now.isoformat()
        self._prune()
        if not self.dry_run:
            write_json_atomic(self.state_path, self.state)
        return report

    def write_status(self, report: dict) -> None:
        """data/hunters_status.json in both bots: what the «Статус» button shows."""
        processes = self._refreshed()
        bots: dict[str, dict] = {}
        for spec in self.bots:
            info = report["bots"].get(spec.key, {})
            started = bot_started(spec, processes)
            bots[spec.key] = {
                "label": spec.label,
                "data_dir": str(spec.data),
                "status": info.get("status"),
                "detail": info.get("detail", ""),
                "restart": info.get("restart", ""),
                "running": bool(find_bot_pids(spec, processes)),
                "supervised": self._supervised(spec),
                "started_at": started.isoformat() if started else None,
                "commit": self._commit(spec, started),
                "last_restart": self.state["last_restart"].get(spec.key),
            }
        payload = {"checked_at": self.now.isoformat(), "bots": bots}
        for spec in self.bots:
            try:
                write_json_atomic(spec.data / STATUS_FILE, payload)
            except OSError as exc:
                self.out(f"{spec.key}: статус не записан ({type(exc).__name__})")

    def _supervised(self, spec: BotSpec) -> bool | None:
        """Is the restart wrapper (hunter-supervisor.ps1) alive? None when it never reported."""
        wrapper = read_json(spec.data / WRAPPER_STATUS)
        if not wrapper:
            return None
        pid = int(wrapper.get("wrapper_pid") or 0)
        if wrapper.get("state") not in ("running", "backoff") or not pid:
            return False
        image = getattr(self.system, "pid_image", None)
        if image is None:
            return self.system.pid_alive(pid)
        return Path(image(pid) or "x").name.lower() == "powershell.exe"

    def _commit(self, spec: BotSpec, started: datetime | None) -> dict | None:
        head = read_commit(spec.root)
        if head is None:
            return None
        note = ""
        newest = newest_code(spec)
        if started is not None and newest is not None and newest[0] > started:
            note = "код изменён после запуска, бот работает на прежней версии"
        else:
            checker = getattr(self.system, "git_dirty", None)
            if checker is not None and checker(spec.root):
                note = "есть правки кода вне коммита"
        return {"hash": head["hash"][:7], "branch": head["branch"], "note": note}

    def _remember_restart(self, spec: BotSpec, reason: str) -> None:
        self.state["last_restart"][spec.key] = {"at": self.now.isoformat(), "reason": reason}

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
                action = self._launch(spec, REASON_DOWN)
            if fresh:
                self.queue(f"⚠️ {spec.label} не работал. Сторож: {self._human(action)}.")
        elif status == "hung":
            killed = self._kill(observation.pid)
            action = f"kill {observation.pid}: {killed}; " + self._launch(spec, REASON_HUNG)
            if fresh:
                self.queue(
                    f"⚠️ {spec.label} завис ({observation.detail}). "
                    f"Процесс {observation.pid} завершён, сторож: {self._human(action)}."
                )
        if fresh:
            incidents[spec.key] = {"kind": status, "since": self.now.isoformat(), "alerted": True}
        return action

    # --- restarts: changed code and Telegram requests ----------------------

    def take_requests(self) -> list[dict]:
        """Claims every waiting request file by renaming it, so one request is executed only once."""
        claimed: list[dict] = []
        for spec in self.bots:
            folder = spec.data / REQUESTS_DIR
            if not folder.is_dir():
                continue
            self._prune_requests(folder)
            for path in sorted(folder.glob("*.json")):
                if self.dry_run:
                    self.out(f"[dry-run] запрос перезапуска {path.name} не забран")
                    continue
                taken = path.with_suffix(".taken")
                try:
                    os.replace(path, taken)
                except OSError:
                    continue
                data = read_json(taken) or {}
                keys = REQUEST_TARGETS.get(str(data.get("target")), ())
                self.out(f"запрос перезапуска {data.get('id', path.stem)}: {data.get('target')} (из бота {data.get('via')})")
                claimed.append({"path": taken, "data": data, "keys": keys, "results": {}})
        return claimed

    def finish_requests(self, claimed: list[dict]) -> None:
        for item in claimed:
            data = dict(item["data"])
            data["done_at"] = self.now.isoformat()
            data["results"] = item["results"] or {"error": "неизвестная цель запроса"}
            done = item["path"].with_suffix(".done")
            try:
                item["path"].write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(item["path"], done)
            except OSError as exc:
                self.out(f"запрос {item['path'].name}: не удалось отметить выполненным ({type(exc).__name__})")

    def _prune_requests(self, folder: Path) -> None:
        border = (self.now - HISTORY_KEEP).timestamp()
        for path in folder.glob("*.done"):
            try:
                if path.stat().st_mtime < border:
                    path.unlink()
            except OSError:
                continue

    def restart_if_needed(self, spec: BotSpec, observation: Observation, action: str, asked: bool) -> str:
        reasons = [REASON_TELEGRAM] if asked else []
        code = self._code_change(spec, observation)
        if code is not None:
            reasons.append(f"{REASON_CODE} ({code['detail']})")
        if not reasons:
            return ""
        reason = "; ".join(reasons)
        if "launched" in action:
            self.out(f"{spec.key}: перезапуск не нужен ({reason}): бот уже запущен заново этой проверкой")
            if code is not None:
                self.state["code_restarts"][spec.key] = {"version": code["version"], "at": self.now.isoformat(), "result": "started by check"}
            return "уже запущен заново этой проверкой"
        if self.dry_run:
            self.out(f"{spec.key}: [dry-run] перезапуск, причина: {reason}")
            return "dry-run"
        if code is not None:
            # Recorded before the attempt: the same code version never triggers a second restart.
            self.state["code_restarts"][spec.key] = {"version": code["version"], "at": self.now.isoformat(), "result": "in progress"}
        short = ", ".join(name for name, on in ((REASON_TELEGRAM, asked), (REASON_CODE, code is not None)) if on)
        result = self._restart(spec, reason, short=short)
        if code is not None:
            self.state["code_restarts"][spec.key]["result"] = result
        return result

    def _code_change(self, spec: BotSpec, observation: Observation) -> dict | None:
        if observation.status != "ok":
            return None
        newest = newest_code(spec)
        if newest is None:
            return None
        changed, path = newest
        started = bot_started(spec, self.processes())
        if started is None or changed <= started:
            return None
        version = changed.isoformat()
        try:
            name = str(path.relative_to(spec.root))
        except ValueError:
            name = path.name
        detail = f"{name} изменён {clock(changed)}, процесс запущен {clock(started)}"
        record = self.state["code_restarts"].get(spec.key) or {}
        if record.get("version") == version:
            if not record.get("reported"):
                record["reported"] = True
                self.out(
                    f"{spec.key}: ОШИБКА: после перезапуска из-за обновления кода ({detail}) процесс всё ещё старше кода "
                    f"(итог: {record.get('result')}). Повторно из-за этого изменения не перезапускаю."
                )
                self.queue(
                    f"❌ {spec.label}: перезапуск на новом коде не удался ({record.get('result')}). "
                    "Сторож не повторяет его на каждой проверке; можно запросить вручную: /restart."
                )
            return None
        quiet = self.now - changed
        if quiet < CODE_QUIET:
            self.out(f"{spec.key}: {REASON_CODE} ({detail}), жду {int(CODE_QUIET.total_seconds() // 60)} мин без изменений файлов")
            return None
        return {"version": version, "detail": detail}

    def _running(self, spec: BotSpec) -> bool:
        self._processes = None
        return self.system.lock_state(spec.lock_file) is True or bool(find_bot_pids(spec, self.processes()))

    def _wait(self, condition: Callable[[], bool], seconds: int) -> bool:
        for _ in range(max(1, seconds // WAIT_STEP_SECONDS)):
            if condition():
                return True
            self.system.sleep(WAIT_STEP_SECONDS)
        return condition()

    def _restart(self, spec: BotSpec, reason: str, *, short: str) -> str:
        old = find_bot_pids(spec, self.processes())
        self.out(f"{spec.key}: перезапуск, причина: {reason}; останавливаю pid {','.join(map(str, old)) or 'нет'}")
        try:
            self.system.stop_task(spec)
        except Exception as exc:
            self.out(f"{spec.key}: задача планировщика не остановлена: {type(exc).__name__}")
        for pid in old:
            try:
                self.system.kill_tree(pid)
            except Exception as exc:
                self.out(f"{spec.key}: pid {pid} не завершён: {type(exc).__name__}")
        if not self._wait(lambda: not self._running(spec), STOP_WAIT_SECONDS):
            result = f"ОШИБКА: бот не остановился за {STOP_WAIT_SECONDS} с, новый не запускаю (иначе было бы две копии)"
            self.out(f"{spec.key}: {result}")
            self.queue(f"❌ {spec.label}: перезапуск ({short}) не выполнен — старый процесс не остановился.")
            return result
        try:
            write_json_atomic(spec.data / NOTICE_FILE, {"reason": short, "at": self.now.isoformat()})
        except OSError:
            pass
        try:
            how = self.system.launch(spec)
        except Exception as exc:
            result = f"ОШИБКА: запуск не удался ({type(exc).__name__})"
            self.out(f"{spec.key}: {result}")
            self.queue(f"❌ {spec.label}: перезапуск ({short}) не удался — бот не запустился.")
            return result
        self.state["restarts"].append({"at": self.now.isoformat(), "bot": spec.key, "reason": short})
        self._remember_restart(spec, short)
        previous = set(old)

        def started() -> bool:
            fresh = set(find_bot_pids(spec, self._refreshed())) - previous
            return bool(fresh) and self.system.lock_state(spec.lock_file) is not False

        if not self._wait(started, START_WAIT_SECONDS):
            result = f"ОШИБКА: запущен через {how}, но бот не запустился за {START_WAIT_SECONDS} с"
            self.out(f"{spec.key}: {result}")
            self.queue(f"❌ {spec.label}: после перезапуска ({short}) бот не запустился. Сторож проверит его снова.")
            return result
        fresh = sorted(set(find_bot_pids(spec, self.processes())) - previous)
        result = f"запущен заново через {how}, pid {','.join(map(str, fresh))}"
        self.out(f"{spec.key}: перезапуск ({short}) выполнен: {result}")
        return result

    def _refreshed(self) -> list[dict]:
        self._processes = None
        return self.processes()

    @staticmethod
    def _human(action: str) -> str:
        if "launched" in action:
            return "запущен заново"
        if action == "wait for wrapper":
            return "обёртка перезапустит его сама"
        if action == "dry-run":
            return "перезапуск пропущен (пробный режим)"
        return "запуск не удался"

    def _launch(self, spec: BotSpec, reason: str) -> str:
        if self.dry_run:
            return "dry-run"
        try:
            how = self.system.launch(spec)
        except Exception as exc:
            return f"launch failed: {type(exc).__name__}"
        self.state["restarts"].append({"at": self.now.isoformat(), "bot": spec.key, "reason": reason})
        self._remember_restart(spec, reason)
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


def _start_scripts(raw: str) -> tuple[Path, ...]:
    """The start script and the shared wrapper next to it: a change there also needs a bot restart."""
    if not raw:
        return ()
    script = Path(raw)
    return (script, script.with_name("hunter-supervisor.ps1"))


def build_specs(args: argparse.Namespace) -> list[BotSpec]:
    return [
        BotSpec(
            key="order",
            label="order-hunter",
            root=Path(args.order_root),
            start_script=Path(args.start_order) if args.start_order else None,
            task_name=args.order_task or "",
            pattern=r"-m\s+bot\.main",
            extra_code=_start_scripts(args.start_order),
        ),
        BotSpec(
            key="vacancy",
            label="vacancy-hunter",
            root=Path(args.vacancy_root),
            start_script=Path(args.start_vacancy) if args.start_vacancy else None,
            task_name=args.vacancy_task or "",
            pattern=r"(^|\s|\\|/|\")bot\.py(\s|\"|$)",
            exclude=r"hunter\.py",
            extra_code=_start_scripts(args.start_vacancy),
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
    lock = acquire_run_lock(Path(args.state).with_name("watchdog.lock"))
    if lock is None and msvcrt is not None:
        print(f"{utc_now().astimezone(MSK):%Y-%m-%d %H:%M:%S%z} другая проверка сторожа ещё идёт, пропускаю")
        return 0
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
