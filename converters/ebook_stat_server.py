#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
电子书阅读统计接收端
Python 3.10+，仅使用标准库。

使用示例：
    python ebook_stat_server.py --selftest
    python ebook_stat_server.py --seed-demo
    python ebook_stat_server.py
    python ebook_stat_server.py --port 8899 --db ebook_stats.db
    EBOOK_STAT_TOKEN=<令牌> python ebook_stat_server.py
    python ebook_stat_server.py --token your-secret-token

鉴权（默认 fail-closed）：
    报表（GET /）、/api/summary、/api/events 与 POST /stat 全部需要令牌
    （Authorization: Bearer / X-Token / ?token= 三选一）。
    无令牌拒绝启动；仅本机调试可加 --allow-unauthenticated-local（限回环）。
    CORS 默认不开放；跨域上报页用 --cors-origins https://你的域名 白名单，
    不接受 "*"。

接口：
    POST /stat
    GET  /
    GET  /api/summary
    GET  /api/events?limit=100
    GET  /health
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import math
import os
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import uuid

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, quote, urlsplit


# ============================================================
# 全局配置
# ============================================================

DEFAULT_PORT = 8899
DEFAULT_DB = "ebook_stats.db"

MAX_BODY_SIZE = 64 * 1024
MAX_EVENTS_LIMIT = 1000
RATE_LIMIT = 600
RATE_WINDOW_SECONDS = 60
SOCKET_TIMEOUT_SECONDS = 15

BEIJING_TZ = timezone(timedelta(hours=8))

EVENT_TYPES = frozenset({
    "open",
    "heartbeat",
    "close",
    "unlock",
    "chapter_unlock",
})

EVENT_NAMES = {
    "open": "打开",
    "heartbeat": "心跳",
    "close": "关闭",
    "unlock": "整本解锁",
    "chapter_unlock": "章节解锁",
}

SQLITE_MAX_INTEGER = 9223372036854775807


# ============================================================
# 通用工具
# ============================================================

class ValidationError(ValueError):
    """上报数据不符合要求。"""


def now_ms() -> int:
    """返回当前 Unix 毫秒时间戳。"""
    return time.time_ns() // 1_000_000


def format_beijing_time(ts_ms: int) -> str:
    """毫秒时间戳转换为北京时间，避免浮点舍入导致跨秒。"""
    seconds = ts_ms // 1000
    dt = datetime.fromtimestamp(seconds, tz=BEIJING_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def log_error(message: str) -> None:
    """只记录错误，不打印正常请求。"""
    timestamp = format_beijing_time(now_ms())
    print(f"[{timestamp}] ERROR {message}", file=sys.stderr, flush=True)


def json_bytes(data: Any) -> bytes:
    """生成 UTF-8 JSON，禁止输出非标准的 NaN 和 Infinity。"""
    return json.dumps(
        data,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def reject_json_constant(value: str) -> None:
    """拒绝 JSON 标准之外的 NaN、Infinity 等值。"""
    raise ValidationError(f"非法 JSON 数值：{value}")


def escape(value: Any) -> str:
    """所有来自数据库或客户端的文本均进行 HTML 转义。"""
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def format_minutes(seconds: float | int | None) -> str:
    """阅读时长按秒存储，报表中按分钟展示。"""
    return f"{float(seconds or 0) / 60:.2f} 分钟"


def format_duration(seconds: float | int | None) -> str:
    """将秒数转换为便于阅读的时长。"""
    value = max(0, int(seconds or 0))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)

    if hours:
        return f"{hours}时{minutes:02d}分{secs:02d}秒"
    if minutes:
        return f"{minutes}分{secs:02d}秒"
    return f"{secs}秒"


def get_string(
    data: dict[str, Any],
    field: str,
    *,
    required: bool = False,
    max_length: int = 4096,
) -> str:
    """读取字符串字段，限制长度并检查 UTF-8 合法性。"""
    value = data.get(field)

    if value is None:
        if required:
            raise ValidationError(f"缺少字段：{field}")
        return ""

    if not isinstance(value, str):
        raise ValidationError(f"{field} 必须是字符串")

    if required and not value.strip():
        raise ValidationError(f"{field} 不能为空")

    if len(value) > max_length:
        raise ValidationError(f"{field} 长度超过限制")

    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError(f"{field} 包含非法 Unicode 字符") from exc

    return value


def get_identifier(
    data: dict[str, Any],
    field: str,
    *,
    max_length: int = 1024,
) -> str:
    """活动 ID 兼容字符串和整数。"""
    value = data.get(field)

    if value is None:
        return ""

    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)

    return get_string({field: value}, field, max_length=max_length)


def get_nonnegative_integer(
    data: dict[str, Any],
    field: str,
    *,
    required: bool = False,
) -> int | None:
    """读取非负整数，避免超出 SQLite INTEGER 范围。"""
    value = data.get(field)

    if value is None:
        if required:
            raise ValidationError(f"缺少字段：{field}")
        return None

    if isinstance(value, bool):
        raise ValidationError(f"{field} 必须是非负整数")

    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValidationError(f"{field} 必须是非负整数")
        value = int(value)

    if not isinstance(value, int):
        raise ValidationError(f"{field} 必须是非负整数")

    if value < 0 or value > SQLITE_MAX_INTEGER:
        raise ValidationError(f"{field} 超出允许范围")

    return value


def get_duration(data: dict[str, Any], field: str) -> float:
    """阅读时长以秒为单位，允许小数。"""
    value = data.get(field, 0)

    if value is None:
        return 0.0

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field} 必须是非负数字")

    try:
        result = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValidationError(f"{field} 数值无效") from exc

    if not math.isfinite(result) or result < 0:
        raise ValidationError(f"{field} 必须是非负有限数字")

    if result > SQLITE_MAX_INTEGER:
        raise ValidationError(f"{field} 超出允许范围")

    return result


def get_boolean(data: dict[str, Any], field: str) -> int:
    """将布尔字段转换为 SQLite 的 0/1。"""
    value = data.get(field, False)

    if value is None:
        return 0

    if isinstance(value, bool):
        return int(value)

    if isinstance(value, int) and value in (0, 1):
        return value

    raise ValidationError(f"{field} 必须是布尔值")


def parse_event(raw: str, ip: str, ua: str) -> dict[str, Any]:
    """
    解析并校验事件。

    raw 始终保存原始请求正文，不使用 json.dumps 重新序列化，
    因此未知字段、空格、换行及原始字段顺序都会保留。
    """
    try:
        data = json.loads(
            raw,
            parse_constant=reject_json_constant,
        )
    except (json.JSONDecodeError, RecursionError, OverflowError) as exc:
        raise ValidationError("JSON 格式错误") from exc
    except ValueError as exc:
        raise ValidationError("JSON 包含非法数值") from exc

    if not isinstance(data, dict):
        raise ValidationError("JSON 顶层必须是对象")

    event_type = get_string(
        data, "type", required=True, max_length=64
    )

    if event_type not in EVENT_TYPES:
        raise ValidationError("不支持的事件类型")

    ts_ms = get_nonnegative_integer(data, "ts", required=True)
    assert ts_ms is not None

    try:
        ts_iso = format_beijing_time(ts_ms)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValidationError("ts 时间戳超出允许范围") from exc

    chapter = get_nonnegative_integer(
        data,
        "chapter",
        required=(event_type == "chapter_unlock"),
    )

    return {
        "type": event_type,
        "book": get_string(
            data, "book", required=True, max_length=4096
        ),
        "buyer": get_string(
            data, "buyer", required=True, max_length=2048
        ),
        "sig": get_string(data, "sig", max_length=4096),
        "ts_ms": ts_ms,
        "ts_iso": ts_iso,
        "session_id": get_string(
            data, "sessionId", required=True, max_length=1024
        ),
        "page": get_string(data, "page", max_length=8192),
        "visible": get_string(data, "visible", max_length=128),
        "dur": get_duration(data, "dur"),
        "active_dur": get_duration(data, "activeDur"),
        "chapter": chapter,
        "activity_id": get_identifier(data, "activityId"),
        "reason": get_string(data, "reason", max_length=4096),
        "restored": get_boolean(data, "restored"),
        "ip": ip,
        "ua": ua,
        "raw": raw,
        "ref": get_string(data, "ref", max_length=64),
        "created_at": format_beijing_time(now_ms()),
    }


def merge_chapters(existing: str | None, incoming: str | None) -> str:
    """
    合并章节编号并去重，按数字大小排序。

    注册为 SQLite 自定义函数，在 UPSERT 的同一条 SQL 内完成更新，
    避免多线程读写之间丢失章节。
    """
    chapters: set[int] = set()

    for source in (existing, incoming):
        if not source:
            continue

        for item in source.split(","):
            item = item.strip()
            if item:
                chapters.add(int(item))

    return ",".join(str(item) for item in sorted(chapters))


# ============================================================
# SQLite 数据库
# ============================================================

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    type            TEXT NOT NULL,
    book            TEXT NOT NULL,
    buyer           TEXT NOT NULL,
    sig             TEXT NOT NULL DEFAULT '',
    ts_ms           INTEGER NOT NULL,
    ts_iso          TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    page            TEXT NOT NULL DEFAULT '',
    visible         TEXT NOT NULL DEFAULT '',
    dur             REAL NOT NULL DEFAULT 0,
    active_dur      REAL NOT NULL DEFAULT 0,
    chapter         INTEGER,
    activity_id     TEXT NOT NULL DEFAULT '',
    reason          TEXT NOT NULL DEFAULT '',
    restored        INTEGER NOT NULL DEFAULT 0,
    ip              TEXT NOT NULL DEFAULT '',
    ua              TEXT NOT NULL DEFAULT '',
    raw             TEXT NOT NULL,
    ref             TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_book_buyer
    ON events(book, buyer);
CREATE INDEX IF NOT EXISTS idx_events_session_id
    ON events(session_id);

CREATE INDEX IF NOT EXISTS idx_events_ts_ms
    ON events(ts_ms);

CREATE INDEX IF NOT EXISTS idx_events_type
    ON events(type);

CREATE INDEX IF NOT EXISTS idx_events_sig_buyer
    ON events(sig, buyer);

CREATE INDEX IF NOT EXISTS idx_events_buyer_type
    ON events(buyer, type);

CREATE TABLE IF NOT EXISTS sessions (
    session_id          TEXT PRIMARY KEY,
    book                TEXT NOT NULL,
    buyer               TEXT NOT NULL,
    sig                 TEXT NOT NULL DEFAULT '',
    first_ts            INTEGER NOT NULL,
    last_ts             INTEGER NOT NULL,
    max_dur             REAL NOT NULL DEFAULT 0,
    max_active_dur      REAL NOT NULL DEFAULT 0,
    event_count         INTEGER NOT NULL DEFAULT 0,
    unlocked            INTEGER NOT NULL DEFAULT 0,
    chapters_unlocked   TEXT NOT NULL DEFAULT '',
    ip                  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sessions_book_buyer
    ON sessions(book, buyer);

CREATE INDEX IF NOT EXISTS idx_sessions_buyer
    ON sessions(buyer);

CREATE INDEX IF NOT EXISTS idx_sessions_last_ts
    ON sessions(last_ts);
"""

INSERT_EVENT_SQL = """
INSERT INTO events (
    type,
    book,
    buyer,
    sig,
    ts_ms,
    ts_iso,
    session_id,
    page,
    visible,
    dur,
    active_dur,
    chapter,
    activity_id,
    reason,
    restored,
    ip,
    ua,
    raw,
    ref,
    created_at
) VALUES (
    :type,
    :book,
    :buyer,
    :sig,
    :ts_ms,
    :ts_iso,
    :session_id,
    :page,
    :visible,
    :dur,
    :active_dur,
    :chapter,
    :activity_id,
    :reason,
    :restored,
    :ip,
    :ua,
    :raw,
    :ref,
    :created_at
)
"""

UPSERT_SESSION_SQL = """
INSERT INTO sessions (
    session_id,
    book,
    buyer,
    sig,
    first_ts,
    last_ts,
    max_dur,
    max_active_dur,
    event_count,
    unlocked,
    chapters_unlocked,
    ip,
    ref
) VALUES (
    :session_id,
    :book,
    :buyer,
    :sig,
    :ts_ms,
    :ts_ms,
    :dur,
    :active_dur,
    1,
    :unlocked,
    :chapters_unlocked,
    :ip,
    :ref
)
ON CONFLICT(session_id) DO UPDATE SET
    first_ts = MIN(sessions.first_ts, excluded.first_ts),
    last_ts = MAX(sessions.last_ts, excluded.last_ts),

    max_dur = MAX(sessions.max_dur, excluded.max_dur),
    max_active_dur = MAX(
        sessions.max_active_dur,
        excluded.max_active_dur
    ),

    event_count = sessions.event_count + 1,

    unlocked = MAX(sessions.unlocked, excluded.unlocked),

    chapters_unlocked = CASE
        WHEN excluded.chapters_unlocked = ''
            THEN sessions.chapters_unlocked
        ELSE merge_chapters(
            sessions.chapters_unlocked,
            excluded.chapters_unlocked
        )
    END,

    sig = CASE
        WHEN sessions.sig = '' THEN excluded.sig
        ELSE sessions.sig
    END,

    ip = CASE
        WHEN sessions.ip = '' THEN excluded.ip
        ELSE sessions.ip
    END,

    ref = CASE
        WHEN sessions.ref = '' THEN excluded.ref
        ELSE sessions.ref
    END
"""

OVERVIEW_SQL = """
SELECT
    (SELECT COUNT(*) FROM events WHERE type = 'open')
        AS total_opens,

    (SELECT COUNT(DISTINCT buyer) FROM events)
        AS unique_readers,

    COUNT(*) AS unique_sessions,

    COALESCE(AVG(max_active_dur), 0)
        AS avg_active_seconds,

    COALESCE(SUM(unlocked), 0)
        AS unlocked_sessions,

    (SELECT COUNT(*) FROM events)
        AS total_events

FROM sessions
"""

BUYERS_SQL = """
WITH session_stats AS (
    SELECT
        buyer,
        COUNT(*) AS session_count,
        AVG(max_active_dur) AS avg_active_seconds,
        MAX(max_active_dur) AS max_active_seconds,
        MIN(first_ts) AS first_ts,
        MAX(last_ts) AS last_ts,
        SUM(unlocked) AS unlocked_sessions
    FROM sessions
    GROUP BY buyer
),
open_stats AS (
    SELECT
        buyer,
        COUNT(*) AS open_count
    FROM events
    WHERE type = 'open'
    GROUP BY buyer
),
chapter_stats AS (
    SELECT
        buyer,
        COUNT(*) AS chapters_unlocked
    FROM (
        SELECT DISTINCT buyer, book, chapter
        FROM events
        WHERE type = 'chapter_unlock'
          AND chapter IS NOT NULL
    )
    GROUP BY buyer
),
all_buyers AS (
    SELECT DISTINCT buyer FROM events
),
event_times AS (
    SELECT
        buyer,
        MIN(ts_ms) AS first_ts,
        MAX(ts_ms) AS last_ts
    FROM events
    GROUP BY buyer
)
SELECT
    b.buyer,
    COALESCE(o.open_count, 0) AS open_count,
    COALESCE(s.session_count, 0) AS session_count,
    COALESCE(s.avg_active_seconds, 0) AS avg_active_seconds,
    COALESCE(s.max_active_seconds, 0) AS max_active_seconds,
    COALESCE(c.chapters_unlocked, 0) AS chapters_unlocked,
    COALESCE(s.unlocked_sessions, 0) AS unlocked_sessions,
    t.first_ts AS first_ts,
    t.last_ts AS last_ts
FROM all_buyers AS b
LEFT JOIN session_stats AS s ON s.buyer = b.buyer
LEFT JOIN open_stats AS o ON o.buyer = b.buyer
LEFT JOIN chapter_stats AS c ON c.buyer = b.buyer
LEFT JOIN event_times AS t ON t.buyer = b.buyer
ORDER BY
    session_count DESC,
    open_count DESC,
    b.buyer ASC
"""

REFS_SQL = """
WITH session_stats AS (
    SELECT
        ref,
        COUNT(*) AS session_count,
        COUNT(DISTINCT buyer) AS unique_readers,
        AVG(max_active_dur) AS avg_active_seconds,
        MAX(max_active_dur) AS max_active_seconds,
        MIN(first_ts) AS first_ts,
        MAX(last_ts) AS last_ts
    FROM sessions
    WHERE ref <> ''
    GROUP BY ref
)
SELECT
    ref,
    session_count,
    unique_readers,
    avg_active_seconds,
    max_active_seconds,
    first_ts,
    last_ts
FROM session_stats
ORDER BY
    session_count DESC,
    unique_readers DESC,
    ref ASC
"""

BOOKS_SQL = """
WITH event_stats AS (
    SELECT
        book,
        SUM(CASE WHEN type = 'open' THEN 1 ELSE 0 END)
            AS open_count,
        COUNT(DISTINCT buyer) AS unique_readers
    FROM events
    GROUP BY book
),
session_stats AS (
    SELECT
        book,
        COUNT(*) AS session_count,
        AVG(max_active_dur) AS avg_active_seconds
    FROM sessions
    GROUP BY book
)
SELECT
    e.book,
    e.open_count,
    e.unique_readers,
    COALESCE(s.session_count, 0) AS session_count,
    COALESCE(s.avg_active_seconds, 0) AS avg_active_seconds
FROM event_stats AS e
LEFT JOIN session_stats AS s ON s.book = e.book
ORDER BY
    e.open_count DESC,
    e.unique_readers DESC,
    e.book ASC
"""

RECENT_EVENTS_SQL = """
SELECT
    id,
    type,
    book,
    buyer,
    ts_ms,
    ts_iso,
    session_id,
    page,
    visible,
    dur,
    active_dur,
    chapter,
    activity_id,
    reason,
    restored,
    ref,
    created_at
FROM events
ORDER BY ts_ms DESC, id DESC
LIMIT ?
"""

SIG_CONFLICT_SQL = """
WITH distinct_pairs AS (
    SELECT DISTINCT sig, buyer
    FROM events
    WHERE TRIM(sig) <> ''
),
conflicts AS (
    SELECT sig
    FROM distinct_pairs
    GROUP BY sig
    HAVING COUNT(*) > 1
)
SELECT
    p.sig,
    p.buyer
FROM distinct_pairs AS p
INNER JOIN conflicts AS c ON c.sig = p.sig
ORDER BY p.sig ASC, p.buyer ASC
"""

BULK_DISTRIBUTION_SQL = """
SELECT
    buyer,
    COUNT(*) AS session_count
FROM sessions
GROUP BY buyer
HAVING COUNT(*) > ?
ORDER BY session_count DESC, buyer ASC
"""

SHORT_READING_SQL = """
WITH event_flags AS (
    SELECT
        session_id,
        MAX(CASE WHEN type = 'open' THEN 1 ELSE 0 END)
            AS has_open,
        MAX(CASE WHEN type = 'close' THEN 1 ELSE 0 END)
            AS has_close
    FROM events
    WHERE type IN ('open', 'close')
    GROUP BY session_id
)
SELECT
    s.session_id,
    s.book,
    s.buyer,
    s.max_active_dur,
    s.first_ts,
    s.last_ts,
    f.has_close
FROM sessions AS s
INNER JOIN event_flags AS f ON f.session_id = s.session_id
WHERE f.has_open = 1
  AND s.max_active_dur < ?
ORDER BY s.last_ts DESC, s.session_id ASC
"""


class StatisticsDatabase:
    """
    共享 SQLite 连接，并使用可重入锁保护所有数据库操作。

    events 插入和 sessions 更新始终处于同一个事务：
    若任意一步失败，整个事务回滚，避免出现明细与汇总不一致。
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._closed = False

        self._conn = sqlite3.connect(
            db_path,
            timeout=15,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row

        try:
            with self._lock:
                self._conn.create_function(
                    "merge_chapters",
                    2,
                    merge_chapters,
                    deterministic=True,
                )
                self._conn.execute("PRAGMA busy_timeout = 15000")
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")
                self._conn.execute("PRAGMA foreign_keys = ON")
                self._conn.executescript(SCHEMA_SQL)
                # 2026-12-20 hermes99 加：旧库自动补 ref 列。
                # CREATE TABLE IF NOT EXISTS 不会给已存在的表加列，
                # 老版本建的库直接升级会因缺列插入失败。
                self._migrate_schema()
        except BaseException:
            self._conn.close()
            self._closed = True
            raise

    def _ensure_ref_column(self, table: str) -> bool:
        statements = {
            "events": "ALTER TABLE events ADD COLUMN ref TEXT NOT NULL DEFAULT ''",
            "sessions": "ALTER TABLE sessions ADD COLUMN ref TEXT NOT NULL DEFAULT ''",
        }
        if table not in statements:
            raise ValueError("未知统计表")
        if self._conn.execute(
            "SELECT 1 FROM pragma_table_info(?) WHERE name='ref'", (table,)
        ).fetchone():
            return False
        self._conn.execute(statements[table])
        return True

    def _migrate_schema(self) -> None:
        """幂等补列：只加缺失的列，不动已有数据。

        2026-12-20 hermes99 按 6.3 审计修：
        - 补列失败不能静默吞掉，否则旧表缺列后续 INSERT 才崩，且难定位
        - sessions.ref 也要回填（REFS_SQL 只查 sessions，不回填等于历史归因全丢）
        - 回填与补列放同一事务，失败一起回滚
        """
        added: dict[str, list[str]] = {}
        for table in ("events", "sessions"):
            if self._ensure_ref_column(table):
                added[table] = ["ref"]

        # 回填历史 ref。只在刚加列时做一次，但失败要能看见。
        if "ref" in added.get("events", []):
            try:
                self._conn.execute(
                    "UPDATE events SET ref = COALESCE("
                    "json_extract(raw, '$.ref'), '') "
                    "WHERE ref = '' AND json_valid(raw)")
            except sqlite3.Error as exc:
                # JSON1 扩展不可用时降级：不清空已有值，只记录
                print(f"[警告] events.ref 回填跳过: {exc}", file=sys.stderr)

        # sessions 按 session_id 从 events 取第一个非空 ref 回填
        if "ref" in added.get("sessions", []):
            try:
                self._conn.execute(
                    "UPDATE sessions SET ref = COALESCE(("
                    "  SELECT e.ref FROM events e "
                    "  WHERE e.session_id = sessions.session_id "
                    "    AND e.ref <> '' LIMIT 1), '') "
                    "WHERE ref = ''")
            except sqlite3.Error as exc:
                print(f"[警告] sessions.ref 回填跳过: {exc}", file=sys.stderr)

        self._conn.commit()

    @contextmanager
    def _transaction(
        self,
        *,
        write: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        """
        写事务提前获取写锁，读事务保证复杂报表来自同一份快照。
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("数据库连接已关闭")

            self._conn.execute(
                "BEGIN IMMEDIATE" if write else "BEGIN"
            )

            try:
                yield self._conn
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> StatisticsDatabase:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection,
        event: dict[str, Any],
    ) -> int:
        cursor = conn.execute(INSERT_EVENT_SQL, event)
        event_id = cursor.lastrowid

        session_values = dict(event)
        session_values["unlocked"] = int(event["type"] == "unlock")

        if event["type"] == "chapter_unlock":
            session_values["chapters_unlocked"] = str(event["chapter"])
        else:
            session_values["chapters_unlocked"] = ""

        # dur 和 activeDur 都是从本次打开开始累计的值。
        # 因此必须取最大值，而不是将各次心跳的时长相加。
        # 首末时间也使用 MIN/MAX，以容忍网络乱序。
        conn.execute(UPSERT_SESSION_SQL, session_values)

        assert event_id is not None
        return event_id

    def record_raw(
        self,
        raw: str,
        ip: str = "",
        ua: str = "",
    ) -> int:
        """接收原始 JSON 文本并原子写入事件和会话。"""
        event = parse_event(raw, ip, ua)

        with self._transaction(write=True) as conn:
            return self._insert_event(conn, event)

    def record_batch(
        self,
        events: list[dict[str, Any]],
    ) -> int:
        """批量插入已校验事件，供演示数据使用。"""
        with self._transaction(write=True) as conn:
            for event in events:
                self._insert_event(conn, event)

        return len(events)

    def get_session(
        self,
        session_id: str,
    ) -> dict[str, Any] | None:
        with self._transaction() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM sessions
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()

            return dict(row) if row is not None else None

    def get_raw_event(self, event_id: int) -> str | None:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT raw FROM events WHERE id = ?",
                (event_id,),
            ).fetchone()

            return row["raw"] if row is not None else None

    @staticmethod
    def _recent_events(
        conn: sqlite3.Connection,
        limit: int,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), MAX_EVENTS_LIMIT))
        rows = conn.execute(RECENT_EVENTS_SQL, (limit,)).fetchall()

        # raw、IP、UA 和完整签名保留在数据库中，
        # 不在公开的事件列表接口中直接暴露。
        return [dict(row) for row in rows]

    def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._transaction() as conn:
            return self._recent_events(conn, limit)

    @staticmethod
    def _build_summary(
        conn: sqlite3.Connection,
    ) -> dict[str, Any]:
        overview_row = conn.execute(OVERVIEW_SQL).fetchone()
        overview = dict(overview_row)

        overview["avg_active_seconds"] = round(
            float(overview["avg_active_seconds"]), 3
        )
        overview["avg_active_minutes"] = round(
            overview["avg_active_seconds"] / 60, 2
        )

        buyers: list[dict[str, Any]] = []

        for row in conn.execute(BUYERS_SQL):
            item = dict(row)

            item["avg_active_seconds"] = round(
                float(item["avg_active_seconds"]), 3
            )
            item["avg_active_minutes"] = round(
                item["avg_active_seconds"] / 60, 2
            )
            item["max_active_minutes"] = round(
                float(item["max_active_seconds"]) / 60, 2
            )
            item["first_visit"] = format_beijing_time(item["first_ts"])
            item["last_visit"] = format_beijing_time(item["last_ts"])

            buyers.append(item)

        books: list[dict[str, Any]] = []

        for row in conn.execute(BOOKS_SQL):
            item = dict(row)

            item["avg_active_seconds"] = round(
                float(item["avg_active_seconds"]), 3
            )
            item["avg_active_minutes"] = round(
                item["avg_active_seconds"] / 60, 2
            )

            books.append(item)

        # 2026-12-20 hermes99 加：按推荐人（?ref=）聚合，
        # 用来回答「谁分享的书、带来几个读者」。
        refs: list[dict[str, Any]] = []
        for row in conn.execute(REFS_SQL):
            item = dict(row)
            item["avg_active_seconds"] = round(
                float(item["avg_active_seconds"] or 0), 3)
            item["max_active_seconds"] = round(
                float(item["max_active_seconds"] or 0), 3)
            item["first_visit"] = format_beijing_time(item["first_ts"])
            item["last_visit"] = format_beijing_time(item["last_ts"])
            refs.append(item)

        # 必须根据 events 的原始 buyer、sig 组合排查异常，
        # 不能只看 sessions，否则同一会话内被改动的 buyer 会被遗漏。
        signatures: dict[str, list[str]] = {}

        for row in conn.execute(SIG_CONFLICT_SQL):
            signatures.setdefault(row["sig"], []).append(row["buyer"])

        sig_conflicts = [
            {
                "sig": sig,
                "buyers": buyer_names,
                "buyer_count": len(buyer_names),
                "message": "⚠ 水印被篡改/转卖",
            }
            for sig, buyer_names in signatures.items()
        ]

        bulk_distribution = []

        for row in conn.execute(BULK_DISTRIBUTION_SQL, (20,)):
            item = dict(row)
            item["message"] = "疑似批量分发"
            bulk_distribution.append(item)

        short_readings = []

        for row in conn.execute(SHORT_READING_SQL, (5,)):
            item = dict(row)
            item["first_visit"] = format_beijing_time(item["first_ts"])
            item["last_visit"] = format_beijing_time(item["last_ts"])
            item["has_close"] = bool(item["has_close"])
            item["message"] = "疑似机器扫描"
            short_readings.append(item)

        warnings = {
            "sig_conflicts": sig_conflicts,
            "bulk_distribution": bulk_distribution,
            "short_readings": short_readings,
            "total": (
                len(sig_conflicts)
                + len(bulk_distribution)
                + len(short_readings)
            ),
        }

        return {
            "generated_at": format_beijing_time(now_ms()),
            "timezone": "UTC+8",
            "overview": overview,
            "buyers": buyers,
            "books": books,
            "refs": refs,
            "warnings": warnings,
        }

    def summary(self) -> dict[str, Any]:
        with self._transaction() as conn:
            return self._build_summary(conn)

    def report_data(
        self,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """首页汇总和最近事件使用同一个数据库快照。"""
        with self._transaction() as conn:
            summary = self._build_summary(conn)
            events = self._recent_events(conn, 100)
            return summary, events


# ============================================================
# IP 滑动窗口限流
# ============================================================

class IPAddressRateLimiter:
    """
    精确滑动窗口限流。

    每个 IP 最多保留 600 个已允许请求的时间点。
    使用 monotonic 时钟，避免系统时间校准影响限流。
    """

    def __init__(
        self,
        limit: int = RATE_LIMIT,
        window: float = RATE_WINDOW_SECONDS,
    ) -> None:
        self.limit = limit
        self.window = window

        self._lock = threading.Lock()
        self._requests: dict[str, deque[float]] = {}
        self._last_cleanup = time.monotonic()

    def _cleanup(self, current: float) -> None:
        if current - self._last_cleanup < self.window:
            return

        cutoff = current - self.window

        expired_ips = [
            ip
            for ip, timestamps in self._requests.items()
            if not timestamps or timestamps[-1] <= cutoff
        ]

        for ip in expired_ips:
            del self._requests[ip]

        self._last_cleanup = current

    def allow(self, ip: str) -> tuple[bool, int]:
        with self._lock:
            current = time.monotonic()
            self._cleanup(current)

            cutoff = current - self.window
            timestamps = self._requests.setdefault(ip, deque())

            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= self.limit:
                retry_after = max(
                    1,
                    math.ceil(timestamps[0] + self.window - current),
                )
                return False, retry_after

            timestamps.append(current)
            return True, 0


# ============================================================
# HTML 报表
# ============================================================

REPORT_CSS = """
:root {
    color-scheme: light;
    --background: #f3f6fb;
    --surface: #ffffff;
    --text: #18243b;
    --muted: #738198;
    --border: #e5eaf2;
    --primary: #315edb;
    --green: #078565;
    --orange: #b46a08;
    --red: #c43943;
}

* {
    box-sizing: border-box;
}

body {
    margin: 0;
    background: var(--background);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI",
        "PingFang SC", "Microsoft YaHei", Arial, sans-serif;
    font-size: 14px;
    line-height: 1.6;
}

main {
    width: min(1440px, 96%);
    margin: 0 auto;
    padding: 30px 0 45px;
}

header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 20px;
    flex-wrap: wrap;
    margin-bottom: 24px;
}

h1 {
    margin: 0;
    font-size: 28px;
    letter-spacing: -0.4px;
}

h2 {
    margin: 0;
    font-size: 18px;
}

h3 {
    margin: 0;
    font-size: 15px;
}

.subtitle {
    margin-top: 5px;
    color: var(--muted);
    font-size: 13px;
}

.actions {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
}

.button {
    display: inline-block;
    padding: 9px 16px;
    color: var(--primary);
    text-decoration: none;
    border: 1px solid #d5def8;
    border-radius: 8px;
    background: #fff;
    font-weight: 600;
}

.button.primary {
    background: var(--primary);
    color: white;
    border-color: var(--primary);
}

.button:hover {
    filter: brightness(0.96);
}

.cards {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 16px;
    margin-bottom: 22px;
}

.card, .panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    box-shadow: 0 3px 9px rgba(24, 36, 59, 0.025);
}

.card {
    padding: 20px;
    min-width: 0;
}

.card-label {
    color: var(--muted);
    font-size: 13px;
    font-weight: 500;
}

.card-value {
    font-size: clamp(23px, 2.5vw, 34px);
    font-weight: 750;
    margin: 7px 0 3px;
    line-height: 1.35;
    font-variant-numeric: tabular-nums;
    overflow-wrap: anywhere;
}

.card-value.blue {
    color: var(--primary);
}

.card-value.green {
    color: var(--green);
}

.card-desc {
    font-size: 12px;
    color: var(--muted);
}

.panel {
    margin-bottom: 22px;
    overflow: hidden;
}

.panel-head {
    padding: 19px 22px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    border-bottom: 1px solid var(--border);
}

.panel-note {
    color: var(--muted);
    font-size: 12px;
    margin-top: 4px;
}

.count {
    font-size: 12px;
    color: var(--primary);
    background: #edf2ff;
    border-radius: 15px;
    padding: 4px 11px;
    white-space: nowrap;
}

.table-wrap {
    overflow-x: auto;
    max-width: 100%;
}

table {
    width: 100%;
    border-collapse: collapse;
    text-align: left;
    font-size: 13px;
    font-variant-numeric: tabular-nums;
}

th {
    padding: 13px 17px;
    background: #f8fafd;
    color: #627087;
    white-space: nowrap;
    font-weight: 600;
}

td {
    padding: 13px 17px;
    border-top: 1px solid #edf0f5;
    vertical-align: middle;
}

tbody tr:hover {
    background: #f8faff;
}

tbody tr:first-child td {
    border-top: none;
}

td.name {
    min-width: 120px;
    max-width: 300px;
    overflow-wrap: anywhere;
    font-weight: 600;
}

td.num, th.num {
    text-align: right;
    white-space: nowrap;
}

td.time {
    white-space: nowrap;
    color: #536177;
}

td.session {
    font-family: Consolas, Monaco, monospace;
    white-space: nowrap;
    color: #5e6b83;
}

td.emphasis {
    color: var(--primary);
    font-weight: 700;
}

td.empty {
    text-align: center;
    color: var(--muted);
    padding: 38px 12px;
}

.badge {
    display: inline-block;
    border-radius: 5px;
    padding: 3px 9px;
    white-space: nowrap;
    font-size: 12px;
    font-weight: 600;
}

.badge-open {
    background: #e9f1ff;
    color: #265bd0;
}

.badge-heartbeat {
    background: #e8f7f3;
    color: #087e65;
}

.badge-close {
    background: #edf0f5;
    color: #66748a;
}

.badge-unlock {
    background: #f1e9ff;
    color: #8241c2;
}

.badge-chapter_unlock {
    background: #fff1db;
    color: #a66100;
}

.warning-content {
    padding: 18px 22px;
}

.warning-block {
    border-radius: 10px;
    padding: 15px 17px;
    margin-bottom: 13px;
    border: 1px solid;
    overflow-wrap: anywhere;
}

.warning-block:last-child {
    margin-bottom: 0;
}

.warning-block.danger {
    border-color: #f4ced1;
    background: #fff5f5;
    color: #a8343d;
}

.warning-block.orange {
    border-color: #f6dfb9;
    background: #fff9ef;
    color: #985e13;
}

.warning-block.info {
    border-color: #d5e2fb;
    background: #f5f8ff;
    color: #355a9f;
}

.warning-block.success {
    border-color: #c7eade;
    background: #f1fbf7;
    color: #087c5d;
}

.warning-block ul {
    margin: 10px 0 0;
    padding-left: 21px;
    max-height: 330px;
    overflow-y: auto;
}

.warning-block li {
    margin: 6px 0;
}

.warning-note {
    margin: 10px 0 0;
    font-size: 12px;
    opacity: 0.88;
}

code {
    font-family: Consolas, Monaco, monospace;
    background: rgba(50, 70, 100, 0.06);
    border-radius: 4px;
    padding: 2px 5px;
    overflow-wrap: anywhere;
}

.notes {
    padding: 18px 22px;
    color: #69768d;
    font-size: 13px;
}

.notes ul {
    margin: 0;
    padding-left: 20px;
}

.notes li {
    margin-bottom: 5px;
}

footer {
    text-align: center;
    font-size: 12px;
    color: var(--muted);
    padding: 6px 10px;
}

@media (max-width: 1000px) {
    .cards {
        grid-template-columns: repeat(3, minmax(0, 1fr));
    }
}

@media (max-width: 650px) {
    main {
        width: 94%;
        padding-top: 18px;
    }

    h1 {
        font-size: 23px;
    }

    .cards {
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 10px;
    }

    .card {
        padding: 14px;
    }

    .panel-head {
        padding: 15px;
    }

    .warning-content {
        padding: 13px;
    }

    th, td {
        padding: 11px 13px;
    }

    .actions {
        width: 100%;
    }
}

@media print {
    body {
        background: #fff;
    }

    main {
        width: 100%;
    }

    .actions {
        display: none;
    }

    .panel, .card {
        box-shadow: none;
    }

    .table-wrap {
        overflow: visible;
    }

    .warning-block ul {
        max-height: none;
        overflow: visible;
    }
}
"""


def render_empty_row(columns: int, message: str = "暂无数据") -> str:
    return (
        f'<tr><td class="empty" colspan="{columns}">'
        f"{escape(message)}</td></tr>"
    )


def render_cards(overview: dict[str, Any]) -> str:
    cards = [
        (
            "总打开次数",
            f'{overview["total_opens"]:,}',
            "open 事件总数",
            "blue",
        ),
        (
            "独立读者数",
            f'{overview["unique_readers"]:,}',
            "按 buyer 去重",
            "",
        ),
        (
            "独立会话数",
            f'{overview["unique_sessions"]:,}',
            "按 sessionId 去重",
            "",
        ),
        (
            "平均阅读时长",
            f'{overview["avg_active_minutes"]:.2f}',
            "分钟 / 会话 · 活跃时长",
            "blue",
        ),
        (
            "完成解锁数",
            f'{overview["unlocked_sessions"]:,}',
            "完成整本解锁的会话",
            "green",
        ),
    ]

    parts = ['<section class="cards">']

    for label, value, description, color in cards:
        parts.append(
            f"""
            <div class="card">
                <div class="card-label">{escape(label)}</div>
                <div class="card-value {escape(color)}">
                    {escape(value)}
                </div>
                <div class="card-desc">{escape(description)}</div>
            </div>
            """
        )

    parts.append("</section>")
    return "".join(parts)


def render_buyers(buyers: list[dict[str, Any]]) -> str:
    rows = []

    for buyer in buyers:
        rows.append(
            f"""
            <tr>
                <td class="name">{escape(buyer["buyer"])}</td>
                <td class="num">{buyer["open_count"]:,}</td>
                <td class="num emphasis">{buyer["session_count"]:,}</td>
                <td class="num">
                    {format_minutes(buyer["avg_active_seconds"])}
                </td>
                <td class="num">
                    {format_duration(buyer["max_active_seconds"])}
                </td>
                <td class="num">{buyer["chapters_unlocked"]:,}</td>
                <td class="time">{escape(buyer["first_visit"])}</td>
                <td class="time">{escape(buyer["last_visit"])}</td>
            </tr>
            """
        )

    if not rows:
        rows.append(render_empty_row(8))

    return f"""
    <section class="panel">
        <div class="panel-head">
            <div>
                <h2>买家分析 · 分销视角</h2>
                <div class="panel-note">
                    按会话数降序排列，观察各买家标识下的访问规模和阅读深度。
                </div>
            </div>
            <span class="count">{len(buyers):,} 位买家</span>
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>买家</th>
                        <th class="num">打开次数</th>
                        <th class="num">会话数</th>
                        <th class="num">平均阅读时长</th>
                        <th class="num">最长阅读</th>
                        <th class="num">解锁章节数</th>
                        <th>首次访问</th>
                        <th>最近访问</th>
                    </tr>
                </thead>
                <tbody>
                    {''.join(rows)}
                </tbody>
            </table>
        </div>
    </section>
    """


def render_refs(refs: list[dict[str, Any]]) -> str:
    """2026-12-20 hermes99 加：按推荐人聚合的分销视角报表。"""
    rows = []

    for item in refs:
        rows.append(
            f"""
            <tr>
                <td class="name">{escape(item["ref"])}</td>
                <td class="num emphasis">{item["session_count"]:,}</td>
                <td class="num">{item["unique_readers"]:,}</td>
                <td class="num">
                    {format_minutes(item["avg_active_seconds"])}
                </td>
                <td class="num">
                    {format_duration(item["max_active_seconds"])}
                </td>
                <td class="time">{escape(item["first_visit"])}</td>
                <td class="time">{escape(item["last_visit"])}</td>
            </tr>
            """
        )

    if not rows:
        rows.append(render_empty_row(
            7, "暂无推荐人数据（分享链接需带 ?ref=推荐人ID）"))

    return f"""
    <section class="panel">
        <div class="panel-head">
            <div>
                <h2>推荐人分析 · 分销来源</h2>
                <div class="panel-note">
                    按 ?ref= 参数聚合，观察每位推荐人带来多少独立读者、
                    读者读得深不深。会话数高但独立读者低 = 同一人反复打开。
                </div>
            </div>
            <span class="count">{len(refs):,} 位推荐人</span>
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>推荐人</th>
                        <th class="num">带来会话</th>
                        <th class="num">独立读者</th>
                        <th class="num">平均阅读</th>
                        <th class="num">最长阅读</th>
                        <th>首次带来</th>
                        <th>最近带来</th>
                    </tr>
                </thead>
                <tbody>
                    {''.join(rows)}
                </tbody>
            </table>
        </div>
    </section>
    """


def render_books(books: list[dict[str, Any]]) -> str:
    rows = []

    for book in books:
        rows.append(
            f"""
            <tr>
                <td class="name">{escape(book["book"])}</td>
                <td class="num">{book["open_count"]:,}</td>
                <td class="num">{book["unique_readers"]:,}</td>
                <td class="num">
                    {format_minutes(book["avg_active_seconds"])}
                </td>
            </tr>
            """
        )

    if not rows:
        rows.append(render_empty_row(4))

    return f"""
    <section class="panel">
        <div class="panel-head">
            <div>
                <h2>书籍分析</h2>
                <div class="panel-note">
                    阅读时长按每个会话的最大活跃时长统计。
                </div>
            </div>
            <span class="count">{len(books):,} 本书</span>
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>书名</th>
                        <th class="num">打开次数</th>
                        <th class="num">独立读者</th>
                        <th class="num">平均时长</th>
                    </tr>
                </thead>
                <tbody>
                    {''.join(rows)}
                </tbody>
            </table>
        </div>
    </section>
    """


def render_warnings(warnings: dict[str, Any]) -> str:
    blocks = []

    conflicts = warnings["sig_conflicts"]

    if conflicts:
        items = []

        for conflict in conflicts:
            buyers = "、".join(
                escape(name) for name in conflict["buyers"]
            )

            items.append(
                f"""
                <li>
                    签名 <code>{escape(conflict["sig"])}</code>
                    同时出现在 {conflict["buyer_count"]} 个买家中：
                    <strong>{buyers}</strong>
                </li>
                """
            )

        blocks.append(
            f"""
            <div class="warning-block danger">
                <h3>⚠ 水印被篡改/转卖 · {len(conflicts):,} 组</h3>
                <ul>{''.join(items)}</ul>
                <p class="warning-note">
                    同一非空 sig 对应多个 buyer。
                    请核对原始订单和水印生成记录，异常匹配不等于已确认转卖。
                </p>
            </div>
            """
        )

    bulk = warnings["bulk_distribution"]

    if bulk:
        items = []

        for item in bulk:
            items.append(
                f"""
                <li>
                    <strong>{escape(item["buyer"])}</strong>
                    累计产生 {item["session_count"]:,} 个独立会话。
                </li>
                """
            )

        blocks.append(
            f"""
            <div class="warning-block orange">
                <h3>⚠ 疑似批量分发 · {len(bulk):,} 位买家</h3>
                <ul>{''.join(items)}</ul>
                <p class="warning-note">
                    同一 buyer 的累计会话数超过 20。
                    重复打开、更换设备和浏览器也可能产生多个会话。
                </p>
            </div>
            """
        )

    short_readings = warnings["short_readings"]

    if short_readings:
        items = []

        for item in short_readings:
            status = (
                "已关闭"
                if item["has_close"]
                else "未收到关闭事件，待观察"
            )

            items.append(
                f"""
                <li>
                    {escape(item["first_visit"])}
                    · <strong>{escape(item["buyer"])}</strong>
                    · 《{escape(item["book"])}》
                    · 会话 <code>{escape(item["session_id"][:8])}</code>
                    · 活跃 {float(item["max_active_dur"]):.2f} 秒
                    · {status}
                </li>
                """
            )

        blocks.append(
            f"""
            <div class="warning-block info">
                <h3>⚠ 疑似机器扫描 · {len(short_readings):,} 个会话</h3>
                <ul>{''.join(items)}</ul>
                <p class="warning-note">
                    已收到 open，但会话最大活跃时长不足 5 秒。
                    新打开的页面、快速退出或心跳尚未到达也可能符合此条件。
                </p>
            </div>
            """
        )

    if not blocks:
        blocks.append(
            """
            <div class="warning-block success">
                <h3>✓ 暂未发现符合规则的异常记录</h3>
            </div>
            """
        )

    return f"""
    <section class="panel">
        <div class="panel-head">
            <div>
                <h2>异常提示与水印溯源</h2>
                <div class="panel-note">
                    以下为规则匹配结果，用于辅助排查，不作为违规行为的确定证据。
                </div>
            </div>
            <span class="count">{warnings["total"]:,} 项提示</span>
        </div>
        <div class="warning-content">
            {''.join(blocks)}
        </div>
    </section>
    """


def render_recent_events(events: list[dict[str, Any]]) -> str:
    rows = []

    for event in events:
        event_type = event["type"]
        event_label = EVENT_NAMES.get(event_type, event_type)

        if (
            event_type == "chapter_unlock"
            and event["chapter"] is not None
        ):
            event_label = f'{event_label} · {event["chapter"]}'

        badge_type = (
            event_type if event_type in EVENT_TYPES else "close"
        )

        rows.append(
            f"""
            <tr>
                <td class="time">{escape(event["ts_iso"])}</td>
                <td>
                    <span class="badge badge-{badge_type}">
                        {escape(event_label)}
                    </span>
                </td>
                <td class="name">{escape(event["book"])}</td>
                <td class="name">{escape(event["buyer"])}</td>
                <td class="session">
                    {escape(event["session_id"][:8])}
                </td>
                <td class="num">{format_duration(event["dur"])}</td>
                <td class="num">
                    {format_duration(event["active_dur"])}
                </td>
            </tr>
            """
        )

    if not rows:
        rows.append(render_empty_row(7, "尚未收到任何上报事件"))

    return f"""
    <section class="panel">
        <div class="panel-head">
            <div>
                <h2>最近 100 条事件明细</h2>
                <div class="panel-note">
                    按客户端事件时间倒序排列，时间均为北京时间。
                </div>
            </div>
            <span class="count">显示 {len(events):,} 条</span>
        </div>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>时间（北京时间）</th>
                        <th>类型</th>
                        <th>书</th>
                        <th>买家</th>
                        <th>会话（前8位）</th>
                        <th class="num">总时长</th>
                        <th class="num">活跃时长</th>
                    </tr>
                </thead>
                <tbody>
                    {''.join(rows)}
                </tbody>
            </table>
        </div>
    </section>
    """


def render_report(
    summary: dict[str, Any],
    events: list[dict[str, Any]],
    token: str = "",
) -> str:
    overview = summary["overview"]
    suffix = ("?token=" + quote(token, safe="")) if token else ""
    events_suffix = ("&token=" + quote(token, safe="")) if token else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="referrer" content="no-referrer">
    <title>电子书阅读统计</title>
    <style>{REPORT_CSS}</style>
</head>
<body>
<main>
    <header>
        <div>
            <h1>电子书阅读统计</h1>
            <div class="subtitle">
                数据更新时间：{escape(summary["generated_at"])}
                （北京时间）
                · 累计 {overview["total_events"]:,} 条事件
            </div>
        </div>
        <div class="actions">
            <a class="button" href="/api/summary{suffix}">JSON 汇总</a>
            <a class="button" href="/api/events?limit=100{events_suffix}">事件数据</a>
            <a class="button primary" href="/{suffix}">刷新报表</a>
        </div>
    </header>

    {render_cards(overview)}

    {render_buyers(summary["buyers"])}

    {render_refs(summary.get("refs", []))}

    {render_warnings(summary["warnings"])}

    {render_books(summary["books"])}

    {render_recent_events(events)}

    <section class="panel">
        <div class="panel-head">
            <h2>统计口径说明</h2>
        </div>
        <div class="notes">
            <ul>
                <li>
                    打开次数：所有 type=open 的上报次数。
                </li>
                <li>
                    独立读者：按 buyer 去重，不代表经过身份验证的实际自然人数。
                </li>
                <li>
                    独立会话：按 sessionId 去重。
                    同一买家标识下的多个会话可用于观察传播规模，
                    但不能据此准确判断分享人数或接收者人数。
                </li>
                <li>
                    平均阅读时长：对各会话的最大 activeDur 求平均，
                    包含零活跃时长的会话，不累加心跳时长。
                </li>
                <li>
                    最长阅读：该买家所有会话中最大的活跃阅读时长。
                </li>
                <li>
                    解锁章节数：同一买家按书名和章节编号组合去重，
                    重复解锁同一本书的同一章节只计一次。
                </li>
                <li>
                    完成解锁数：收到过 unlock 事件的独立会话数。
                </li>
                <li>
                    时间来自客户端毫秒时间戳，统一转换为北京时间。
                    dur 和 activeDur 的单位按秒处理。
                </li>
                <li>
                    会话归属使用首次收到的书名和买家标识；
                    签名冲突检查使用全部原始事件中的 sig 和 buyer。
                </li>
            </ul>
        </div>
    </section>

    <footer>
        电子书阅读统计服务 · SQLite · UTC+8
    </footer>
</main>
</body>
</html>"""


# ============================================================
# HTTP 服务
# ============================================================

class EbookStatHTTPServer(ThreadingHTTPServer):
    """保存服务共享状态，并限制单个连接的等待时间。"""

    daemon_threads = False
    block_on_close = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(
        self,
        address: tuple[str, int],
        database: StatisticsDatabase,
        token: str | None,
        cors_origins: frozenset[str] = frozenset(),
        allow_unauthenticated: bool = False,
    ) -> None:
        self.database = database
        self.token = token
        self.cors_origins = cors_origins
        self.allow_unauthenticated = allow_unauthenticated
        self.rate_limiter = IPAddressRateLimiter()

        super().__init__(address, EbookStatRequestHandler)


class EbookStatRequestHandler(BaseHTTPRequestHandler):
    server: EbookStatHTTPServer

    protocol_version = "HTTP/1.1"
    server_version = "EbookStatServer/1.0"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(SOCKET_TIMEOUT_SECONDS)

    def log_message(self, format: str, *args: Any) -> None:
        # 禁止 BaseHTTPRequestHandler 打印每个正常请求。
        return

    def log_error(self, format: str, *args: Any) -> None:
        # 不打印完整请求路径，避免查询参数中的 token 进入日志。
        log_error(f"HTTP 连接异常，来源 IP：{self.client_address[0]}")

    def version_string(self) -> str:
        return self.server_version

    def end_headers(self) -> None:
        # CORS 只回显白名单 Origin（--cors-origins），默认不开放跨域。
        origin = self.headers.get("Origin", "")
        if origin and origin in self.server.cors_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Methods",
                "GET, HEAD, POST, OPTIONS",
            )
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, X-Token, Authorization",
            )
            self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))

            if self.close_connection:
                self.send_header("Connection", "close")

            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)

            self.end_headers()

            if self.command != "HEAD" and body:
                self.wfile.write(body)

        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def _send_json(
        self,
        status: int,
        data: Any,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._send_bytes(
            status,
            json_bytes(data),
            "application/json; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _send_html(self, document: str) -> None:
        self._send_bytes(
            200,
            document.encode("utf-8"),
            "text/html; charset=utf-8",
            extra_headers={
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    "style-src 'unsafe-inline'; "
                    "base-uri 'none'; "
                    "frame-ancestors 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    def _send_error_json(
        self,
        status: int,
        message: str,
        *,
        close: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if close:
            # 提前拒绝 POST 时可能仍有未读取的请求正文。
            # 关闭连接，避免其被解析为下一条 HTTP 请求。
            self.close_connection = True

        self._send_json(
            status,
            {"ok": False, "error": message},
            extra_headers=extra_headers,
        )

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        """将标准库内部生成的错误也转换为 JSON。"""
        default_message = self.responses.get(
            code, ("HTTP Error", "")
        )[0]

        self._send_error_json(
            code,
            default_message,
            close=True,
        )

    def _parse_target(self) -> tuple[str, dict[str, list[str]]]:
        try:
            parsed = urlsplit(self.path)
            query = parse_qs(
                parsed.query,
                keep_blank_values=True,
                max_num_fields=64,
                encoding="utf-8",
                errors="strict",
            )
        except (ValueError, UnicodeError) as exc:
            raise ValidationError("请求地址或查询参数无效") from exc

        return parsed.path, query

    def _token_valid(self, query: dict[str, list[str]]) -> bool:
        expected = self.server.token

        if expected is None:
            # 仅显式 --allow-unauthenticated-local（回环）才放行，默认拒绝。
            return self.server.allow_unauthenticated

        expected_bytes = expected.encode("utf-8")

        candidates = list(query.get("token", []))
        candidates.extend(self.headers.get_all("X-Token", []))
        for auth in self.headers.get_all("Authorization", []):
            if auth.startswith("Bearer "):
                candidates.append(auth[len("Bearer "):])

        valid = False

        for candidate in candidates:
            try:
                candidate_bytes = candidate.encode("utf-8")
            except UnicodeEncodeError:
                continue

            # 使用恒定时间比较，避免普通字符串比较的提前返回。
            matched = hmac.compare_digest(
                candidate_bytes,
                expected_bytes,
            )
            valid = valid or matched

        return valid

    def _read_body(self) -> str | None:
        """
        按 Content-Length 读取原始字节。

        不依据 Content-Type 决定是否解析 JSON，
        因而支持 no-cors 模式使用的 text/plain。
        """
        if self.headers.get_all("Transfer-Encoding"):
            self._send_error_json(
                400,
                "不支持 Transfer-Encoding，请使用 Content-Length",
                close=True,
            )
            return None

        content_lengths = self.headers.get_all("Content-Length", [])

        if not content_lengths:
            self._send_error_json(
                411,
                "缺少 Content-Length",
                close=True,
            )
            return None

        if len(content_lengths) != 1:
            self._send_error_json(
                400,
                "Content-Length 重复",
                close=True,
            )
            return None

        content_length = content_lengths[0].strip()

        if (
            not content_length
            or not content_length.isascii()
            or not content_length.isdecimal()
        ):
            self._send_error_json(
                400,
                "Content-Length 无效",
                close=True,
            )
            return None

        # 先去掉前导零并限制数字长度，避免解析超长整数。
        normalized_length = content_length.lstrip("0") or "0"

        if len(normalized_length) > len(str(MAX_BODY_SIZE)):
            self._send_error_json(
                413,
                "请求体超过 64KB",
                close=True,
            )
            return None

        length = int(normalized_length)

        if length > MAX_BODY_SIZE:
            self._send_error_json(
                413,
                "请求体超过 64KB",
                close=True,
            )
            return None

        if length == 0:
            self._send_error_json(
                400,
                "请求体不能为空",
                close=True,
            )
            return None

        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self._send_error_json(
                408,
                "读取请求体超时",
                close=True,
            )
            return None

        if len(body) != length:
            self._send_error_json(
                400,
                "请求体不完整",
                close=True,
            )
            return None

        try:
            return body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("请求体必须使用 UTF-8 编码") from exc

    def do_OPTIONS(self) -> None:
        # 预检不带 token，但只对白名单 Origin 放行。
        origin = self.headers.get("Origin", "")
        if origin and origin not in self.server.cors_origins:
            self._send_error_json(403, "跨域来源未授权", close=True)
            return
        try:
            if (
                self.headers.get("Content-Length", "0") != "0"
                or self.headers.get("Transfer-Encoding")
            ):
                self.close_connection = True

            self.send_response(204)

            if self.close_connection:
                self.send_header("Connection", "close")

            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        try:
            # GET/HEAD 正常情况下不携带正文。
            if (
                self.headers.get("Content-Length", "0") != "0"
                or self.headers.get("Transfer-Encoding")
            ):
                self.close_connection = True

            path, query = self._parse_target()

            if path == "/health":
                self._send_json(200, {"ok": True})
                return

            if path in ("/", "/api/summary", "/api/events"):
                allowed, retry_after = self.server.rate_limiter.allow(
                    self.client_address[0])
                if not allowed:
                    self._send_error_json(
                        429, "请求过于频繁，请稍后重试", close=True,
                        extra_headers={"Retry-After": str(retry_after)})
                    return
                if not self._token_valid(query):
                    self._send_error_json(
                        401, "需要有效令牌（Authorization: Bearer / X-Token / ?token=）",
                        close=True,
                        extra_headers={"WWW-Authenticate": "Bearer"})
                    return

            if path == "/":
                summary, events = self.server.database.report_data()
                document = render_report(
                    summary, events,
                    token=(query.get("token") or [""])[0])
                self._send_html(document)
                return

            if path == "/api/summary":
                summary = self.server.database.summary()
                self._send_json(200, summary)
                return

            if path == "/api/events":
                values = query.get("limit", ["100"])

                if len(values) != 1:
                    raise ValidationError("limit 参数重复")

                limit_text = values[0].strip()

                if (
                    not limit_text
                    or not limit_text.isascii()
                    or not limit_text.isdecimal()
                    or len(limit_text) > 10
                ):
                    raise ValidationError("limit 必须是正整数")

                limit = int(limit_text)

                if not 1 <= limit <= MAX_EVENTS_LIMIT:
                    raise ValidationError(
                        f"limit 必须在 1 到 {MAX_EVENTS_LIMIT} 之间"
                    )

                events = self.server.database.recent_events(limit)

                self._send_json(
                    200,
                    {
                        "ok": True,
                        "count": len(events),
                        "limit": limit,
                        "events": events,
                    },
                )
                return

            if path == "/stat":
                self._send_error_json(
                    405,
                    "请使用 POST 上报",
                    extra_headers={"Allow": "POST, OPTIONS"},
                )
                return

            self._send_error_json(404, "接口不存在")

        except ValidationError as exc:
            self._send_error_json(400, str(exc), close=True)

        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

        except Exception as exc:
            log_error(
                f"GET 请求处理失败，IP={self.client_address[0]}，"
                f"异常={type(exc).__name__}: {exc}"
            )
            self._send_error_json(
                500,
                "服务器内部错误",
                close=True,
            )

    def do_POST(self) -> None:
        # 不信任客户端自行提供的 X-Forwarded-For，
        # 默认以实际 TCP 对端地址进行限流和记录。
        ip = self.client_address[0]

        try:
            path, query = self._parse_target()

            if path != "/stat":
                self._send_error_json(
                    404,
                    "接口不存在",
                    close=True,
                )
                return

            allowed, retry_after = self.server.rate_limiter.allow(ip)

            if not allowed:
                self._send_error_json(
                    429,
                    "请求过于频繁，请稍后重试",
                    close=True,
                    extra_headers={
                        "Retry-After": str(retry_after),
                    },
                )
                return

            if not self._token_valid(query):
                self._send_error_json(
                    403,
                    "Token 校验失败",
                    close=True,
                )
                return

            raw = self._read_body()

            if raw is None:
                return

            ua = self.headers.get("User-Agent", "")[:8192]

            self.server.database.record_raw(
                raw=raw,
                ip=ip,
                ua=ua,
            )

            self._send_json(200, {"ok": True})

        except ValidationError as exc:
            # 只记录校验错误及 IP，不输出完整正文、签名或 token。
            log_error(f"上报解析失败，IP={ip}，原因={exc}")
            self._send_error_json(400, str(exc), close=True)

        except sqlite3.Error as exc:
            log_error(
                f"数据库写入失败，IP={ip}，"
                f"异常={type(exc).__name__}: {exc}"
            )
            self._send_error_json(
                500,
                "数据库写入失败",
                close=True,
            )

        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

        except Exception as exc:
            log_error(
                f"上报处理失败，IP={ip}，"
                f"异常={type(exc).__name__}: {exc}"
            )
            self._send_error_json(
                500,
                "服务器内部错误",
                close=True,
            )


# ============================================================
# 演示数据
# ============================================================

def seed_demo(database: StatisticsDatabase) -> int:
    """
    插入 3 个买家 × 2 本书 × 每个会话 5 条事件，共 30 条。

    每次执行生成新的 sessionId，演示数据追加而不覆盖旧记录。
    其中一组签名重复、一组活跃时长过短，用于展示异常提示。
    """
    buyers = [
        "演示买家_张三",
        "演示买家_李四",
        "演示买家_王五",
    ]

    books = [
        "演示书籍_高效阅读指南",
        "演示书籍_Python 实战笔记",
    ]

    reading_times = [
        (325, 280),
        (750, 630),
        (520, 410),
        (1140, 960),
        (245, 175),
        (3, 2),
    ]

    base_ts = now_ms() - 24 * 60 * 60 * 1000

    # 演示签名只用于模拟数据，不作为身份认证凭据。
    shared_demo_sig = hashlib.sha256(
        b"ebook-stat-shared-demo-watermark"
    ).hexdigest()

    events: list[dict[str, Any]] = []

    for buyer_index, buyer in enumerate(buyers):
        for book_index, book in enumerate(books):
            index = buyer_index * len(books) + book_index

            session_id = str(uuid.uuid4())
            activity_id = str(uuid.uuid4())
            start_ts = base_ts + index * 90 * 60 * 1000

            total_dur, active_dur = reading_times[index]

            if book_index == 0 and buyer_index in (0, 1):
                sig = shared_demo_sig
            else:
                sig = hashlib.sha256(
                    f"demo:{buyer}:{book}".encode("utf-8")
                ).hexdigest()

            common = {
                "book": book,
                "buyer": buyer,
                "sig": sig,
                "sessionId": session_id,
                "page": f"demo_book_{book_index + 1}.html",
                "restored": False,
                "visible": "visible",
                "demo": True,
            }

            event_specs = [
                {
                    "type": "open",
                    "elapsed": 0,
                    "active": 0,
                },
                {
                    "type": "heartbeat",
                    "elapsed": total_dur * 0.25,
                    "active": active_dur * 0.25,
                    "activityId": activity_id,
                },
                {
                    "type": "chapter_unlock",
                    "elapsed": total_dur * 0.50,
                    "active": active_dur * 0.50,
                    "chapter": buyer_index + 1,
                },
                {
                    "type": "unlock",
                    "elapsed": total_dur * 0.80,
                    "active": active_dur * 0.80,
                },
                {
                    "type": "close",
                    "elapsed": total_dur,
                    "active": active_dur,
                    "visible": "hidden",
                    "reason": "pagehide",
                },
            ]

            for spec in event_specs:
                payload = dict(common)

                elapsed = float(spec["elapsed"])
                active = float(spec["active"])

                payload.update(
                    {
                        "type": spec["type"],
                        "ts": start_ts + round(elapsed * 1000),
                        "dur": round(elapsed, 3),
                        "activeDur": round(active, 3),
                    }
                )

                for field in (
                    "activityId",
                    "chapter",
                    "visible",
                    "reason",
                ):
                    if field in spec:
                        payload[field] = spec[field]

                raw = json.dumps(
                    payload,
                    ensure_ascii=False,
                    allow_nan=False,
                )

                event = parse_event(
                    raw,
                    ip=f"192.0.2.{buyer_index + 10}",
                    ua="EbookStatDemo/1.0",
                )

                events.append(event)

    return database.record_batch(events)


# ============================================================
# 自检
# ============================================================

class SelfTest:
    """简单的自检结果收集器，每项明确打印 PASS 或 FAIL。"""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(
        self,
        name: str,
        condition: bool,
        detail: str = "",
    ) -> None:
        if condition:
            self.passed += 1
            print(f"[PASS] {name}")
        else:
            self.failed += 1
            suffix = f"：{detail}" if detail else ""
            print(f"[FAIL] {name}{suffix}")

    def equal(
        self,
        name: str,
        actual: Any,
        expected: Any,
    ) -> None:
        self.check(
            name,
            actual == expected,
            f"期望 {expected!r}，实际 {actual!r}",
        )

    def finish(self) -> int:
        total = self.passed + self.failed

        print("-" * 60)

        if self.failed == 0:
            print(f"全部通过：{self.passed}/{total} 项 PASS")
            return 0

        print(
            f"自检失败：共 {total} 项，"
            f"{self.passed} 项 PASS，{self.failed} 项 FAIL"
        )
        return 1


def run_selftest() -> int:
    """使用临时数据库执行自检，不启动 HTTP 服务。"""
    test = SelfTest()

    print("电子书阅读统计服务自检")
    print("-" * 60)

    try:
        with tempfile.TemporaryDirectory(
            prefix="ebook_stat_selftest_"
        ) as temp_dir:
            db_path = str(Path(temp_dir) / "selftest.db")

            with StatisticsDatabase(db_path) as database:
                empty_summary = database.summary()

                test.equal(
                    "空库初始化",
                    empty_summary["overview"]["total_events"],
                    0,
                )

                session_id = "9ebd5427-b692-41df-936e-072fbc1f18c0"
                base_ts = 1797752559398

                common = {
                    "book": "验收书",
                    "buyer": "买家_李四",
                    "sig": (
                        "e81cdf9155decb96a33e9c58f700f11a"
                        "77f606c54fc99a2d491d57b215cf84ea"
                    ),
                    "sessionId": session_id,
                    "page": "final_test.html",
                    "visible": "visible",
                    "restored": False,
                }

                samples = [
                    {
                        "type": "open",
                        "ts": base_ts,
                        "dur": 0,
                        "activeDur": 0,
                        "unknownField": {
                            "中文": "未知字段必须保留",
                            "values": [1, 2, 3],
                        },
                    },
                    {
                        "type": "heartbeat",
                        "ts": base_ts + 30_000,
                        "dur": 30,
                        "activeDur": 25,
                        "activityId": "activity-001",
                    },
                    {
                        "type": "chapter_unlock",
                        "ts": base_ts + 60_000,
                        "dur": 60,
                        "activeDur": 45,
                        "chapter": 3,
                    },
                    {
                        "type": "unlock",
                        "ts": base_ts + 90_000,
                        "dur": 90,
                        "activeDur": 70,
                    },
                    {
                        "type": "close",
                        "ts": base_ts + 120_000,
                        "dur": 120,
                        "activeDur": 90,
                        "visible": "hidden",
                        "reason": "pagehide",
                    },
                ]

                first_raw = ""
                first_event_id = 0

                for sample in samples:
                    payload = {**common, **sample}

                    # 特意使用带缩进和换行的 JSON，检查 raw 是否原样保存。
                    raw = json.dumps(
                        payload,
                        ensure_ascii=False,
                        indent=2,
                    )

                    event_id = database.record_raw(
                        raw,
                        ip="127.0.0.1",
                        ua="SelfTest/1.0",
                    )

                    if sample["type"] == "open":
                        first_raw = raw
                        first_event_id = event_id

                    test.check(
                        f'插入事件 {sample["type"]}',
                        event_id > 0,
                    )

                test.equal(
                    "raw 原始 JSON 及未知字段完整保留",
                    database.get_raw_event(first_event_id),
                    first_raw,
                )

                session = database.get_session(session_id)

                test.check("会话创建成功", session is not None)

                if session is None:
                    raise RuntimeError("会话没有成功创建")

                test.equal(
                    "会话事件数量",
                    session["event_count"],
                    5,
                )
                test.equal(
                    "会话首次访问时间",
                    session["first_ts"],
                    base_ts,
                )
                test.equal(
                    "会话最近访问时间",
                    session["last_ts"],
                    base_ts + 120_000,
                )
                test.equal(
                    "max_dur 取最大值而非累加",
                    session["max_dur"],
                    120,
                )
                test.equal(
                    "max_active_dur 取最大值而非累加",
                    session["max_active_dur"],
                    90,
                )
                test.equal(
                    "整本解锁标记",
                    session["unlocked"],
                    1,
                )
                test.equal(
                    "章节解锁记录",
                    session["chapters_unlocked"],
                    "3",
                )
                test.equal(
                    "会话书名",
                    session["book"],
                    "验收书",
                )
                test.equal(
                    "会话买家",
                    session["buyer"],
                    "买家_李四",
                )
                test.equal(
                    "会话 IP",
                    session["ip"],
                    "127.0.0.1",
                )

                summary = database.summary()
                overview = summary["overview"]

                test.equal(
                    "汇总：总事件数",
                    overview["total_events"],
                    5,
                )
                test.equal(
                    "汇总：总打开次数",
                    overview["total_opens"],
                    1,
                )
                test.equal(
                    "汇总：独立读者",
                    overview["unique_readers"],
                    1,
                )
                test.equal(
                    "汇总：独立会话",
                    overview["unique_sessions"],
                    1,
                )
                test.equal(
                    "汇总：平均活跃秒数",
                    overview["avg_active_seconds"],
                    90,
                )
                test.equal(
                    "汇总：平均阅读分钟数",
                    overview["avg_active_minutes"],
                    1.5,
                )
                test.equal(
                    "汇总：完成解锁数",
                    overview["unlocked_sessions"],
                    1,
                )
                test.equal(
                    "汇总：买家数量",
                    len(summary["buyers"]),
                    1,
                )
                test.equal(
                    "汇总：书籍数量",
                    len(summary["books"]),
                    1,
                )

                buyer = summary["buyers"][0]
                book = summary["books"][0]

                test.equal(
                    "买家：打开次数",
                    buyer["open_count"],
                    1,
                )
                test.equal(
                    "买家：独立会话数",
                    buyer["session_count"],
                    1,
                )
                test.equal(
                    "买家：平均阅读时长",
                    buyer["avg_active_seconds"],
                    90,
                )
                test.equal(
                    "买家：最长阅读",
                    buyer["max_active_seconds"],
                    90,
                )
                test.equal(
                    "买家：解锁章节数",
                    buyer["chapters_unlocked"],
                    1,
                )
                test.equal(
                    "书籍：独立读者数",
                    book["unique_readers"],
                    1,
                )
                test.equal(
                    "书籍：平均阅读时长",
                    book["avg_active_seconds"],
                    90,
                )
                test.equal(
                    "正常会话无异常提示",
                    summary["warnings"]["total"],
                    0,
                )

                recent = database.recent_events(100)

                test.equal(
                    "最近事件数量",
                    len(recent),
                    5,
                )
                test.equal(
                    "最近事件倒序",
                    recent[0]["type"],
                    "close",
                )
                test.equal(
                    "毫秒时间戳原样保留",
                    recent[-1]["ts_ms"],
                    base_ts,
                )
                test.equal(
                    "北京时间 UTC+8 转换",
                    format_beijing_time(0),
                    "1970-01-01 08:00:00",
                )
                test.equal(
                    "事件时间格式",
                    recent[-1]["ts_iso"],
                    format_beijing_time(base_ts),
                )
                test.equal(
                    "最近事件 limit 生效",
                    len(database.recent_events(2)),
                    2,
                )

                # 乱序事件不应导致会话首末时间错误或累计时长回退。
                duplicate_chapter = {
                    **common,
                    "type": "chapter_unlock",
                    "ts": base_ts + 15_000,
                    "dur": 15,
                    "activeDur": 10,
                    "chapter": 3,
                }

                database.record_raw(
                    json.dumps(duplicate_chapter, ensure_ascii=False)
                )

                additional_chapter = {
                    **duplicate_chapter,
                    "chapter": 1,
                    "ts": base_ts + 10_000,
                }

                database.record_raw(
                    json.dumps(additional_chapter, ensure_ascii=False)
                )

                session = database.get_session(session_id)

                if session is None:
                    raise RuntimeError("会话意外丢失")

                test.equal(
                    "章节追加、去重和数字排序",
                    session["chapters_unlocked"],
                    "1,3",
                )
                test.equal(
                    "乱序事件不降低 max_dur",
                    session["max_dur"],
                    120,
                )
                test.equal(
                    "乱序事件不降低 max_active_dur",
                    session["max_active_dur"],
                    90,
                )
                test.equal(
                    "乱序事件不回退最近访问时间",
                    session["last_ts"],
                    base_ts + 120_000,
                )
                test.equal(
                    "后续非解锁事件不撤销整本解锁",
                    session["unlocked"],
                    1,
                )
                test.equal(
                    "章节汇总跨事件去重",
                    database.summary()["buyers"][0]["chapters_unlocked"],
                    2,
                )

                # 第二个会话属于同一买家，验证按会话平均而非按事件平均。
                second_session = {
                    **common,
                    "sessionId": "selftest-second-session",
                    "type": "open",
                    "ts": base_ts + 180_000,
                    "dur": 0,
                    "activeDur": 0,
                }

                second_close = {
                    **second_session,
                    "type": "close",
                    "ts": base_ts + 240_000,
                    "dur": 60,
                    "activeDur": 30,
                }

                for payload in (second_session, second_close):
                    database.record_raw(
                        json.dumps(payload, ensure_ascii=False)
                    )

                summary = database.summary()

                test.equal(
                    "同一买家多个会话仍按一个读者统计",
                    summary["overview"]["unique_readers"],
                    1,
                )
                test.equal(
                    "多会话汇总数量",
                    summary["overview"]["unique_sessions"],
                    2,
                )
                test.equal(
                    "多会话平均活跃时长",
                    summary["overview"]["avg_active_seconds"],
                    60,
                )
                test.equal(
                    "多会话打开次数",
                    summary["overview"]["total_opens"],
                    2,
                )

                # 同一签名用于另一个买家，且会话活跃时间小于 5 秒。
                suspicious = {
                    **common,
                    "buyer": "买家_异常测试",
                    "sessionId": "selftest-suspicious-session",
                    "type": "open",
                    "ts": base_ts + 300_000,
                    "dur": 0,
                    "activeDur": 0,
                }

                database.record_raw(
                    json.dumps(suspicious, ensure_ascii=False)
                )

                warnings = database.summary()["warnings"]

                test.equal(
                    "发现同一签名对应多个买家",
                    len(warnings["sig_conflicts"]),
                    1,
                )
                test.equal(
                    "签名冲突买家数量",
                    warnings["sig_conflicts"][0]["buyer_count"],
                    2,
                )
                test.equal(
                    "发现短时打开会话",
                    len(warnings["short_readings"]),
                    1,
                )

                # 验证大于 20 个会话的严格阈值。
                for index in range(21):
                    payload = {
                        **common,
                        "buyer": "批量分发测试",
                        "sig": "selftest-bulk-signature",
                        "sessionId": f"bulk-session-{index}",
                        "type": "open",
                        "ts": base_ts + 400_000 + index * 1000,
                        "dur": 10,
                        "activeDur": 10,
                    }

                    database.record_raw(
                        json.dumps(payload, ensure_ascii=False)
                    )

                    if index == 19:
                        warnings = database.summary()["warnings"]
                        test.equal(
                            "20 个会话不触发批量分发提示",
                            len(warnings["bulk_distribution"]),
                            0,
                        )

                warnings = database.summary()["warnings"]

                test.equal(
                    "21 个会话触发批量分发提示",
                    len(warnings["bulk_distribution"]),
                    1,
                )
                test.equal(
                    "批量分发会话数",
                    warnings["bulk_distribution"][0]["session_count"],
                    21,
                )

                before_bad_events = database.summary()["overview"][
                    "total_events"
                ]

                bad_samples = [
                    ("错误 JSON", "{bad-json"),
                    ("非对象 JSON", "[]"),
                    (
                        "缺少 sessionId",
                        json.dumps(
                            {
                                "type": "open",
                                "book": "测试",
                                "buyer": "测试",
                                "ts": base_ts,
                            }
                        ),
                    ),
                    (
                        "未知事件类型",
                        json.dumps(
                            {
                                **common,
                                "type": "invalid_event",
                                "ts": base_ts,
                            }
                        ),
                    ),
                    (
                        "章节解锁缺少 chapter",
                        json.dumps(
                            {
                                **common,
                                "type": "chapter_unlock",
                                "ts": base_ts,
                            }
                        ),
                    ),
                    (
                        "负数活跃时长",
                        json.dumps(
                            {
                                **common,
                                "type": "open",
                                "ts": base_ts,
                                "activeDur": -1,
                            }
                        ),
                    ),
                    (
                        "非法时间戳",
                        json.dumps(
                            {
                                **common,
                                "type": "open",
                                "ts": "not-a-number",
                            }
                        ),
                    ),
                    (
                        "非法 NaN 数值",
                        '{"type":"open","dur":NaN}',
                    ),
                ]

                for name, raw in bad_samples:
                    rejected = False

                    try:
                        database.record_raw(raw)
                    except ValidationError:
                        rejected = True

                    test.check(f"拒绝{name}", rejected)

                test.equal(
                    "非法事件不污染数据库",
                    database.summary()["overview"]["total_events"],
                    before_bad_events,
                )

                # 确认外部输入在 HTML 中不会被当成标签执行。
                html_test_payload = {
                    **common,
                    "type": "open",
                    "buyer": "<script>alert(1)</script>",
                    "sig": "selftest-html-signature",
                    "sessionId": "selftest-html-session",
                    "ts": base_ts + 500_000,
                    "dur": 10,
                    "activeDur": 10,
                }

                database.record_raw(
                    json.dumps(html_test_payload, ensure_ascii=False)
                )

                report_summary, report_events = database.report_data()
                report = render_report(report_summary, report_events)

                test.check(
                    "HTML 报表成功生成",
                    "<!DOCTYPE html>" in report
                    and "电子书阅读统计" in report,
                )
                test.check(
                    "HTML 外部输入已转义",
                    "<script>alert(1)</script>" not in report
                    and "&lt;script&gt;alert(1)&lt;/script&gt;" in report,
                )
                test.check(
                    "JSON 汇总可序列化",
                    len(json_bytes(report_summary)) > 0,
                )

                persistent_count = report_summary["overview"][
                    "total_events"
                ]

            # 重复初始化同一数据库，验证建表和索引语句可重复执行。
            with StatisticsDatabase(db_path) as reopened:
                test.equal(
                    "重复启动及数据持久化",
                    reopened.summary()["overview"]["total_events"],
                    persistent_count,
                )

            demo_path = str(Path(temp_dir) / "demo.db")

            with StatisticsDatabase(demo_path) as demo_database:
                inserted = seed_demo(demo_database)
                demo_summary = demo_database.summary()

                test.equal(
                    "演示数据插入 30 条事件",
                    inserted,
                    30,
                )
                test.equal(
                    "演示数据 3 个买家",
                    demo_summary["overview"]["unique_readers"],
                    3,
                )
                test.equal(
                    "演示数据 2 本书",
                    len(demo_summary["books"]),
                    2,
                )
                test.equal(
                    "演示数据 6 个会话",
                    demo_summary["overview"]["unique_sessions"],
                    6,
                )
                test.equal(
                    "演示数据 6 次打开",
                    demo_summary["overview"]["total_opens"],
                    6,
                )
                test.equal(
                    "演示数据 6 次整本解锁",
                    demo_summary["overview"]["unlocked_sessions"],
                    6,
                )

            limiter = IPAddressRateLimiter(limit=600, window=60)

            allowed_count = sum(
                int(limiter.allow("192.0.2.1")[0])
                for _ in range(600)
            )

            test.equal(
                "单 IP 前 600 条请求允许通过",
                allowed_count,
                600,
            )

            allowed, retry_after = limiter.allow("192.0.2.1")

            test.check(
                "单 IP 第 601 条请求触发限流",
                not allowed and 1 <= retry_after <= 60,
            )

            test.check(
                "不同 IP 独立限流",
                limiter.allow("192.0.2.2")[0],
            )

    except Exception as exc:
        test.check(
            "自检执行过程中发生未预期异常",
            False,
            f"{type(exc).__name__}: {exc}",
        )

    return test.finish()


# ============================================================
# 命令行入口
# ============================================================

def parse_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("端口必须是整数") from exc

    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(
            "端口必须在 1 到 65535 之间"
        )

    return port


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="电子书阅读统计接收端（Python 3.10 标准库版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  python ebook_stat_server.py --selftest
  python ebook_stat_server.py --seed-demo
  python ebook_stat_server.py
  python ebook_stat_server.py --port 8899 --db ebook_stats.db
  python ebook_stat_server.py --host 0.0.0.0 --token your-secret-token

上报地址：
  http://127.0.0.1:8899/stat
  http://127.0.0.1:8899/stat?token=your-secret-token

说明：
  --selftest  使用临时数据库自检，不启动 HTTP 服务。
  --seed-demo 向指定数据库追加演示数据，然后启动 HTTP 服务。
  默认只监听本机；需要局域网访问时使用 --host 0.0.0.0。
  --token（或环境变量 EBOOK_STAT_TOKEN）保护报表、查询接口与 POST /stat；
  无令牌拒绝启动，仅本机调试可用 --allow-unauthenticated-local。
  CORS 默认关闭，跨域用 --cors-origins 白名单（不接受 *）。
  对外部署时请另外配置 HTTPS 与网络访问限制。
""",
    )

    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="监听地址，默认 127.0.0.1",
    )

    parser.add_argument(
        "--port",
        type=parse_port,
        default=DEFAULT_PORT,
        help=f"HTTP 监听端口，默认 {DEFAULT_PORT}",
    )

    parser.add_argument(
        "--db",
        default=DEFAULT_DB,
        help=f"SQLite 数据库路径，默认 {DEFAULT_DB}",
    )

    parser.add_argument(
        "--token",
        default=os.environ.get("EBOOK_STAT_TOKEN") or None,
        help="报表/查询/上报令牌（默认读环境变量 EBOOK_STAT_TOKEN）",
    )
    parser.add_argument(
        "--cors-origins",
        default=os.environ.get("EBOOK_STAT_CORS_ORIGINS", ""),
        help="CORS 白名单，逗号分隔的 https://域名（默认不开放，不接受 *）",
    )
    parser.add_argument(
        "--allow-unauthenticated-local",
        action="store_true",
        help="仅本机调试：无令牌启动（只允许回环监听）",
    )

    mode = parser.add_mutually_exclusive_group()

    mode.add_argument(
        "--selftest",
        action="store_true",
        help="使用临时数据库运行自检并退出",
    )

    mode.add_argument(
        "--seed-demo",
        action="store_true",
        help="追加 30 条演示事件，然后启动服务",
    )

    args = parser.parse_args()

    if args.token is not None and not args.token.strip():
        parser.error("--token 不能为空")

    if args.token is not None:
        try:
            args.token.encode("utf-8")
        except UnicodeEncodeError:
            parser.error("--token 包含非法 Unicode 字符")

    if not args.host.strip():
        parser.error("--host 不能为空")

    if not args.db.strip():
        parser.error("--db 不能为空")

    origins = set()
    for raw in args.cors_origins.split(","):
        origin = raw.strip().rstrip("/")
        if not origin:
            continue
        parsed = urlsplit(origin)
        if (origin == "*" or parsed.scheme not in ("http", "https")
                or not parsed.hostname or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment
                or parsed.username is not None):
            parser.error("--cors-origins 须为 http(s)://域名 白名单，不接受 *")
        origins.add(origin)
    args.cors_origin_set = frozenset(origins)

    if args.token is None and not args.allow_unauthenticated_local and not args.selftest:
        parser.error(
            "缺少令牌：设 EBOOK_STAT_TOKEN 或 --token；"
            "仅本机调试可用 --allow-unauthenticated-local")
    if args.allow_unauthenticated_local and args.host not in (
            "127.0.0.1", "localhost", "::1"):
        parser.error("--allow-unauthenticated-local 只允许回环监听")

    return args


def main() -> int:
    args = parse_arguments()

    if args.selftest:
        return run_selftest()

    database: StatisticsDatabase | None = None
    server: EbookStatHTTPServer | None = None

    try:
        database = StatisticsDatabase(args.db)

        if args.seed_demo:
            inserted = seed_demo(database)
            print(
                f"已追加演示数据：{inserted} 条事件"
                "（3 个买家 × 2 本书 × 5 条事件）",
                flush=True,
            )

        server = EbookStatHTTPServer(
            (args.host, args.port),
            database,
            args.token,
            cors_origins=args.cors_origin_set,
            allow_unauthenticated=args.allow_unauthenticated_local,
        )

        display_host = (
            "127.0.0.1"
            if args.host in ("0.0.0.0", "")
            else args.host
        )

        if args.db == ":memory:":
            display_db = ":memory:"
        else:
            display_db = str(Path(args.db).resolve())

        print("=" * 60)
        print("电子书阅读统计接收端已启动")
        print(f"监听地址：{args.host}:{args.port}")
        print(f"报表首页：http://{display_host}:{args.port}/")
        print(f"上报接口：http://{display_host}:{args.port}/stat")
        print(f"汇总接口：http://{display_host}:{args.port}/api/summary")
        print(
            f"事件接口：http://{display_host}:{args.port}"
            "/api/events?limit=100"
        )
        print(f"健康检查：http://{display_host}:{args.port}/health")
        print(f"数据库：{display_db}")
        print(
            "Token 鉴权（报表/查询/上报）："
            + ("已启用" if args.token is not None
               else "未启用（仅本机调试模式）")
        )
        print(
            "CORS 白名单："
            + (", ".join(sorted(args.cors_origin_set)) or "（不开放跨域）")
        )
        print("请求体上限：64KB")
        print("IP 限流：600 次 / 60 秒")
        print("统计时区：北京时间 UTC+8")
        print("报表访问：带令牌打开 /?token=<令牌>，或用 Authorization: Bearer 头。")
        print("按 Ctrl+C 停止服务")
        print("=" * 60, flush=True)

        server.serve_forever(poll_interval=0.5)

        return 0

    except KeyboardInterrupt:
        return 0

    except (OSError, sqlite3.Error, ValueError) as exc:
        log_error(f"服务启动或运行失败：{type(exc).__name__}: {exc}")
        return 1

    finally:
        # 先停止监听并等待正在处理的请求结束，再关闭数据库。
        if server is not None:
            server.server_close()

        if database is not None:
            database.close()


if __name__ == "__main__":
    sys.exit(main())