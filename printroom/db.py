"""SQLite 持久化与表结构。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB = os.environ.get("PRINTROOM_DB", "data/printroom.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS printers (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    position    INTEGER NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('draft', 'ready')),
    page_count  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    finalized_at TEXT
);

CREATE TABLE IF NOT EXISTS document_pages (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no     INTEGER NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    added_at    TEXT NOT NULL,
    PRIMARY KEY (document_id, page_no)
);

CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id   INTEGER NOT NULL UNIQUE REFERENCES documents(id),
    status        TEXT NOT NULL CHECK (status IN ('queued', 'printing', 'paused', 'jammed', 'stopped', 'completed')),
    page_count    INTEGER NOT NULL,
    total_sheets  INTEGER NOT NULL,
    next_sheet    INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    completed_at  TEXT
);

-- 一段打印任务：初始派单、卡纸停稳后的续单、急件占机，或急件结束后的插单续印。
CREATE TABLE IF NOT EXISTS print_segments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    kind             TEXT NOT NULL CHECK (kind IN ('initial', 'continuation', 'urgent', 'resume')),
    start_sheet      INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('active', 'jammed', 'stopped', 'completed', 'paused')),
    continued_from   INTEGER UNIQUE REFERENCES print_segments(id),
    -- 急件段指向被它打断而暂停的原单段；一个暂停段可能被多份急件接续引用，不做唯一约束。
    interrupts       INTEGER REFERENCES print_segments(id),
    created_at       TEXT NOT NULL,
    ended_at         TEXT,
    note             TEXT
);

-- 每一张纸的一次打印尝试。半张卡纸会留下 scrapped 记录，续印会新建一条尝试。
CREATE TABLE IF NOT EXISTS sheet_attempts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs(id),
    segment_id       INTEGER NOT NULL REFERENCES print_segments(id),
    sheet_no         INTEGER NOT NULL,
    printer_id       TEXT NOT NULL REFERENCES printers(id),
    front_page       INTEGER NOT NULL,
    back_page        INTEGER,
    required_back    INTEGER NOT NULL CHECK (required_back IN (0, 1)),
    front_printed    INTEGER NOT NULL DEFAULT 0 CHECK (front_printed IN (0, 1)),
    back_printed     INTEGER NOT NULL DEFAULT 0 CHECK (back_printed IN (0, 1)),
    status           TEXT NOT NULL CHECK (status IN ('in_progress', 'complete', 'scrapped')),
    scrap_reason     TEXT,
    started_at       TEXT NOT NULL,
    front_printed_at TEXT,
    back_printed_at  TEXT,
    ended_at         TEXT
);

-- 每台打印机同时只能有一段活动打印段，或一段待停稳的卡纸段。
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_printer
    ON print_segments(printer_id) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS ux_jammed_printer
    ON print_segments(printer_id) WHERE status = 'jammed';

-- 同一作业的同一张纸只允许有一条“完整出纸”记录，防止重复计数。
CREATE UNIQUE INDEX IF NOT EXISTS ux_complete_sheet
    ON sheet_attempts(job_id, sheet_no) WHERE status = 'complete';

-- 同一作业同时只有一张正在出纸的纸。
CREATE UNIQUE INDEX IF NOT EXISTS ux_in_progress_attempt
    ON sheet_attempts(job_id) WHERE status = 'in_progress';

CREATE INDEX IF NOT EXISTS ix_segments_job ON print_segments(job_id);
CREATE INDEX IF NOT EXISTS ix_segments_interrupts ON print_segments(interrupts);
CREATE INDEX IF NOT EXISTS ix_attempts_job ON sheet_attempts(job_id);
CREATE INDEX IF NOT EXISTS ix_attempts_segment ON sheet_attempts(segment_id);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 20000")
    return conn


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row["name"] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """v1 → v2：jobs/print_segments 的 CHECK 增加 paused，段类型增加 urgent/resume，
    并新增 interrupts 关联列。SQLite 改 CHECK 需重建表，在单事务内完成。

    注意：PRAGMA foreign_keys 在事务内是 no-op，必须在事务外切换；
    也不能用 executescript（它会先隐式 COMMIT）。
    """
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN")
    try:
        ddl = [
            """
            CREATE TABLE jobs_new (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id   INTEGER NOT NULL UNIQUE REFERENCES documents(id),
                status        TEXT NOT NULL CHECK (status IN ('queued', 'printing', 'paused', 'jammed', 'stopped', 'completed')),
                page_count    INTEGER NOT NULL,
                total_sheets  INTEGER NOT NULL,
                next_sheet    INTEGER NOT NULL DEFAULT 1,
                created_at    TEXT NOT NULL,
                started_at    TEXT,
                completed_at  TEXT
            )
            """,
            """
            INSERT INTO jobs_new
                SELECT id, document_id, status, page_count, total_sheets,
                       next_sheet, created_at, started_at, completed_at FROM jobs
            """,
            "DROP TABLE jobs",
            "ALTER TABLE jobs_new RENAME TO jobs",
            """
            CREATE TABLE print_segments_new (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id           INTEGER NOT NULL REFERENCES jobs(id),
                printer_id       TEXT NOT NULL REFERENCES printers(id),
                kind             TEXT NOT NULL CHECK (kind IN ('initial', 'continuation', 'urgent', 'resume')),
                start_sheet      INTEGER NOT NULL,
                status           TEXT NOT NULL CHECK (status IN ('active', 'jammed', 'stopped', 'completed', 'paused')),
                continued_from   INTEGER UNIQUE REFERENCES print_segments(id),
                interrupts       INTEGER REFERENCES print_segments(id),
                created_at       TEXT NOT NULL,
                ended_at         TEXT,
                note             TEXT
            )
            """,
            """
            INSERT INTO print_segments_new
                (id, job_id, printer_id, kind, start_sheet, status, continued_from,
                 created_at, ended_at, note)
                SELECT id, job_id, printer_id, kind, start_sheet, status, continued_from,
                       created_at, ended_at, note FROM print_segments
            """,
            "DROP TABLE print_segments",
            "ALTER TABLE print_segments_new RENAME TO print_segments",
            "DROP INDEX IF EXISTS ux_active_printer",
            "DROP INDEX IF EXISTS ux_jammed_printer",
            "DROP INDEX IF EXISTS ix_segments_job",
            "DROP INDEX IF EXISTS ix_attempts_segment",
            "CREATE UNIQUE INDEX ux_active_printer ON print_segments(printer_id) WHERE status = 'active'",
            "CREATE UNIQUE INDEX ux_jammed_printer ON print_segments(printer_id) WHERE status = 'jammed'",
            "CREATE INDEX ix_segments_job ON print_segments(job_id)",
            "CREATE INDEX ix_attempts_segment ON sheet_attempts(segment_id)",
        ]
        for stmt in ddl:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version = 2")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    # 外键重新打开后校验一次，避免迁移产生悬空引用。
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise sqlite3.IntegrityError("迁移后外键校验失败")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        # 旧版库（v1：表已存在但没有 interrupts 列）先迁移；全新库直接建表。
        if _table_exists(conn, "print_segments") and not _has_column(
            conn, "print_segments", "interrupts"
        ):
            _migrate_v1_to_v2(conn)
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT OR IGNORE INTO printers(id, name, position) VALUES (?, ?, ?)",
            [("P1", "一号机", 1), ("P2", "二号机", 2)],
        )
        conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()


@contextmanager
def transaction(db_path: str) -> Iterator[sqlite3.Connection]:
    """写事务；BEGIN IMMEDIATE 让并发请求串行化。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def reading(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()
