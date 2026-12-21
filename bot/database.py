from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

SQLITE_HEADER = b"SQLite format 3\x00"
RED_REJECTION_DAYS = 90
OUTBOX_GIVE_UP_ATTEMPTS = 20


class DatabaseFileError(RuntimeError):
    pass


def run_status(*, auth_error: str, found: int, new_sent: int) -> str:
    """auth_failed / source_failed: the source did not answer; no_new: it answered, nothing to send."""
    if auth_error in {"auth", "missing"}:
        return "auth_failed"
    if auth_error:
        return "source_failed"
    if new_sent > 0:
        return "sent"
    return "no_new"


def check_database_file(db_path: Path, *, deep: bool = False) -> None:
    """A missing file may be created; an empty or foreign file must never be silently replaced."""
    path = Path(db_path)
    if not path.exists():
        return
    size = path.stat().st_size
    if size == 0:
        raise DatabaseFileError(
            f"Файл базы {path.name} пустой (0 байт). Бот остановлен, чтобы не создать новую базу "
            "поверх старой. Восстанови базу из резервной копии или удали пустой файл сознательно."
        )
    with open(path, "rb") as handle:
        header = handle.read(len(SQLITE_HEADER))
    if header != SQLITE_HEADER:
        raise DatabaseFileError(
            f"Файл базы {path.name} не похож на SQLite ({size} байт). Бот остановлен; "
            "восстанови базу из резервной копии."
        )
    if not deep:
        return
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5.0)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as error:
        raise DatabaseFileError(
            f"Файл базы {path.name} не открывается: {type(error).__name__}. Бот остановлен."
        ) from error
    if row is None or str(row[0]).lower() != "ok":
        raise DatabaseFileError(
            f"Файл базы {path.name} повреждён (quick_check: {row[0] if row else 'нет ответа'}). Бот остановлен."
        )


class SeenStorage:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        check_database_file(db_path)
        self._ensure_schema()

    @contextmanager
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            yield conn
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS seen_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    link TEXT NOT NULL,
                    price TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(source, external_id)
                );

                CREATE TABLE IF NOT EXISTS kwork_notices (
                    notice_key TEXT PRIMARY KEY,
                    notice_value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS title_hashes (
                    title_hash TEXT PRIMARY KEY,
                    seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS poll_stats (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    total_seen INTEGER NOT NULL DEFAULT 0,
                    total_filtered INTEGER NOT NULL DEFAULT 0,
                    total_notified INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(poll_stats)").fetchall()
            }
            if "total_blocked_negative" not in columns:
                conn.execute(
                    "ALTER TABLE poll_stats ADD COLUMN total_blocked_negative INTEGER NOT NULL DEFAULT 0"
                )
            if "total_rejected_and" not in columns:
                conn.execute(
                    "ALTER TABLE poll_stats ADD COLUMN total_rejected_and INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                INSERT OR IGNORE INTO poll_stats (id, total_seen, total_filtered, total_notified, updated_at)
                VALUES (1, 0, 0, 0, CURRENT_TIMESTAMP)
                """
            )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS order_runs (
                    source TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    found INTEGER NOT NULL,
                    passed INTEGER NOT NULL,
                    new_sent INTEGER NOT NULL,
                    parked INTEGER NOT NULL,
                    auth_error TEXT NOT NULL DEFAULT '',
                    reasons_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_run_hours (
                    hour TEXT NOT NULL,
                    source TEXT NOT NULL,
                    polls INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (hour, source)
                );

                CREATE TABLE IF NOT EXISTS rejected_orders (
                    order_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (order_id, reason)
                );

                CREATE TABLE IF NOT EXISTS order_snapshots (
                    callback_key TEXT PRIMARY KEY,
                    external_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    link TEXT NOT NULL,
                    price TEXT NOT NULL,
                    user_id INTEGER,
                    username TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_feedback (
                    order_id TEXT PRIMARY KEY,
                    verdict TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL,
                    user_id INTEGER,
                    username TEXT NOT NULL DEFAULT '',
                    price_rub INTEGER,
                    title TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS order_feedback_reasons (
                    order_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY (order_id, reason)
                );

                CREATE TABLE IF NOT EXISTS order_blacklist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pattern TEXT NOT NULL UNIQUE,
                    added_at TEXT NOT NULL,
                    source TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_parked (
                    order_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    price TEXT NOT NULL,
                    score INTEGER NOT NULL,
                    parked_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_suggestions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    decided_at TEXT
                );

                CREATE TABLE IF NOT EXISTS order_overrides (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    suggestion_id INTEGER,
                    applied_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_dynamic_red (
                    word TEXT PRIMARY KEY,
                    suggestion_id INTEGER,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_title_red (
                    word TEXT PRIMARY KEY,
                    suggestion_id INTEGER,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_dynamic_green (
                    word TEXT PRIMARY KEY,
                    weight INTEGER NOT NULL CHECK(weight BETWEEN 1 AND 3),
                    suggestion_id INTEGER,
                    added_at TEXT NOT NULL
                );
                """
            )
            run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(order_runs)").fetchall()}
            if "id" in run_columns:
                conn.execute("ALTER TABLE order_runs RENAME TO order_runs_old")
                conn.execute(
                    """
                    CREATE TABLE order_runs (
                        source TEXT PRIMARY KEY,
                        started_at TEXT NOT NULL,
                        found INTEGER NOT NULL,
                        passed INTEGER NOT NULL,
                        new_sent INTEGER NOT NULL,
                        parked INTEGER NOT NULL,
                        auth_error TEXT NOT NULL DEFAULT '',
                        reasons_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO order_runs (
                        source, started_at, found, passed, new_sent, parked, auth_error, reasons_json
                    )
                    SELECT source, started_at, found, passed, new_sent, parked, auth_error, reasons_json
                    FROM order_runs_old
                    """
                )
                conn.execute("DROP TABLE order_runs_old")
            run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(order_runs)").fetchall()}
            if "status" not in run_columns:
                conn.execute("ALTER TABLE order_runs ADD COLUMN status TEXT NOT NULL DEFAULT ''")
            rejected_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(rejected_orders)").fetchall()
            }
            if "matched_red" not in rejected_columns:
                conn.execute("ALTER TABLE rejected_orders ADD COLUMN matched_red TEXT NOT NULL DEFAULT ''")
            if "red_kind" not in rejected_columns:
                conn.execute("ALTER TABLE rejected_orders ADD COLUMN red_kind TEXT NOT NULL DEFAULT ''")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS order_outbox (
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    done_chats TEXT NOT NULL DEFAULT '[]',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (source, external_id)
                )
                """
            )
            conn.commit()

    def is_seen(self, source: str, external_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_orders WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
            return row is not None

    def mark_seen(
        self,
        *,
        source: str,
        external_id: str,
        title: str,
        link: str,
        price: str,
    ) -> bool:
        with self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO seen_orders (source, external_id, title, link, price, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source,
                        external_id,
                        title,
                        link,
                        price,
                        datetime.now(tz=UTC).isoformat(),
                    ),
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def title_seen_within(self, title_hash: str, days: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT seen_at FROM title_hashes WHERE title_hash = ?",
                (title_hash,),
            ).fetchone()
        if row is None:
            return False
        seen_at = datetime.fromisoformat(str(row["seen_at"]))
        if seen_at.tzinfo is None:
            seen_at = seen_at.replace(tzinfo=UTC)
        return datetime.now(tz=UTC) - seen_at < timedelta(days=days)

    def remember_title(self, title_hash: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO title_hashes (title_hash, seen_at)
                VALUES (?, ?)
                ON CONFLICT(title_hash) DO UPDATE SET seen_at = excluded.seen_at
                """,
                (title_hash, datetime.now(tz=UTC).isoformat()),
            )
            conn.commit()

    def bump_stats(
        self,
        *,
        seen: int,
        filtered: int,
        blocked_negative: int,
        rejected_and: int,
        notified: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE poll_stats
                SET total_seen = total_seen + ?,
                    total_filtered = total_filtered + ?,
                    total_blocked_negative = total_blocked_negative + ?,
                    total_rejected_and = total_rejected_and + ?,
                    total_notified = total_notified + ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (
                    int(seen),
                    int(filtered),
                    int(blocked_negative),
                    int(rejected_and),
                    int(notified),
                    datetime.now(tz=UTC).isoformat(),
                ),
            )
            conn.commit()

    def quick_check(self) -> str:
        """Read-only PRAGMA quick_check for /health: returns «ok» or the first problem found."""
        uri = Path(self._db_path).resolve().as_uri() + "?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error as error:
            return f"не открывается: {type(error).__name__}"
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.Error as error:
            return f"ошибка проверки: {type(error).__name__}"
        finally:
            conn.close()
        return "ok" if row and row[0] == "ok" else f"проблема: {row[0] if row else 'нет ответа'}"

    def read_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT total_seen, total_filtered, total_blocked_negative, total_rejected_and, total_notified
                FROM poll_stats
                WHERE id = 1
                """
            ).fetchone()
        if row is None:
            return {
                "total_seen": 0,
                "total_filtered": 0,
                "total_blocked_negative": 0,
                "total_rejected_and": 0,
                "total_notified": 0,
            }
        return {
            "total_seen": int(row["total_seen"]),
            "total_filtered": int(row["total_filtered"]),
            "total_blocked_negative": int(row["total_blocked_negative"]),
            "total_rejected_and": int(row["total_rejected_and"]),
            "total_notified": int(row["total_notified"]),
        }

    def get_notice(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT notice_value FROM kwork_notices WHERE notice_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return str(row["notice_value"])

    def set_notice(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kwork_notices (notice_key, notice_value)
                VALUES (?, ?)
                ON CONFLICT(notice_key) DO UPDATE SET notice_value = excluded.notice_value
                """,
                (key, value),
            )
            conn.commit()

    def clear_notice(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM kwork_notices WHERE notice_key = ?", (key,))
            conn.commit()

    def save_run(
        self,
        *,
        started_at: str,
        source: str,
        found: int,
        passed: int,
        new_sent: int,
        parked: int,
        auth_error: str,
        reasons: dict[str, int],
        status: str = "",
    ) -> None:
        payload = json.dumps(reasons, ensure_ascii=False, sort_keys=True)
        if not status:
            status = run_status(auth_error=auth_error, found=found, new_sent=new_sent)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO order_runs (
                    source, started_at, found, passed, new_sent, parked, auth_error, reasons_json, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    started_at = excluded.started_at,
                    found = excluded.found,
                    passed = excluded.passed,
                    new_sent = excluded.new_sent,
                    parked = excluded.parked,
                    auth_error = excluded.auth_error,
                    reasons_json = excluded.reasons_json,
                    status = excluded.status
                """,
                (source, started_at, found, passed, new_sent, parked, auth_error, payload, status),
            )
            now = datetime.now(tz=UTC)
            failed = 1 if status in {"source_failed", "auth_failed"} else 0
            conn.execute(
                """
                INSERT INTO order_run_hours (hour, source, polls, failed) VALUES (?, ?, 1, ?)
                ON CONFLICT(hour, source) DO UPDATE SET polls = polls + 1, failed = failed + excluded.failed
                """,
                (now.strftime("%Y-%m-%dT%H"), source, failed),
            )
            conn.execute(
                "DELETE FROM order_run_hours WHERE hour < ?",
                ((now - timedelta(days=8)).strftime("%Y-%m-%dT%H"),),
            )
            conn.commit()

    def run_counts(self, now: datetime | None = None, hours: int = 24) -> dict[str, tuple[int, int]]:
        """Passes and failed passes per source over the last `hours` hours."""
        since = ((now or datetime.now(tz=UTC)).astimezone(UTC) - timedelta(hours=hours - 1)).strftime("%Y-%m-%dT%H")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source, SUM(polls), SUM(failed) FROM order_run_hours WHERE hour >= ? GROUP BY source",
                (since,),
            ).fetchall()
        return {str(row[0]): (int(row[1] or 0), int(row[2] or 0)) for row in rows}

    def runs(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM order_runs ORDER BY source").fetchall()
        counts = self.run_counts()
        result = []
        for row in rows:
            item = dict(row)
            item["reasons"] = json.loads(item.pop("reasons_json"))
            item["polls_24h"], item["failed_24h"] = counts.get(item["source"], (0, 0))
            result.append(item)
        return result

    @staticmethod
    def _prune_rejections(conn: sqlite3.Connection, current: datetime) -> None:
        cutoff = (current - timedelta(days=30)).isoformat(timespec="seconds")
        red_cutoff = (current - timedelta(days=RED_REJECTION_DAYS)).isoformat(timespec="seconds")
        conn.execute(
            "DELETE FROM rejected_orders WHERE created_at < ? AND (matched_red = '' OR created_at < ?)",
            (cutoff, red_cutoff),
        )

    def remember_rejection(
        self,
        *,
        order_id: str,
        title: str,
        reason: str,
        now: datetime,
        matched_red: str = "",
        red_kind: str = "",
    ) -> None:
        current = now.astimezone(UTC)
        stamp = current.isoformat(timespec="seconds")
        with self._connect() as conn:
            self._prune_rejections(conn, current)
            conn.execute(
                """
                INSERT INTO rejected_orders (order_id, reason, title, created_at, matched_red, red_kind)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id, reason) DO UPDATE SET
                    title = excluded.title,
                    matched_red = excluded.matched_red,
                    red_kind = excluded.red_kind
                """,
                (order_id, reason, title, stamp, matched_red, red_kind),
            )
            conn.commit()

    def red_rejections(self, since_iso: str = "") -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT matched_red AS word, red_kind AS kind, title, order_id, created_at AS rejected_at
                FROM rejected_orders
                WHERE matched_red != '' AND created_at >= ?
                ORDER BY created_at DESC
                """,
                (since_iso,),
            ).fetchall()
        return [dict(row) for row in rows]

    def outbox_has(self, source: str, external_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM order_outbox WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
        return row is not None

    def outbox_add(self, *, source: str, external_id: str, payload: dict, now: datetime) -> bool:
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO order_outbox (source, external_id, payload, next_attempt_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (source, external_id, json.dumps(payload, ensure_ascii=False), stamp, stamp),
            )
            conn.commit()
            return cursor.rowcount == 1

    def outbox_due(self, now: datetime) -> list[dict]:
        stamp = now.astimezone(UTC).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM order_outbox WHERE next_attempt_at <= ?
                ORDER BY created_at, external_id
                """,
                (stamp,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            item["done_chats"] = [int(chat) for chat in json.loads(item["done_chats"])]
            result.append(item)
        return result

    def outbox_size(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM order_outbox").fetchone()
        return int(row[0])

    def outbox_chat_done(self, source: str, external_id: str, done_chats: list[int]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE order_outbox SET done_chats = ? WHERE source = ? AND external_id = ?",
                (json.dumps(sorted(set(done_chats))), source, external_id),
            )
            conn.commit()

    def outbox_failed(
        self, source: str, external_id: str, *, error: str, next_attempt_at: datetime
    ) -> int:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE order_outbox
                SET attempts = attempts + 1, last_error = ?, next_attempt_at = ?
                WHERE source = ? AND external_id = ?
                """,
                (error[:200], next_attempt_at.astimezone(UTC).isoformat(timespec="seconds"), source, external_id),
            )
            row = conn.execute(
                "SELECT attempts FROM order_outbox WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
            conn.commit()
        return 0 if row is None else int(row[0])

    def outbox_complete(self, *, source: str, external_id: str, title: str, link: str, price: str) -> bool:
        """Marks the order seen and drops it from the queue in one transaction."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO seen_orders (source, external_id, title, link, price, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source, external_id, title, link, price, datetime.now(tz=UTC).isoformat()),
            )
            conn.execute(
                "DELETE FROM order_outbox WHERE source = ? AND external_id = ?",
                (source, external_id),
            )
            conn.commit()
            return cursor.rowcount == 1

    def rejection_report(self, now: datetime) -> dict:
        current = now.astimezone(UTC)
        cutoff = (current - timedelta(days=30)).isoformat(timespec="seconds")
        with self._connect() as conn:
            self._prune_rejections(conn, current)
            conn.commit()
            counts = conn.execute(
                """
                SELECT reason, COUNT(*) AS total
                FROM rejected_orders
                WHERE created_at >= ?
                GROUP BY reason
                """,
                (cutoff,),
            ).fetchall()
            samples = conn.execute(
                """
                SELECT title FROM rejected_orders
                WHERE reason = 'no_profile_match' AND created_at >= ?
                ORDER BY created_at DESC
                LIMIT 15
                """,
                (cutoff,),
            ).fetchall()
        return {
            "counts": {str(row["reason"]): int(row["total"]) for row in counts},
            "no_profile_titles": [str(row["title"]) for row in samples],
        }

    def save_snapshot(
        self,
        *,
        callback_key: str,
        external_id: str,
        source: str,
        title: str,
        description: str,
        link: str,
        price: str,
        user_id: int | None,
        username: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO order_snapshots (
                    callback_key, external_id, source, title, description, link, price, user_id, username
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(callback_key) DO UPDATE SET
                    external_id = excluded.external_id,
                    source = excluded.source,
                    title = excluded.title,
                    description = excluded.description,
                    link = excluded.link,
                    price = excluded.price,
                    user_id = excluded.user_id,
                    username = excluded.username
                """,
                (callback_key, external_id, source, title, description, link, price, user_id, username),
            )
            conn.commit()

    def snapshot(self, callback_key: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM order_snapshots WHERE callback_key = ?",
                (callback_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def save_feedback(
        self,
        *,
        order_id: str,
        verdict: str,
        reason: str | None,
        created_at: str,
        user_id: int | None,
        username: str,
        price_rub: int | None,
        title: str,
        description: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO order_feedback (
                    order_id, verdict, reason, created_at, user_id, username, price_rub, title, description
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    verdict = excluded.verdict,
                    reason = excluded.reason,
                    created_at = excluded.created_at,
                    user_id = excluded.user_id,
                    username = excluded.username,
                    price_rub = excluded.price_rub,
                    title = excluded.title,
                    description = excluded.description
                """,
                (order_id, verdict, reason, created_at, user_id, username, price_rub, title, description),
            )
            conn.execute("DELETE FROM order_feedback_reasons WHERE order_id = ?", (order_id,))
            if reason:
                conn.execute(
                    "INSERT INTO order_feedback_reasons (order_id, reason) VALUES (?, ?)", (order_id, reason)
                )
            conn.commit()

    def set_feedback_reason(self, order_id: str, reason: str) -> bool:
        return self.set_feedback_reasons(order_id, "junk", [reason])

    def set_feedback_reasons(self, order_id: str, verdict: str, reasons: list[str]) -> bool:
        """Replace the reasons of a rating with this verdict; order_feedback.reason keeps the first one."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE order_feedback SET reason = ? WHERE order_id = ? AND verdict = ?",
                (reasons[0] if reasons else None, order_id, verdict),
            )
            if cursor.rowcount != 1:
                return False
            conn.execute("DELETE FROM order_feedback_reasons WHERE order_id = ?", (order_id,))
            conn.executemany(
                "INSERT OR IGNORE INTO order_feedback_reasons (order_id, reason) VALUES (?, ?)",
                [(order_id, reason) for reason in reasons],
            )
            conn.commit()
            return True

    def delete_feedback(self, order_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM order_feedback WHERE order_id = ?", (order_id,))
            conn.execute("DELETE FROM order_feedback_reasons WHERE order_id = ?", (order_id,))
            conn.commit()
            return cursor.rowcount == 1

    def feedback_since(self, since_iso: str) -> list[dict]:
        """Ratings with a `reasons` list; ratings older than multi-select fall back to their single reason."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM order_feedback WHERE created_at >= ? ORDER BY created_at",
                (since_iso,),
            ).fetchall()
            pairs = conn.execute("SELECT order_id, reason FROM order_feedback_reasons ORDER BY rowid").fetchall()
        by_order: dict[str, list[str]] = {}
        for pair in pairs:
            by_order.setdefault(str(pair["order_id"]), []).append(str(pair["reason"]))
        votes = []
        for row in rows:
            vote = dict(row)
            vote["reasons"] = by_order.get(str(vote["order_id"])) or ([vote["reason"]] if vote["reason"] else [])
            votes.append(vote)
        return votes

    def penalized_user_ids(self, since_iso: str, minimum: int) -> set[int]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT user_id
                FROM order_feedback
                WHERE verdict = 'junk' AND user_id IS NOT NULL AND created_at >= ?
                GROUP BY user_id
                HAVING COUNT(*) >= ?
                """,
                (since_iso, minimum),
            ).fetchall()
        return {int(row["user_id"]) for row in rows}

    def blacklist_add(self, pattern: str, *, source: str, added_at: str) -> str:
        cleaned = pattern.strip()
        if not cleaned:
            return "empty"
        with self._connect() as conn:
            existing = conn.execute("SELECT pattern FROM order_blacklist").fetchall()
            if any(str(row["pattern"]).casefold() == cleaned.casefold() for row in existing):
                return "exists"
            conn.execute(
                "INSERT INTO order_blacklist (pattern, added_at, source) VALUES (?, ?, ?)",
                (cleaned, added_at, source),
            )
            conn.commit()
        return "added"

    def blacklist_remove(self, pattern: str) -> bool:
        cleaned = pattern.strip()
        with self._connect() as conn:
            rows = conn.execute("SELECT id, pattern FROM order_blacklist").fetchall()
            matched = [int(row["id"]) for row in rows if str(row["pattern"]).casefold() == cleaned.casefold()]
            if not matched:
                return False
            conn.execute(
                f"DELETE FROM order_blacklist WHERE id IN ({','.join('?' for _ in matched)})",
                matched,
            )
            conn.commit()
        return True

    def blacklist_entries(self) -> list[tuple[str, str]]:
        """Raw (pattern, source) pairs, sorted like the list shown to the owner."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT pattern, source FROM order_blacklist ORDER BY pattern COLLATE NOCASE"
            ).fetchall()
        return [(str(row["pattern"]), str(row["source"])) for row in rows]

    def blacklist_patterns(self) -> list[str]:
        return [
            f"{pattern} ({'вручную' if source == 'manual' else 'из фидбэка'})"
            for pattern, source in self.blacklist_entries()
        ]

    def blacklist_needles(self) -> tuple[str, ...]:
        with self._connect() as conn:
            rows = conn.execute("SELECT pattern FROM order_blacklist ORDER BY id").fetchall()
        return tuple(str(row["pattern"]) for row in rows)

    def park_order(
        self,
        *,
        order_id: str,
        title: str,
        price: str,
        score: int,
        now: datetime,
        days: int,
    ) -> None:
        current = now.astimezone(UTC).isoformat(timespec="seconds")
        expires = (now.astimezone(UTC) + timedelta(days=days)).isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT expires_at FROM order_parked WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if row is not None and str(row["expires_at"]) > current:
                conn.execute(
                    "UPDATE order_parked SET title = ?, price = ?, score = ? WHERE order_id = ?",
                    (title, price, score, order_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO order_parked (order_id, title, price, score, parked_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(order_id) DO UPDATE SET
                        title = excluded.title,
                        price = excluded.price,
                        score = excluded.score,
                        parked_at = excluded.parked_at,
                        expires_at = excluded.expires_at
                    """,
                    (order_id, title, price, score, current, expires),
                )
            conn.commit()

    def parked_list(self, now: datetime) -> list[dict]:
        current = now.astimezone(UTC).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute("DELETE FROM order_parked WHERE expires_at <= ?", (current,))
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM order_parked ORDER BY score DESC, parked_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def clear_parked(self) -> int:
        with self._connect() as conn:
            count = conn.execute("DELETE FROM order_parked").rowcount
            conn.commit()
        return count

    def budget_override(self) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM order_overrides WHERE key = 'BUDGET_DROP_RUB'"
            ).fetchone()
        if row is None:
            return None
        return int(row["value"])

    def set_budget_override(self, value: int, *, suggestion_id: int, applied_at: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO order_overrides (key, value, suggestion_id, applied_at)
                VALUES ('BUDGET_DROP_RUB', ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    suggestion_id = excluded.suggestion_id,
                    applied_at = excluded.applied_at
                """,
                (str(value), suggestion_id, applied_at),
            )
            conn.commit()

    def dynamic_red_words(self) -> tuple[str, ...]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT word FROM order_title_red UNION SELECT word FROM order_dynamic_red ORDER BY word"
            ).fetchall()
        return tuple(str(row["word"]) for row in rows)

    def dynamic_green_words(self) -> dict[str, int]:
        with self._connect() as conn:
            return dict(conn.execute("SELECT word, weight FROM order_dynamic_green ORDER BY word"))

    def add_dynamic_green(self, word: str, weight: int, *, suggestion_id: int, added_at: str) -> None:
        with self._connect() as conn, conn:
            conn.execute(
                "INSERT INTO order_dynamic_green (word, weight, suggestion_id, added_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(word) DO NOTHING", (word, weight, suggestion_id, added_at),
            )

    def add_dynamic_red(self, word: str, *, suggestion_id: int, added_at: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO order_title_red (word, suggestion_id, added_at)
                VALUES (?, ?, ?)
                ON CONFLICT(word) DO UPDATE SET
                    suggestion_id = excluded.suggestion_id,
                    added_at = excluded.added_at
                """,
                (word, suggestion_id, added_at),
            )
            conn.commit()

    def insert_suggestion(self, *, kind: str, payload: str, created_at: str) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO order_suggestions (kind, payload, status, created_at)
                VALUES (?, ?, 'pending', ?)
                """,
                (kind, payload, created_at),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def find_suggestion(self, kind: str, payload: str, status: str, since_iso: str | None = None) -> dict | None:
        query = "SELECT * FROM order_suggestions WHERE kind = ? AND payload = ? AND status = ?"
        params: list[object] = [kind, payload, status]
        if since_iso is not None:
            query += " AND COALESCE(decided_at, created_at) >= ?"
            params.append(since_iso)
        query += " ORDER BY id DESC LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(query, params).fetchone()
        return dict(row) if row is not None else None

    def pending_suggestions(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM order_suggestions WHERE status = 'pending' ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def suggestion(self, suggestion_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM order_suggestions WHERE id = ?",
                (suggestion_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def delete_pending(self, suggestion_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM order_suggestions WHERE id = ? AND status = 'pending'",
                (suggestion_id,),
            )
            conn.commit()

    def set_suggestion_status(self, suggestion_id: int, status: str, decided_at: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE order_suggestions SET status = ?, decided_at = ? WHERE id = ?",
                (status, decided_at, suggestion_id),
            )
            conn.commit()
