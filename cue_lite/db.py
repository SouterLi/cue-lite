"""SQLite storage for settings and movies."""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DEFAULT_ROOT_DIR = "/Cue影音"
DEFAULT_PANSOU_URL = "http://pansou:8888"

# Movie states
IDLE = "idle"  # 未加入同步列表
QUEUED = "queued"  # 已加入同步列表，等待搜索
SEARCHING = "searching"  # 正在搜索资源
NO_RESOURCE = "no_resource"  # 没找到合适的资源
TRANSFERRING = "transferring"  # 已提交夸克转存，等待完成
COMPLETED = "completed"  # 已入库（已验证文件）
EXISTS = "exists"  # 夸克网盘已有
FAILED = "failed"  # 失败，可重试

RESOURCE_FIELDS = ("share_url", "resource_name", "resource_size", "resource_resolution", "quark_task_id", "folder")

_MOVIE_COLUMNS = (
    "subject_id",
    "title",
    "year",
    "cover",
    "marked_date",
    "in_douban",
    "in_sync",
    "state",
    "message",
    "share_url",
    "resource_name",
    "resource_size",
    "resource_resolution",
    "quark_task_id",
    "folder",
    "quark_path",
    "next_search_at",
    "transfer_at",
    "quark_checked_at",
    "last_search",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS movies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    cover TEXT NOT NULL DEFAULT '',
    marked_date TEXT NOT NULL DEFAULT '',
    in_douban INTEGER NOT NULL DEFAULT 1,
    in_sync INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'idle',
    message TEXT NOT NULL DEFAULT '',
    share_url TEXT NOT NULL DEFAULT '',
    resource_name TEXT NOT NULL DEFAULT '',
    resource_size INTEGER NOT NULL DEFAULT 0,
    resource_resolution INTEGER NOT NULL DEFAULT 0,
    quark_task_id TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    quark_path TEXT NOT NULL DEFAULT '',
    next_search_at REAL NOT NULL DEFAULT 0,
    transfer_at REAL NOT NULL DEFAULT 0,
    quark_checked_at REAL NOT NULL DEFAULT 0,
    last_search REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    share_url TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT '',
    quark_task_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'transferring',
    message TEXT NOT NULL DEFAULT '',
    transfer_at REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
"""

_MANUAL_COLUMNS = ("title", "name", "share_url", "folder", "quark_task_id", "state", "message", "transfer_at")


def default_data_dir() -> Path:
    env = os.environ.get("CUE_LITE_DATA", "").strip()
    return Path(env) if env else Path("data")


class Store:
    def __init__(self, data_dir: str | os.PathLike):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "cue.db"
        with self._connect() as db:
            db.executescript(SCHEMA)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(movies)").fetchall()}
            if "transfer_at" not in columns:
                db.execute("ALTER TABLE movies ADD COLUMN transfer_at REAL NOT NULL DEFAULT 0")
            if "quark_checked_at" not in columns:
                db.execute("ALTER TABLE movies ADD COLUMN quark_checked_at REAL NOT NULL DEFAULT 0")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    # ---------- settings ----------

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def delete_setting(self, key: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM settings WHERE key=?", (key,))

    def root_dir(self) -> str:
        return self.get_setting("root_dir", "") or DEFAULT_ROOT_DIR

    def pansou_url(self) -> str:
        return self.get_setting("pansou_url", "") or os.environ.get("CUE_LITE_PANSOU_URL", DEFAULT_PANSOU_URL)

    # ---------- movies ----------

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict | None:
        return dict(row) if row else None

    def movies(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM movies WHERE in_douban=1 OR in_sync=1 OR state IN ('transferring','completed','exists') "
                "ORDER BY in_sync DESC, CASE state WHEN 'failed' THEN 0 WHEN 'transferring' THEN 1 WHEN 'queued' THEN 2 "
                "WHEN 'searching' THEN 3 WHEN 'no_resource' THEN 4 WHEN 'completed' THEN 5 WHEN 'exists' THEN 6 ELSE 7 END, "
                "updated DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def movie(self, movie_id: int) -> dict | None:
        with self._connect() as db:
            return self._row(db.execute("SELECT * FROM movies WHERE id=?", (movie_id,)).fetchone())

    def movie_by_subject(self, subject_id: str) -> dict | None:
        with self._connect() as db:
            return self._row(db.execute("SELECT * FROM movies WHERE subject_id=?", (subject_id,)).fetchone())

    def _validate_fields(self, fields: dict) -> None:
        allowed = set(_MOVIE_COLUMNS) | {"quark_path"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"非法字段: {sorted(bad)}")

    def update_movie(self, movie_id: int, **fields) -> dict | None:
        self._validate_fields(fields)
        if not fields:
            return self.movie(movie_id)
        fields["updated"] = time.time()
        with self._connect() as db:
            db.execute(
                "UPDATE movies SET " + ",".join(f"{k}=?" for k in fields) + " WHERE id=?",
                (*fields.values(), movie_id),
            )
            row = db.execute("SELECT * FROM movies WHERE id=?", (movie_id,)).fetchone()
        return self._row(row)

    def update_movie_if_state(self, movie_id: int, states: tuple[str, ...], **fields) -> dict | None:
        """Update only when the movie is still in one of `states`; returns None if it was not."""
        self._validate_fields(fields)
        fields["updated"] = time.time()
        placeholders = ",".join("?" for _ in states)
        assignments = ",".join(f"{k}=?" for k in fields)
        with self._connect() as db:
            cur = db.execute(
                f"UPDATE movies SET {assignments} WHERE id=? AND state IN ({placeholders})",
                (*fields.values(), movie_id, *states),
            )
            if cur.rowcount == 0:
                return None
            return self._row(db.execute("SELECT * FROM movies WHERE id=?", (movie_id,)).fetchone())

    def clear_exists(self, movie_id: int, message: str) -> dict | None:
        """Move an 'exists' movie back to queued (in sync) or idle (not in sync)."""
        now = time.time()
        with self._connect() as db:
            cur = db.execute(
                "UPDATE movies SET state = CASE WHEN in_sync=1 THEN 'queued' ELSE 'idle' END, "
                "message=?, next_search_at = CASE WHEN in_sync=1 THEN 0 ELSE next_search_at END, updated=? "
                "WHERE id=? AND state='exists'",
                (message, now, movie_id),
            )
            if cur.rowcount == 0:
                return None
            return self._row(db.execute("SELECT * FROM movies WHERE id=?", (movie_id,)).fetchone())

    def upsert_douban(self, items: list[dict]) -> int:
        """Sync the Douban wish list: present items become in_douban=1, missing ones in_douban=0."""
        now = time.time()
        with self._connect() as db:
            db.execute("UPDATE movies SET in_douban=0 WHERE in_douban=1")
            for item in items:
                existing = db.execute(
                    "SELECT id FROM movies WHERE subject_id=?", (item["subject_id"],)
                ).fetchone()
                if existing:
                    db.execute(
                        "UPDATE movies SET title=?, year=?, cover=?, marked_date=?, in_douban=1, updated=? WHERE id=?",
                        (
                            item.get("title") or "",
                            item.get("year"),
                            item.get("cover") or "",
                            item.get("marked_date") or "",
                            now,
                            existing["id"],
                        ),
                    )
                else:
                    db.execute(
                        "INSERT INTO movies(subject_id, title, year, cover, marked_date, in_douban, in_sync, state, "
                        "created, updated) VALUES(?,?,?,?,?,1,0,'idle',?,?)",
                        (
                            item["subject_id"],
                            item.get("title") or "",
                            item.get("year"),
                            item.get("cover") or "",
                            item.get("marked_date") or "",
                            now,
                            now,
                        ),
                    )
        return len(items)

    def add_to_sync(self, movie_id: int) -> dict | None:
        movie = self.movie(movie_id)
        if not movie:
            return None
        if movie["state"] in (COMPLETED, EXISTS, TRANSFERRING, QUEUED, SEARCHING):
            return self.update_movie(movie_id, in_sync=1)
        return self.update_movie(
            movie_id,
            in_sync=1,
            state=QUEUED,
            message="已加入同步列表，等待搜索",
            next_search_at=0,
            share_url="",
            resource_name="",
            resource_size=0,
            resource_resolution=0,
            quark_task_id="",
            folder="",
            quark_path="",
        )

    def remove_from_sync(self, movie_id: int) -> dict | None:
        movie = self.movie(movie_id)
        if not movie:
            return None
        if movie["state"] in (QUEUED, SEARCHING, NO_RESOURCE, FAILED):
            return self.update_movie(movie_id, in_sync=0, state=IDLE, message="", next_search_at=0)
        return self.update_movie(movie_id, in_sync=0)

    def retry(self, movie_id: int) -> dict | None:
        movie = self.movie(movie_id)
        if not movie:
            return None
        if movie["state"] not in (FAILED, NO_RESOURCE):
            raise ValueError("当前状态不需要重试")
        return self.update_movie(
            movie_id,
            state=QUEUED,
            message="已安排重新搜索",
            next_search_at=0,
            share_url="",
            resource_name="",
            resource_size=0,
            resource_resolution=0,
            quark_task_id="",
            folder="",
            quark_path="",
        )

    def claim_queued(self, now: float | None = None) -> dict | None:
        """Move the next due queued movie to 'searching' and return it."""
        now = time.time() if now is None else now
        with self._connect() as db:
            row = db.execute(
                "SELECT id FROM movies WHERE in_sync=1 AND state IN ('queued','no_resource') AND next_search_at<=? "
                "ORDER BY updated ASC LIMIT 1",
                (now,),
            ).fetchone()
            if not row:
                return None
            db.execute("UPDATE movies SET state='searching', updated=? WHERE id=?", (now, row["id"]))
            return self._row(db.execute("SELECT * FROM movies WHERE id=?", (row["id"],)).fetchone())

    def transferring(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM movies WHERE state='transferring' ORDER BY updated ASC").fetchall()
        return [dict(r) for r in rows]

    def unchecked_for_quark(self) -> list[dict]:
        """Movies outside the sync list that have not been checked against the Quark folder yet."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM movies WHERE in_sync=0 AND state IN ('idle','no_resource','failed') "
                "AND quark_checked_at<=0 ORDER BY updated DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def add_all_to_sync(self) -> int:
        """Add every movie that is neither in sync nor already in Quark to the sync list."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT id FROM movies WHERE in_sync=0 AND state IN ('idle','no_resource','failed')"
            ).fetchall()
        count = 0
        for row in rows:
            if self.add_to_sync(row["id"]):
                count += 1
        return count

    # ---------- manual transfer tasks ----------

    def create_manual_task(self, *, title: str, name: str, share_url: str, folder: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._connect() as db:
            cur = db.execute(
                "INSERT INTO manual_tasks(title, name, share_url, folder, quark_task_id, state, message, transfer_at, "
                "created, updated) VALUES(?,?,?,?,'','transferring','正在提交夸克转存',?,?,?)",
                (title, name, share_url, folder, now, now, now),
            )
            row = db.execute("SELECT * FROM manual_tasks WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def update_manual_task(self, task_id: int, **fields) -> dict | None:
        bad = set(fields) - set(_MANUAL_COLUMNS)
        if bad:
            raise ValueError(f"非法字段: {sorted(bad)}")
        if not fields:
            return self.manual_task(task_id)
        fields["updated"] = time.time()
        assignments = ",".join(f"{k}=?" for k in fields)
        with self._connect() as db:
            db.execute(f"UPDATE manual_tasks SET {assignments} WHERE id=?", (*fields.values(), task_id))
            row = db.execute("SELECT * FROM manual_tasks WHERE id=?", (task_id,)).fetchone()
        return self._row(row)

    def manual_task(self, task_id: int) -> dict | None:
        with self._connect() as db:
            return self._row(db.execute("SELECT * FROM manual_tasks WHERE id=?", (task_id,)).fetchone())

    def manual_tasks(self, limit: int = 20) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM manual_tasks ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def manual_task_by_share(self, share_url: str) -> dict | None:
        """Latest manual transfer for the same share link, if it is still running or already completed."""
        with self._connect() as db:
            return self._row(
                db.execute(
                    "SELECT * FROM manual_tasks WHERE share_url=? AND state IN ('transferring','completed') "
                    "ORDER BY id DESC LIMIT 1",
                    (share_url,),
                ).fetchone()
            )

    def transferring_manual(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM manual_tasks WHERE state='transferring' ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def reset_quark_check(self) -> None:
        """Invalidate previous Quark existence checks (after re-binding or changing the root folder)."""
        now = time.time()
        with self._connect() as db:
            db.execute(
                "UPDATE movies SET quark_checked_at=0, "
                "state=CASE WHEN state='exists' THEN 'idle' ELSE state END, "
                "message=CASE WHEN state='exists' THEN '' ELSE message END, "
                "quark_path=CASE WHEN state='exists' THEN '' ELSE quark_path END, updated=? "
                "WHERE in_sync=0 AND state IN ('idle','no_resource','failed','exists')",
                (now,),
            )
