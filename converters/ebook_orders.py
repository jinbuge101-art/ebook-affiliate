#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
ebook_orders.py
Python 3.10+。在线章节需已列入 requirements.txt 的 cryptography。

生产环境：
    EBOOK_PAY_SECRET       支付回调验签密钥
    EBOOK_ACT_SECRET       激活码、统计签名密钥
    EBOOK_ORDER_TOKEN      订单查询令牌

可选环境变量：
    EBOOK_AFF_DB           分销数据库，默认 aff.db
    EBOOK_HOLD_DAYS        退款观察期，默认 7
    EBOOK_PAYMENT_URL      外部支付表单接收地址
    EBOOK_BOOKS_FILE       商品配置 JSON 文件路径
    EBOOK_BOOK_DIR         电子书文件根目录，默认 books
    EBOOK_DOWNLOAD_TTL     下载链接有效秒数，默认 86400
    EBOOK_STAT_JSON        compact/default/ascii/compact-ascii
                           默认 compact

商品配置示例：
    {
        "AI员工与Agent工程化": {
            "title": "AI员工与Agent工程化",
            "amount_cents": 9900,
            "description": "一本关于 AI 工程化的电子书。",
            "file": "agent.html"
        }
    }

使用：
    python ebook_orders.py --db orders.db init
    python ebook_orders.py --db orders.db serve --port 8901
    python ebook_orders.py --db orders.db settle
    python ebook_orders.py --db orders.db order --order-ref O001
    python ebook_orders.py --db orders.db list --limit 20
    python ebook_orders.py --db orders.db selftest
    python ebook_orders.py --db orders.db sim-pay \
        --order-ref T1 --buyer u1 --book 测试书 --amount 9900 --ref alice

对接边界：
    1. 生产环境使用已有的 ebook_affiliate.AffiliateEngine。
    2. selftest 使用独立的 SQLite 分销契约测试实现，不访问生产数据库。
       导入 commercialize.py 的两个纯函数对照旧版。
    3. 两个独立 SQLite 数据库无法通过给出的 AffiliateEngine API 实现
       跨库原子事务。因此生产分销引擎必须以 order_ref 实现转换、释放、
       撤销操作的幂等性。
    4. 在线单校验原始签名报文并消费持久待办。旧签名只用于隔离自检。
    5. 订单服务仅供受控回环 HTTPS 代理访问，配置见在线版文档。
    6. init 和 selftest 不要求生产密钥；serve 和 sim-pay 必须配置密钥。
"""

from __future__ import annotations

import argparse
import activation_v2
import order_events
import online_reader
import ipaddress
from http.cookies import SimpleCookie
import contextlib
import hashlib
import hmac
import html
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import uuid

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, quote, urlencode, urlsplit


# ---------------------------------------------------------------------------
# 基础配置
# ---------------------------------------------------------------------------

BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

MAX_BODY_BYTES = 1024 * 1024
MAX_AMOUNT_CENTS = 10**15
SIGN_WINDOW_SECONDS = 300
SQLITE_TIMEOUT_SECONDS = 30

LOG = logging.getLogger("ebook_orders")


class ConfigError(Exception):
    """配置错误。"""


class APIError(Exception):
    """可以安全返回给客户端的业务错误。"""

    def __init__(
        self,
        status: int,
        code: str,
        message: str = "",
    ) -> None:
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message

    def payload(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": False,
            "error": self.code,
        }
        if self.message:
            result["message"] = self.message
        return result


class AffiliateError(Exception):
    """分销引擎调用失败。"""


class CommissionWithdrawnError(AffiliateError):
    """订单关联佣金已提现，需要人工处理。"""


class CreateOrderRateLimiter:
    """POST /api/create-order 滑动窗口限流（进程内）。

    未付款订单落库无成本门槛时，脚本可无限刷单填满订单库并污染分销统计。
    三档同时生效：单 IP、单 buyer_id、全局。阈值可用环境变量调整
    （EBOOK_CREATE_ORDER_IP_LIMIT / _BUYER_LIMIT / _GLOBAL_LIMIT，
    窗口 EBOOK_CREATE_ORDER_WINDOW 秒），0 表示关闭该档。
    多实例部署时每实例独立计数，全局档需在反代层另设。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        self._last_prune = 0.0

    @staticmethod
    def _limit(name: str, default: int) -> int:
        try:
            return max(0, int(os.environ.get(name, "") or default))
        except ValueError:
            return default

    def check(self, source_ip: str, buyer_id: str) -> int:
        """允许返回 0；超限返回 Retry-After 秒数。"""
        window = float(self._limit("EBOOK_CREATE_ORDER_WINDOW", 60) or 60)
        tiers = (
            ("ip:" + source_ip,
             self._limit("EBOOK_CREATE_ORDER_IP_LIMIT", 10)),
            ("buyer:" + buyer_id,
             self._limit("EBOOK_CREATE_ORDER_BUYER_LIMIT", 5)),
            ("global",
             self._limit("EBOOK_CREATE_ORDER_GLOBAL_LIMIT", 300)),
        )
        now = time.monotonic()
        with self._lock:
            if now - self._last_prune > window:
                self._last_prune = now
                for key in [k for k, v in self._hits.items()
                            if not v or v[-1] <= now - window]:
                    del self._hits[key]
            retry = 0
            for key, limit in tiers:
                if limit <= 0:
                    continue
                hits = [t for t in self._hits.get(key, [])
                        if t > now - window]
                self._hits[key] = hits
                if len(hits) >= limit:
                    retry = max(retry, int(hits[0] + window - now) + 1)
            if retry:
                return retry
            for key, limit in tiers:
                if limit > 0:
                    self._hits.setdefault(key, []).append(now)
            return 0



def now_bj() -> datetime:
    return datetime.now(BEIJING)


def format_time(value: datetime) -> str:
    return value.astimezone(BEIJING).strftime(TIME_FORMAT)


def now_text() -> str:
    return format_time(now_bj())


def unix_time() -> int:
    return time.time_ns() // 1_000_000_000


def json_text(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def print_json(value: Any) -> None:
    print(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
    )


def _drain_interval() -> int:
    """兜底重扫间隔（秒）。非法值一律回退 60，绝不让配置错误拖垮服务。"""
    raw = os.environ.get("EBOOK_DRAIN_INTERVAL")
    if raw is None or not str(raw).strip():
        return 60
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        LOG.warning("EBOOK_DRAIN_INTERVAL 非法(%r)，回退 60 秒", raw)
        return 60
    if not 10 <= value <= 3600:
        LOG.warning("EBOOK_DRAIN_INTERVAL 越界(%r)，回退 60 秒", raw)
        return 60
    return value


def env_int(
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default

    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数") from exc

    if not minimum <= value <= maximum:
        raise ConfigError(
            f"{name} 必须介于 {minimum} 和 {maximum} 之间"
        )

    return value


def required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip():
        raise ConfigError(f"缺少必要环境变量：{name}")
    return value


def secure_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(
        left.encode("utf-8"),
        right.encode("utf-8"),
    )


def valid_amount(value: Any) -> bool:
    # bool 是 int 的子类，必须显式剔除。
    return (
        type(value) is int
        and 0 < value <= MAX_AMOUNT_CENTS
    )


def money_text(amount_cents: int) -> str:
    # 不经过浮点数，避免金额精度问题。
    return f"{amount_cents // 100}.{amount_cents % 100:02d}"


@dataclass(frozen=True)
class Book:
    title: str
    amount_cents: int
    description: str
    filename: str
    edition: str = ""


def load_books(filename: str) -> dict[str, Book]:
    if not filename:
        return {}

    try:
        raw = Path(filename).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"商品配置读取失败：{exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError("商品配置必须是 JSON 对象")

    result: dict[str, Book] = {}

    for key, item in data.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError("商品标识不能为空")

        if not isinstance(item, dict):
            raise ConfigError(f"商品 {key} 配置必须是对象")

        amount = item.get("amount_cents")
        if not valid_amount(amount):
            raise ConfigError(f"商品 {key} 的金额无效")

        title = item.get("title", key)
        description = item.get("description", "")
        book_file = item.get("file", "")

        if not all(
            isinstance(v, str)
            for v in (title, description, book_file)
        ):
            raise ConfigError(f"商品 {key} 的文本字段无效")

        if book_file and Path(book_file).is_absolute():
            raise ConfigError(f"商品 {key} 的文件必须使用相对路径")

        edition = item.get("edition", "")
        if (not isinstance(edition, str) or len(edition) > 128
                or ("edition" in item and (not edition.strip() or not book_file))
                or (edition and edition != edition.strip())):
            raise ConfigError("在线商品必须指定有效的 edition 和章节文件")
        result[key] = Book(
            edition=edition,
            title=title,
            amount_cents=amount,
            description=description,
            filename=book_file,
        )

    return result


@dataclass(frozen=True)
class Config:
    db_path: str
    aff_db_path: str
    pay_secret: str = field(default="", repr=False)
    act_secret: str = field(default="", repr=False)
    order_token: str = field(default="", repr=False)
    hold_days: int = 7
    payment_url: str = ""
    books: dict[str, Book] = field(default_factory=dict)
    book_dir: Path = field(default_factory=lambda: Path("books"))
    download_ttl: int = 86400
    stat_json: str = "compact"
    # 后台设置库路径。必须与 admin_console.py --settings-db 指向同一个文件，
    # 否则后台改的费率/最低提现额，订单侧永远读不到（审计 P0）。
    settings_db_path: str = "admin_settings.db"
    channel: str = ""
    merchant: str = ""
    origin: str = ""
    key_path: str = ""
    key_id: str = "v1"
    content_key_path: str = ""
    refund_days: int | None = None
    offline_fixture: bool = False

    def activation_key(self) -> bytes:
        try:
            return activation_v2.load_key(self.key_path)
        except (OSError, ValueError) as exc:
            raise ConfigError("在线激活密钥不可用") from exc

    def content_key(self) -> bytes:
        try:
            key = activation_v2.load_key(self.content_key_path)
        except (OSError, ValueError) as exc:
            raise ConfigError("在线内容密钥不可用") from exc
        if hmac.compare_digest(key, self.activation_key()):
            raise ConfigError("内容和激活密钥须独立")
        return key

    @classmethod
    def from_env(
        cls,
        db_path: str,
        *,
        require_secrets: bool,
    ) -> "Config":
        if require_secrets:
            pay_secret = required_env("EBOOK_PAY_SECRET")
            act_secret = required_env("EBOOK_ACT_SECRET")
            order_token = required_env("EBOOK_ORDER_TOKEN")
        else:
            pay_secret = ""
            act_secret = ""
            order_token = ""

        payment_url = os.environ.get("EBOOK_PAYMENT_URL", "")
        if payment_url:
            parsed = urlsplit(payment_url)
            if (
                parsed.scheme != "https"
                or not parsed.netloc
                or parsed.username is not None
                or parsed.password is not None
            ):
                raise ConfigError("EBOOK_PAYMENT_URL 必须是合法的 HTTPS 地址")

        stat_json = os.environ.get("EBOOK_STAT_JSON", "compact")
        if stat_json not in {
            "compact",
            "default",
            "ascii",
            "compact-ascii",
        }:
            raise ConfigError("EBOOK_STAT_JSON 配置无效")

        return cls(
            db_path=db_path,
            aff_db_path=os.environ.get("EBOOK_AFF_DB", "aff.db"),
            channel=os.environ.get("EBOOK_CHANNEL", ""),
            merchant=os.environ.get("EBOOK_MERCHANT", ""),
            key_path=os.environ.get("EBOOK_V2_KEY", ""),
            key_id=os.environ.get("EBOOK_V2_KID", "v1"),
            content_key_path=os.environ.get("EBOOK_CONTENT_KEY", ""),
            origin=os.environ.get("EBOOK_READER_ORIGIN", ""),
            refund_days=(env_int("EBOOK_REFUND_DAYS", 0, 0, 36500)
                         if os.environ.get("EBOOK_REFUND_DAYS") else None),
            pay_secret=pay_secret,
            act_secret=act_secret,
            order_token=order_token,
            hold_days=env_int("EBOOK_HOLD_DAYS", 7, 0, 36500),
            payment_url=payment_url,
            books=load_books(os.environ.get("EBOOK_BOOKS_FILE", "")),
            book_dir=Path(
                os.environ.get("EBOOK_BOOK_DIR", "books")
            ).resolve(),
            download_ttl=env_int(
                "EBOOK_DOWNLOAD_TTL",
                86400,
                60,
                365 * 86400,
            ),
            stat_json=stat_json,
            settings_db_path=os.environ.get(
                "EBOOK_SETTINGS_DB", "admin_settings.db"
            ),
        )


# ---------------------------------------------------------------------------
# commercialize.py 兼容算法
# ---------------------------------------------------------------------------

def make_activation(
    buyer: str,
    book: str,
    secret: str,
) -> str:
    """
    与题目提供的 commercialize.py 实现逐字节一致。

    不对 buyer、book 做大小写转换、strip 或 Unicode 规范化，
    这些操作都会改变已发行激活码。
    """
    msg = f"{buyer}|{book}".encode("utf-8")
    return hmac.new(
        secret.encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()[:12].upper()


def stat_message(
    buyer: str,
    book: str,
    mode: str = "compact",
) -> bytes:
    """
    JSON 的空格和中文转义都会改变 HMAC 输入。

    默认使用 UTF-8、非 ASCII 转义、无多余空格。
    若已上线版本使用其他 json.dumps 参数，可显式配置对应模式。
    """
    data = ["stat-v1", buyer, book]

    if mode == "compact":
        text = json.dumps(
            data,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    elif mode == "default":
        text = json.dumps(data, ensure_ascii=False)
    elif mode == "ascii":
        text = json.dumps(data)
    elif mode == "compact-ascii":
        text = json.dumps(
            data,
            ensure_ascii=True,
            separators=(",", ":"),
        )
    else:
        raise ConfigError(f"未知统计签名 JSON 模式：{mode}")

    return text.encode("utf-8")


def make_stat_signature(
    buyer: str,
    book: str,
    secret: str,
    mode: str = "compact",
) -> str:
    msg = stat_message(buyer, book, mode)
    # 必须返回完整 64 位 hex：commercialize.py 的 make_stat_signature 返回的是
    # 完整 hexdigest()，书内嵌的 sig 也是 64 位。截断会让接收端签名校验全部失败。
    return hmac.new(
        secret.encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()


def make_pay_signature(
    order_ref: str,
    buyer_id: str,
    amount_cents: int,
    ts: int,
    secret: str,
    *,
    refund: bool = False,
) -> str:
    message = f"{order_ref}|{buyer_id}|{amount_cents}|{ts}"

    if refund:
        message = f"refund|{message}"

    return hmac.new(
        secret.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def make_download_signature(
    order_ref: str,
    expires: int,
    secret: str,
) -> str:
    # 使用独立的消息域，避免下载签名与其他业务签名混用。
    message = json_text(
        ["ebook-download-v1", order_ref, expires]
    ).encode("utf-8")

    return hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


# ---------------------------------------------------------------------------
# SQLite 数据库
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id            TEXT PRIMARY KEY,
    order_ref     TEXT NOT NULL UNIQUE,
    buyer_id      TEXT NOT NULL,
    buyer_name    TEXT NOT NULL DEFAULT '',
    book_key      TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    currency      TEXT NOT NULL DEFAULT 'CNY',
    ref_code      TEXT NOT NULL DEFAULT '',
    activation    TEXT NOT NULL,
    stat_sig      TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'paid',
    paid_at       TEXT NOT NULL,
    released_at   TEXT,
    refunded_at   TEXT,
    raw_payload   TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_buyer
    ON orders(buyer_id);

CREATE INDEX IF NOT EXISTS idx_orders_status
    ON orders(status);

CREATE INDEX IF NOT EXISTS idx_orders_ref
    ON orders(ref_code);

CREATE INDEX IF NOT EXISTS idx_orders_settle
    ON orders(status, paid_at);
"""


def connect_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path,
        timeout=SQLITE_TIMEOUT_SECONDS,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


@contextlib.contextmanager
def read_db(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect_db(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def write_db(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = connect_db(db_path)
    try:
        # 先取得写锁再判断订单是否存在。
        # 这样两个线程不会同时越过幂等检查并调用分销引擎。
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with read_db(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        try:
            conn.executescript(
                "BEGIN IMMEDIATE;\n"
                + SCHEMA + activation_v2.SCHEMA + order_events.SCHEMA
            )
            import ops_audit
            ops_audit.init_schema(conn, "orders")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def find_order(
    conn: sqlite3.Connection,
    order_ref: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM orders WHERE order_ref = ?",
        (order_ref,),
    ).fetchone()


def get_order(
    db_path: str,
    order_ref: str,
) -> dict[str, Any] | None:
    with read_db(db_path) as conn:
        row = find_order(conn, order_ref)
        return dict(row) if row is not None else None


def list_orders(
    db_path: str,
    limit: int,
) -> list[dict[str, Any]]:
    with read_db(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                id, order_ref, buyer_id, buyer_name, book_key,
                amount_cents, currency, ref_code, status,
                paid_at, released_at, refunded_at, created_at
            FROM orders
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# 分销引擎适配
# ---------------------------------------------------------------------------

def load_engine_config(settings_db_path: str) -> dict:
    """从后台 settings 库读费率/最低提现额。缺库或缺项时返回空 dict。

    这是费率唯一真源：后台、订单侧、结算守护必须都走这里。
    原来订单侧直接 AffiliateEngine(db_path=...) 不传 rates_bps，
    引擎回落默认 30%/10%/5%，而后台配的是 10%/3%/1%，
    同一笔 100 元订单佣金差 3 倍，客户对账必然对不上。
    """
    import sqlite3 as _sqlite3
    if not settings_db_path or not os.path.exists(settings_db_path):
        return {}
    cfg: dict = {}
    try:
        conn = _sqlite3.connect("file:%s?mode=ro" % settings_db_path, uri=True, timeout=5)
        try:
            conn.row_factory = _sqlite3.Row
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        finally:
            conn.close()
    except _sqlite3.Error as exc:
        LOG.warning("读取 settings 失败（将回退默认值）：%s", exc)
        return {}
    raw = {r["key"]: r["value"] for r in rows}
    rates = {}
    for level, key in ((1, "rates.level1_bps"), (2, "rates.level2_bps"), (3, "rates.level3_bps")):
        val = raw.get(key)
        if val not in (None, ""):
            try:
                rates[level] = int(val)
            except (TypeError, ValueError):
                LOG.warning("费率配置 %s=%r 非法，忽略", key, val)
    if rates:
        cfg["rates_bps"] = rates
    mp = raw.get("min_payout_cents")
    if mp not in (None, ""):
        try:
            cfg["min_payout_cents"] = int(mp)
        except (TypeError, ValueError):
            LOG.warning("最低提现额配置 %r 非法，忽略", mp)
    return cfg


def production_engine_factory(
    db_path: str,
    settings_db_path: str = "",
) -> Callable[[], Any]:
    try:
        from ebook_affiliate import AffiliateEngine
    except ImportError as exc:
        raise ConfigError(
            "无法加载 ebook_affiliate.AffiliateEngine，"
            "请确保已上线模块位于 Python 搜索路径中"
        ) from exc

    cfg = load_engine_config(settings_db_path)
    if not cfg.get("rates_bps"):
        LOG.warning(
            "订单侧未读到费率配置（settings 库=%r），"
            "将使用引擎默认费率；请确认后台与订单服务指向同一份 settings。",
            settings_db_path,
        )

    def create() -> Any:
        # 不在线程间共享未知实现的 SQLite 连接。
        return AffiliateEngine(db_path=db_path, **cfg)

    return create


WITHDRAWN_CODES = {
    "withdrawn",
    "already_withdrawn",
    "commission_withdrawn",
    "commissions_withdrawn",
    "commission_paid",
    "already_paid",
    "paid_out",
    "already_paid_out",
    "payout_completed",
    "insufficient_balance",
    "insufficient_available",
    "manual_review_required",
}


def is_withdrawn_error(value: Any) -> bool:
    text = str(value).strip().lower()

    if text in WITHDRAWN_CODES:
        return True

    return any(
        marker in text
        for marker in (
            "already withdrawn",
            "already paid out",
            "commission withdrawn",
            "insufficient balance",
            "已提现",
            "已打款",
            "余额不足",
            "需要人工处理",
        )
    )


def check_affiliate_result(
    result: Any,
    operation: str,
) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise AffiliateError(
            f"{operation} 返回类型错误，期望 dict"
        )

    error = result.get("error")
    code = result.get("code")
    message = result.get("message")
    status = result.get("status")

    if operation == "void_conversion":
        if (
            result.get("withdrawn") is True
            or result.get("requires_manual") is True
            or result.get("manual_review") is True
            or status in ("withdrawn", "paid_out")
            or any(
                is_withdrawn_error(item)
                for item in (error, code, message)
                if item is not None
            )
        ):
            raise CommissionWithdrawnError(
                "关联佣金已提现或余额不足"
            )

    if (
        result.get("ok") is False
        or result.get("success") is False
        or bool(error)
        or status in ("failed", "error", "rejected")
    ):
        raise AffiliateError(
            f"{operation} 失败："
            f"{error or code or message or status or 'unknown'}"
        )

    return result


def call_affiliate(
    engine: Any,
    operation: str,
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        method = getattr(engine, operation)
        result = method(*args, **kwargs)
    except CommissionWithdrawnError:
        raise
    except Exception as exc:
        if operation == "void_conversion":
            exc_code = getattr(exc, "code", "")
            if (
                is_withdrawn_error(exc_code)
                or is_withdrawn_error(exc)
                or is_withdrawn_error(type(exc).__name__)
            ):
                raise CommissionWithdrawnError(
                    "关联佣金已提现或余额不足"
                ) from exc

        raise AffiliateError(
            f"{operation} 调用异常：{exc}"
        ) from exc

    return check_affiliate_result(result, operation)


def bind_referral_safely(
    engine: Any,
    buyer_id: str,
    ref_code: str,
) -> None:
    if not ref_code:
        return

    try:
        result = engine.bind_referral(
            buyer_id,
            ref_code,
            source="link",
        )
    except Exception as exc:
        if isinstance(exc, ValueError) and any(
            marker in str(exc).lower()
            for marker in (
                "invalid ref",
                "unknown ref",
                "ref_not_found",
                "推广码不存在",
                "无效推广码",
                "无效推荐码",
            )
        ):
            LOG.warning("推荐码无效，继续履行订单")
            return

        raise AffiliateError(
            f"bind_referral 调用异常：{exc}"
        ) from exc

    if (
        not isinstance(result, tuple)
        or len(result) != 3
        or type(result[0]) is not bool
    ):
        raise AffiliateError(
            "bind_referral 返回值不符合 (bool, str, dict|None) 契约"
        )

    bound, reason, _ = result

    if not bound:
        # 推荐码不存在、用户已绑定、不能自荐等业务拒绝，
        # 均不应让已支付的买家拿不到书。
        LOG.info("推荐关系未新增：%s", reason)


# ---------------------------------------------------------------------------
# 请求解析和输入校验
# ---------------------------------------------------------------------------

def reject_duplicate_keys(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    result: dict[str, Any] = {}

    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复 JSON 字段：{key}")
        result[key] = value

    return result


def reject_json_number(text: str) -> Any:
    raise ValueError(f"不允许非整数 JSON 数值：{text}")


def parse_json_body(raw: bytes) -> tuple[dict[str, Any], str]:
    try:
        text = raw.decode("utf-8")
        payload = json.loads(
            text,
            object_pairs_hook=reject_duplicate_keys,
            parse_float=reject_json_number,
            parse_constant=reject_json_number,
        )
    except (
        UnicodeDecodeError,
        ValueError,
        RecursionError,
    ) as exc:
        raise APIError(400, "invalid_json") from exc

    if not isinstance(payload, dict):
        raise APIError(400, "invalid_json_object")

    return payload, text


def checked_text(
    data: dict[str, Any],
    name: str,
    *,
    required: bool = True,
    max_length: int = 256,
    forbid_pipe: bool = False,
) -> str:
    value = data.get(name, "")

    if not isinstance(value, str):
        raise APIError(400, f"invalid_{name}")

    if required and not value.strip():
        raise APIError(400, f"invalid_{name}")

    if len(value) > max_length:
        raise APIError(400, f"invalid_{name}")

    if forbid_pipe and "|" in value:
        raise APIError(400, f"invalid_{name}")

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise APIError(400, f"invalid_{name}")

    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise APIError(400, f"invalid_{name}") from exc

    return value


@dataclass(frozen=True)
class CallbackData:
    order_ref: str
    buyer_id: str
    amount_cents: int
    ts: int
    buyer_name: str = ""
    book_key: str = ""
    ref_code: str = ""
    reason: str = ""


def verify_callback(
    payload: dict[str, Any],
    secret: str,
    *,
    refund: bool,
) -> CallbackData:
    if not secret:
        raise ConfigError("未配置支付验签密钥")

    order_ref = checked_text(
        payload,
        "order_ref",
        max_length=128,
        forbid_pipe=True,
    )
    buyer_id = checked_text(
        payload,
        "buyer_id",
        max_length=320,
        forbid_pipe=True,
    )

    amount = payload.get("amount_cents")
    if not valid_amount(amount):
        raise APIError(400, "invalid_amount_cents")

    ts = payload.get("ts")
    if type(ts) is not int:
        raise APIError(400, "invalid_ts")

    sign = payload.get("sign")

    if (
        not isinstance(sign, str)
        or re.fullmatch(r"[0-9a-f]{64}", sign) is None
    ):
        raise APIError(401, "bad_sign")

    expected = make_pay_signature(
        order_ref,
        buyer_id,
        amount,
        ts,
        secret,
        refund=refund,
    )

    if not hmac.compare_digest(sign, expected):
        raise APIError(401, "bad_sign")

    if abs(unix_time() - ts) > SIGN_WINDOW_SECONDS:
        raise APIError(401, "expired")

    if refund:
        return CallbackData(
            order_ref=order_ref,
            buyer_id=buyer_id,
            amount_cents=amount,
            ts=ts,
            reason=checked_text(
                payload,
                "reason",
                required=False,
                max_length=500,
            ) or "payment_refund",
        )

    return CallbackData(
        order_ref=order_ref,
        buyer_id=buyer_id,
        buyer_name=checked_text(
            payload,
            "buyer_name",
            required=False,
            max_length=128,
        ),
        book_key=checked_text(
            payload,
            "book_key",
            max_length=256,
            forbid_pipe=True,
        ),
        amount_cents=amount,
        ref_code=checked_text(
            payload,
            "ref",
            required=False,
            max_length=128,
        ),
        ts=ts,
    )


# ---------------------------------------------------------------------------
# 订单业务服务
# ---------------------------------------------------------------------------

class OrderService:
    def __init__(
        self,
        config: Config,
        engine_factory: Callable[[], Any],
    ) -> None:
        self.config = config
        self.engine_factory = engine_factory
        # 建单限流按服务实例隔离：模块级单例会跨测试/跨配置串计数。
        self.create_order_limiter = CreateOrderRateLimiter()

        if (
            Path(config.db_path).resolve()
            == Path(config.aff_db_path).resolve()
        ):
            raise ConfigError("订单数据库与分销数据库必须相互独立")

    def new_engine(self) -> Any:
        try:
            return self.engine_factory()
        except Exception as exc:
            raise AffiliateError(
                f"分销引擎初始化失败：{exc}"
            ) from exc

    def make_download_url(self, order_ref: str) -> str:
        expires = unix_time() + self.config.download_ttl

        signature = make_download_signature(
            order_ref,
            expires,
            self.config.order_token,
        )

        query = urlencode(
            {
                "ref": order_ref,
                "expires": expires,
                "sig": signature,
            }
        )

        return f"/download?{query}"

    def _settle_existing_order(
        self,
        conn: sqlite3.Connection,
        existing: sqlite3.Row,
        data: Any,
        raw_payload: str,
    ) -> dict[str, Any]:
        """把「已建单但未付款」的订单补成已付款并发码。

        为什么需要：买家正常流程是「先点立即购买建单 → 再去扫码付款 → 支付回调」。
        订单在第一步就已存在（status=unpaid、activation=""），
        老代码在回调里看到 existing 就直接 return，于是付了钱也永远拿不到书。
        这是「付钱拿不到货」级别，比发错码更严重。
        """
        act_bind = (data.buyer_name or "").strip() or data.buyer_id

        activation = self._activation_from_book(data.book_key) or make_activation(
            act_bind,
            data.book_key,
            self.config.act_secret,
        )

        stat_sig = make_stat_signature(
            act_bind,
            data.book_key,
            self.config.act_secret,
            self.config.stat_json,
        )

        paid_at = now_text()

        conn.execute(
            """
            UPDATE orders
               SET status = 'paid',
                   activation = ?,
                   stat_sig = ?,
                   paid_at = ?,
                   raw_payload = ?
             WHERE order_ref = ?
            """,
            (
                activation,
                stat_sig,
                paid_at,
                raw_payload,
                existing["order_ref"],
            ),
        )

        # 分佣改成「orders 先落 + sale 事件进 outbox」（P0-4）。
        # 旧顺序是先提交分销引擎、再回写 orders：引擎提交后 orders 回滚，
        # 佣金已落、订单仍 unpaid，跨库永久不一致。现在同一 orders 事务里
        # 只写一条 done=0 的 sale 事件，提交后由 drain_events 幂等消费；
        # drain 失败只保持 done=0 等重试，绝不回滚订单。
        sale_key = order_events.key(
            self.config.channel or "legacy",
            self.config.merchant or "legacy",
            "sale",
            existing["order_ref"],
        )
        already = conn.execute(
            "SELECT 1 FROM order_events WHERE order_ref=? AND kind='sale'",
            (existing["order_ref"],),
        ).fetchone()
        if already is None:
            order_events.enqueue(
                conn,
                sale_key,
                existing["order_ref"],
                "sale",
                existing["order_ref"],
                existing["amount_cents"],
                unix_time(),
            )

        updated = find_order(conn, existing["order_ref"])
        if updated is None:
            raise APIError(500, "order_lost_after_settle")

        return self.order_response(updated)

    def order_response(
        self,
        row: sqlite3.Row | dict[str, Any],
    ) -> dict[str, Any]:
        if row["status"] not in ("paid", "released") or row["refunded_at"]:
            raise APIError(409, "order_refunded")

        return {
            "ok": True,
            "order_ref": row["order_ref"],
            "activation": row["activation"],
            "book_key": row["book_key"],
            "download_url": self.make_download_url(
                row["order_ref"]
            ),
        }

    def validate_product(
        self,
        book_key: str,
        amount_cents: int,
    ) -> None:
        if not self.config.books:
            return

        book = self.config.books.get(book_key)

        if book is None:
            raise APIError(400, "unknown_book")

        if book.amount_cents != amount_cents:
            raise APIError(409, "amount_mismatch")

    def accept_callback(self, raw: bytes, signature: str, *, refund: bool) -> dict:
        """签名覆盖原始报文。业务收据与订单一次提交，再消费可重试的跨库待办。"""
        event, _ = parse_json_body(raw)
        try:
            with write_db(self.config.db_path) as db:
                now = unix_time()
                order_events.validate(self.config, event, raw, signature, refund, now)
                order_events.record(db, event, refund, now, now_text())
        except order_events.Rejected as exc:
            raise APIError(exc.status, "callback_rejected") from exc
        self.drain_events(event["order_ref"])
        return {"ok": True}

    def drain_events(self, order_ref=None) -> int:
        """任何一步中断均可重试。目标库用 order_ref / refund_key 唯一去重。"""
        with read_db(self.config.db_path) as db:
            refs = db.execute("""SELECT DISTINCT order_ref FROM order_events
                                WHERE done=0 AND (? IS NULL OR order_ref=?)""",
                              (order_ref, order_ref)).fetchall()
        completed = 0
        for ref, in refs:
            with write_db(self.config.db_path) as db:
                jobs = db.execute("""SELECT * FROM order_events WHERE order_ref=? AND done=0
                                     ORDER BY id""", (ref,)).fetchall()
                if not jobs:
                    continue
                order = find_order(db, ref)
                with self.new_engine() as engine:
                    for job in jobs:
                        if job["kind"] == "sale":
                            bind_referral_safely(engine, order["buyer_id"], order["ref_code"])
                            result = call_affiliate(engine, "record_conversion", order_ref=ref,
                                buyer_id=order["buyer_id"], amount_cents=order["amount_cents"],
                                product_id=order["book_key"], occurred_at=order["paid_at"])
                            conversion = result["conversion"]
                            if (conversion["buyer_id"] != order["buyer_id"]
                                    or conversion["amount_cents"] != order["amount_cents"]
                                    or conversion["product_id"] != order["book_key"]):
                                raise AffiliateError("跨库订单不符")
                            if order["status"] not in ("paid", "released") or order["refunded_at"]:
                                # 退款已先到，不再发码或生成交付通知。
                                db.execute("UPDATE order_events SET done=1 WHERE id=?", (job["id"],))
                                continue
                            # 只有「在线单且尚未写入旧版激活码」才发 v2 码。
                            # 旧版离线单没有 online_orders 行、activation 列已填，
                            # 硬发 issue_v2 会因前置条件不满足而永远重试。
                            if not order["activation"]:
                                online = db.execute(
                                    "SELECT edition FROM online_orders WHERE order_ref=?",
                                    (ref,)).fetchone()
                                if online is not None:
                                    activation_v2.issue_v2(db, ref, self.config.activation_key(),
                                                           edition=online[0], kid=self.config.key_id)
                        else:
                            call_affiliate(engine, "apply_refund", ref, job["business_key"],
                                           job["amount_cents"], order["currency"])
                        order_events.complete(db, job["business_key"])
                        completed += 1
        return completed

    def pay_callback(
        self,
        payload: dict[str, Any],
        raw_payload: str | None = None,
    ) -> dict[str, Any]:
        if not self.config.offline_fixture:
            raise APIError(403, "legacy_callback_disabled")
        data = verify_callback(
            payload,
            self.config.pay_secret,
            refund=False,
        )

        if not self.config.act_secret:
            raise ConfigError("未配置激活码密钥")

        if raw_payload is None:
            raw_payload = json_text(payload)

        pending: list[str] = []
        try:
            with write_db(self.config.db_path) as conn:
                existing = find_order(conn, data.order_ref)

                if existing is not None:
                    # 同一个支付单号只能属于同一个买家、商品和金额。
                    # 不允许用冲突的回调读取另一笔订单的激活码。
                    if (
                        existing["buyer_id"] != data.buyer_id
                        or existing["book_key"] != data.book_key
                        or existing["amount_cents"] != data.amount_cents
                    ):
                        raise APIError(409, "order_conflict")

                    # 买家先点「立即购买」建了单（status=unpaid），随后才付款回调。
                    # 老代码在这里直接 return 旧行，结果：付了钱，订单还是 unpaid，
                    # activation 是空字符串，买家永远拿不到书（实测 order_ref
                    # ORD20261222D475460C：status=unpaid、activation=""）。
                    #
                    # 现在：已存在但还没付的订单，走「补发」——生成激活码并翻成 paid。
                    # 已 paid 的订单保持幂等，重复回调不会重复发码。
                    if existing["status"] == "unpaid":
                        response = self._settle_existing_order(
                            conn, existing, data, raw_payload
                        )
                        pending.append(data.order_ref)
                        return response

                    return self.order_response(existing)

                self.validate_product(
                    data.book_key,
                    data.amount_cents,
                )

                created_at = now_text()

                # 激活码绑定用哪个标识（2026-12-21 修 · 致命）：
                # 出书端 commercialize.py --buyer 的语义是「买家标识」，卖家实际填的
                # 通常是买家姓名/邮箱。而这里原来硬用 buyer_id，于是「卖家按姓名出书 +
                # 订单按 ID 发码」= 买家付钱后拿到的码打不开书（实测两码不同：
                # 40CECEFB9349 vs 5AD42B9A1107）。
                # 现在：回调带非空 buyer_name 时按 buyer_name 绑定，与出书端对齐；
                # buyer_name 为空时退回 buyer_id（老行为不变）。
                # 已发出的老码不受影响：HTML 里的 expected 是出书时算的那个值。
                # 绑定标识的选择（2026-12-21 二次修正）：
                # 第一版改成「buyer_name 优先」，结果把「按 buyer_id 打包的书」弄坏了
                # （final_unlock 实测 8/10，书里 expected 是 buyer_id 的码，回调给的是姓名码）。
                # 根因是订单侧在猜「卖家打包时用了哪个字段」，而这件事订单侧无从知道。
                #
                # 正确做法：书才是唯一权威。激活码以「书里实际写死的那个」为准，
                # 从已交付的 HTML 里读；读不到（书不在本地/未打包）才退回算法计算。
                act_bind = (data.buyer_name or "").strip() or data.buyer_id

                activation = self._activation_from_book(data.book_key) or make_activation(
                    act_bind,
                    data.book_key,
                    self.config.act_secret,
                )

                stat_sig = make_stat_signature(
                    act_bind,
                    data.book_key,
                    self.config.act_secret,
                    self.config.stat_json,
                )

                order_id = uuid.uuid4().hex

                conn.execute(
                    """
                    INSERT INTO orders (
                        id, order_ref, buyer_id, buyer_name,
                        book_key, amount_cents, currency,
                        ref_code, activation, stat_sig,
                        status, paid_at, raw_payload, created_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        order_id,
                        data.order_ref,
                        data.buyer_id,
                        data.buyer_name,
                        data.book_key,
                        data.amount_cents,
                        "CNY",
                        data.ref_code,
                        activation,
                        stat_sig,
                        "paid",
                        created_at,
                        raw_payload,
                        created_at,
                    ),
                )

                engine = self.new_engine()

                bind_referral_safely(
                    engine,
                    data.buyer_id,
                    data.ref_code,
                )

                # 即使本次没有 ref，也要记录 conversion：
                # 买家可能在此前已经绑定过推荐关系。
                call_affiliate(
                    engine,
                    "record_conversion",
                    order_ref=data.order_ref,
                    buyer_id=data.buyer_id,
                    amount_cents=data.amount_cents,
                    product_id=data.book_key,
                    occurred_at=created_at,
                )

                return {
                    "ok": True,
                    "order_ref": data.order_ref,
                    "activation": activation,
                    "book_key": data.book_key,
                    "download_url": self.make_download_url(
                        data.order_ref
                    ),
                }
        finally:
            # 事务（含提交）结束后才消费跨库待办：彻底消除「引擎先提交、
            # orders 后回滚」的跨库不一致（P0-4）。失败只记日志，事件
            # 保持 done=0，交给 serve 兜底线程或 drain 子命令重试。
            for ref in pending:
                try:
                    self.drain_events(ref)
                except Exception:  # noqa: BLE001
                    LOG.exception("支付回调后补跑跨库待办失败，保留 done=0 待重试：%s", ref)

    def refund_callback(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if not self.config.offline_fixture:
            raise APIError(403, "legacy_callback_disabled")
        data = verify_callback(
            payload,
            self.config.pay_secret,
            refund=True,
        )

        with write_db(self.config.db_path) as conn:
            row = find_order(conn, data.order_ref)

            if row is None:
                raise APIError(404, "order_not_found")

            if (
                row["buyer_id"] != data.buyer_id
                or row["amount_cents"] != data.amount_cents
            ):
                raise APIError(409, "order_conflict")

            if row["status"] == "refunded":
                return {
                    "ok": True,
                    "order_ref": data.order_ref,
                    "status": "refunded",
                    "refunded_at": row["refunded_at"],
                }

            if row["status"] not in ("paid", "released"):
                raise APIError(409, "invalid_order_status")

            engine = self.new_engine()

            # 提现检查必须由分销引擎在撤销事务内部完成。
            # 先查询 get_balance 再撤销存在并发提现竞态，
            # 而且汇总余额无法确定款项属于哪一笔订单。
            try:
                call_affiliate(
                    engine,
                    "void_conversion",
                    data.order_ref,
                    data.reason,
                )
            except CommissionWithdrawnError as exc:
                raise APIError(
                    409,
                    "commission_withdrawn",
                    "关联佣金已提现或可用余额不足，请人工处理",
                ) from exc

            refunded_at = now_text()

            cursor = conn.execute(
                """
                UPDATE orders
                SET status = ?, refunded_at = ?
                WHERE order_ref = ?
                  AND status IN (?, ?)
                """,
                (
                    "refunded",
                    refunded_at,
                    data.order_ref,
                    "paid",
                    "released",
                ),
            )

            if cursor.rowcount != 1:
                raise APIError(409, "order_status_conflict")

            return {
                "ok": True,
                "order_ref": data.order_ref,
                "status": "refunded",
                "refunded_at": refunded_at,
            }

    def query_activation(
        self,
        order_ref: str,
        token: str,
    ) -> dict[str, Any]:
        if (
            not self.config.order_token
            or not token
            or not secure_equal(token, self.config.order_token)
        ):
            raise APIError(401, "unauthorized")

        checked_text(
            {"order_ref": order_ref},
            "order_ref",
            max_length=128,
            forbid_pipe=True,
        )

        with write_db(self.config.db_path) as db:
            row = find_order(db, order_ref)
            online = db.execute("SELECT edition FROM online_orders WHERE order_ref=?", (order_ref,)).fetchone()
            if online:
                if not activation_v2.is_v2(db, order_ref) or row["status"] not in ("paid", "released") or row["refunded_at"]:
                    raise APIError(403, "not_eligible")
                code = activation_v2.issue_v2(db, order_ref, self.config.activation_key(),
                                              edition=online[0], kid=self.config.key_id)
                return {"ok": True, "order_ref": order_ref, "activation": code,
                        "book_key": row["book_key"], "reader_url": "/read?" + urlencode({"book": row["book_key"]})}
        if row is None:
            raise APIError(404, "order_not_found")

        return self.order_response(row)

    def resolve_download(
        self,
        order_ref: str,
        expires_text: str,
        signature: str,
    ) -> Path:
        if not self.config.order_token:
            raise ConfigError("未配置订单查询令牌")

        if (
            not re.fullmatch(r"[0-9]{1,12}", expires_text)
            or not re.fullmatch(r"[0-9a-f]{64}", signature)
        ):
            raise APIError(401, "invalid_download_signature")

        expires = int(expires_text)

        expected = make_download_signature(
            order_ref,
            expires,
            self.config.order_token,
        )

        if not hmac.compare_digest(expected, signature):
            raise APIError(401, "invalid_download_signature")

        if unix_time() > expires:
            raise APIError(410, "download_expired")

        order = get_order(self.config.db_path, order_ref)

        if order is None:
            raise APIError(404, "order_not_found")

        if order["status"] not in ("paid", "released") or order["refunded_at"]:
            raise APIError(403, "order_refunded")
        if not order["activation"]:
            raise APIError(403, "online_only")

        book = self.config.books.get(order["book_key"])

        if book and book.edition:
            raise APIError(403, "online_only")
        if book is not None and book.filename:
            filename = book.filename
        else:
            # 没有商品配置时按书名寻找 HTML 文件。
            # 不允许订单字段提供任意文件系统路径。
            key = order["book_key"]

            if (
                "/" in key
                or "\\" in key
                or key in (".", "..")
            ):
                raise APIError(404, "book_file_not_configured")

            filename = f"{key}.html"

        root = self.config.book_dir.resolve()
        target = (root / filename).resolve()

        if not target.is_relative_to(root):
            raise APIError(403, "invalid_book_path")

        if not target.is_file():
            raise APIError(404, "book_file_not_found")

        return target

    def _activation_from_book(self, book_key: str) -> str:
        """从已打包的书里读出真实激活码（书的作者是唯一权威）。

        为什么需要这个：出书端 `--buyer` 卖家可能填姓名也可能填 ID，
        订单侧无法判断，猜错就是「买家付钱打不开书」。
        书里 `var __ACT = "..."` 是打包时写死的真实码，读它就不可能猜错。

        失败一律返回空字符串，由调用方退回算法计算——绝不能因为
        读不到书就让订单发不出去（那是更严重的故障）。
        """
        try:
            book = self.config.books.get(book_key)
            if book is not None and book.filename:
                filename = book.filename
            else:
                if "/" in book_key or "\\" in book_key or book_key in (".", ".."):
                    return ""
                filename = f"{book_key}.html"

            root = self.config.book_dir.resolve()
            target = (root / filename).resolve()

            if not target.is_relative_to(root) or not target.is_file():
                return ""

            # 只读前 2MB：激活码在 <body> 后注入的门里，不需要整本读完
            with target.open("r", encoding="utf-8", errors="replace") as fh:
                head = fh.read(2 * 1024 * 1024)

            m = re.search(r'var\s+__ACT\s*=\s*"([0-9a-fA-F]{12})"', head)
            return m.group(1).upper() if m else ""
        except Exception:
            return ""

    def settle(
        self,
        *,
        current_time: datetime | None = None,
    ) -> dict[str, Any]:
        """释放超过观察期的佣金。观察期取 env 与后台 settings 的较长者，
        并与 settle_daemon 共用一把锁，避免两侧各按不同观察期互相拆台。"""
        import settle_daemon as settle_mod

        try:
            with settle_mod.settle_lock(self.config.db_path):
                return self._settle_locked(current_time=current_time)
        except settle_mod.SettleLocked:
            LOG.info("另一个结算进程正在运行，本轮跳过")
            return {
                "ok": True,
                "skipped_reason": "settle_locked",
                "cutoff": None,
                "hold_days": None,
                "scanned": 0,
                "released": 0,
                "skipped": 0,
                "failed": 0,
                "failures": [],
            }

    def _settle_locked(
        self,
        *,
        current_time: datetime | None = None,
    ) -> dict[str, Any]:
        import settle_daemon as settle_mod

        current_time = current_time or now_bj()

        # 两套来源（env EBOOK_HOLD_DAYS / 后台 settings.hold_days）只能取更长者：
        # 观察期被调短等于退款窗口被压缩。
        hold_days, hold_source = settle_mod.effective_hold_days(
            self.config.settings_db_path, self.config.hold_days
        )

        cutoff = format_time(
            current_time - timedelta(days=hold_days)
        )

        with read_db(self.config.db_path) as conn:
            rows = conn.execute(
                """
                SELECT order_ref
                FROM orders
                WHERE status = ? AND paid_at <= ?
                ORDER BY paid_at, order_ref
                """,
                ("paid", cutoff),
            ).fetchall()

        released = 0
        skipped = 0
        failures: list[dict[str, str]] = []

        for candidate in rows:
            order_ref = candidate["order_ref"]

            try:
                with write_db(self.config.db_path) as conn:
                    # 首次扫描和实际释放之间可能有退款或其他 settle。
                    # 取得写锁后必须再检查一次状态和时间。
                    row = conn.execute(
                        """
                        SELECT order_ref
                        FROM orders
                        WHERE order_ref = ?
                          AND status = ?
                          AND paid_at <= ?
                        """,
                        (order_ref, "paid", cutoff),
                    ).fetchone()

                    if row is None:
                        skipped += 1
                        continue

                    engine = self.new_engine()

                    call_affiliate(
                        engine,
                        "release_commissions",
                        order_ref,
                    )

                    cursor = conn.execute(
                        """
                        UPDATE orders
                        SET status = ?, released_at = ?
                        WHERE order_ref = ? AND status = ?
                        """,
                        (
                            "released",
                            format_time(current_time),
                            order_ref,
                            "paid",
                        ),
                    )

                    if cursor.rowcount != 1:
                        raise AffiliateError("订单释放状态更新失败")

                released += 1

            except Exception as exc:
                # 每一笔单独事务。某一笔失败不能阻断其他订单释放。
                LOG.exception("佣金释放失败：order_ref=%s", order_ref)
                failures.append(
                    {
                        "order_ref": order_ref,
                        "error": type(exc).__name__,
                        "message": str(exc),
                    }
                )

        return {
            "ok": not failures,
            "cutoff": cutoff,
            "hold_days": hold_days,
            "hold_source": hold_source,
            "scanned": len(rows),
            "released": released,
            "skipped": skipped,
            "failed": len(failures),
            "failures": failures,
        }

    def landing_page(
        self,
        book_key: str,
        ref_code: str,
    ) -> str:
        checked_text(
            {"book": book_key},
            "book",
            max_length=256,
            forbid_pipe=True,
        )

        checked_text(
            {"ref": ref_code},
            "ref",
            required=False,
            max_length=128,
        )

        book = self.config.books.get(book_key)

        if self.config.books and book is None:
            raise APIError(404, "unknown_book")

        title = book.title if book else book_key
        description = (
            book.description
            if book
            else "支付成功后即可获得电子书下载链接和专属激活码。"
        )
        price = (
            f"¥{money_text(book.amount_cents)}"
            if book
            else "以支付页面为准"
        )

        action = self.config.payment_url or "/payment-not-configured"

        # 卖家收款码直收：下单页直接给出收款码，买家扫码付款后点「我已付款」。
        # 卖家没配码时这块整段不渲染，页面退回原来的支付网关流程。
        qr_block = ""
        try:
            import pay_qr as _pqr
            _qdb = self.config.db_path
            if _qdb:
                _qrs = _pqr.list_qr(_qdb, only_enabled=True)
                if _qrs:
                    cards = []
                    for q in _qrs:
                        if q["has_image"]:
                            cards.append(
                                f'<div class="qrcard">'
                                f'<img src="/payqr/img/{q["id"]}" alt="收款码">'
                                f'<div class="qname">{html.escape(q["label"] or q["kind"])}'
                                f'{" · " + html.escape(q["account_name"]) if q["account_name"] else ""}'
                                f'</div></div>')
                        elif q["pay_url"]:
                            cards.append(
                                f'<div class="qrcard"><a href="{html.escape(q["pay_url"])}" '
                                f'target="_blank" rel="noopener">'
                                f'{html.escape(q["label"] or "点此付款")}</a></div>')
                    if cards:
                        qr_block = f"""
<div class="paybox">
  <div class="paytitle">扫码付款</div>
  <div class="qrs">{''.join(cards)}</div>
  <div class="payhint">付款时请在备注里填订单号后 6 位，方便卖家核对。</div>
  <div class="orderbox">
    <div class="ordertip">① 先点下面按钮拿到订单号，② 扫码付款（备注填订单号后 6 位），③ 回来点「我已付款」</div>
    <button type="button" id="mkorder">生成订单号</button>
    <div id="orderref" class="orderref"></div>
  </div>
  <div class="payrow">
    <input id="payref" type="text" maxlength="64" placeholder="订单号（点上面按钮自动生成）">
    <button type="button" id="claimpay">我已付款</button>
    <button type="button" id="checkdelivery">查询交付</button>
  </div>
  <div id="paymsg" class="paymsg"></div>
  <div id="deliverybox" class="deliverybox"></div>
</div>
<style>
.paybox {{ margin-top: 22px; padding: 18px; border: 1px dashed #c9d6ee;
           border-radius: 14px; background: #f8faff; }}
.paytitle {{ font-weight: 700; margin-bottom: 12px; }}
.qrs {{ display: flex; gap: 14px; flex-wrap: wrap; }}
.qrcard {{ text-align: center; }}
.qrcard img {{ width: 150px; height: 150px; object-fit: contain;
               background: #fff; border: 1px solid #e1e7ef; border-radius: 10px; }}
.qname {{ font-size: 12px; color: #627085; margin-top: 6px; }}
.payhint {{ font-size: 12px; color: #627085; margin: 12px 0; }}
.payrow {{ display: flex; gap: 8px; }}
.payrow input {{ flex: 1; margin: 0; }}
.payrow button {{ width: auto; padding: 0 16px; margin: 0; }}
.paymsg {{ font-size: 13px; margin-top: 10px; }}
.orderbox {{ margin: 12px 0; padding: 12px; background: #fff;
             border: 1px solid #e1e7ef; border-radius: 10px; }}
.ordertip {{ font-size: 12px; color: #627085; margin-bottom: 8px; line-height: 1.6; }}
.orderref {{ font-family: ui-monospace, Consolas, monospace; font-size: 15px;
             font-weight: 700; letter-spacing: .5px; margin-top: 8px;
             color: #1c4ed8; word-break: break-all; }}
#mkorder {{ width: 100%; }}
.deliverybox {{ margin-top: 12px; font-size: 13px; line-height: 1.7; }}
.deliverybox input {{ font-family: ui-monospace, Consolas, monospace; font-size: 16px; font-weight: 700; letter-spacing: 1px; margin: 8px 0; }}
.deliverybox a {{ display: inline-block; margin-top: 8px; font-weight: 700; }}
</style>
<script>
(function () {{
  // 这段脚本插在表单后面但可能早于 DOM 完成，必须等 DOM 就绪再绑事件，
  // 否则 getElementById 拿到 null，按钮点了没反应（静默失败）。
  function bind() {{
    // ① 生成订单号：没有这一步，买家在「我已付款」里要填一个
    // 他从来没有拿到过的订单号 —— 整条收款码链路走不通。
    var mk = document.getElementById("mkorder");
    if (mk && !mk.dataset.bound) {{
      mk.dataset.bound = "1";
      mk.addEventListener("click", function () {{
        var buyer = (document.getElementById("buyer").value || "").trim();
        var msg = document.getElementById("paymsg");
        if (!buyer) {{
          msg.style.color = "#e03131";
          msg.textContent = "请先在上面填写邮箱或昵称";
          document.getElementById("buyer").focus();
          return;
        }}
        mk.disabled = true;
        mk.textContent = "生成中…";
        // 必须自己从 DOM 取值：页面底部那段脚本里的 book / ref
        // 是另一个 IIFE 的局部变量，这里访问不到（ReferenceError 被
        // catch 吞掉后表现为「书不存在或已下架」，极难定位）。
        var bookEl = document.getElementById("book");
        var refEl = document.getElementById("ref");
        fetch("/api/create-order", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{
            book_key: bookEl ? bookEl.value : "",
            buyer_id: buyer,
            ref: refEl ? refEl.value : ""
          }})
        }}).then(function (r) {{ return r.json(); }}).then(function (d) {{
          if (!d.ok) {{
            msg.style.color = "#e03131";
            msg.textContent = d.message || d.error || "生成订单失败，请稍后重试";
            mk.disabled = false;
            mk.textContent = "生成订单号";
            return;
          }}
          document.getElementById("orderref").textContent = "订单号：" + d.order_ref;
          document.getElementById("payref").value = d.order_ref;
          try {{ localStorage.setItem("ebook_order:" + (document.body.dataset.book || ""), d.order_ref); }} catch (e) {{}}
          mk.textContent = "已生成，可重新生成";
          mk.disabled = false;
          msg.style.color = "#2f9e44";
          msg.textContent = "请扫码付款，备注里填订单号后 6 位：" + d.order_ref.slice(-6);
        }}).catch(function () {{
          msg.style.color = "#e03131";
          msg.textContent = "网络异常，请稍后重试";
          mk.disabled = false;
          mk.textContent = "生成订单号";
        }});
      }});
    }}

    // 交付查询（P0-4 买方路径）：卖家确认后本页轮询显示激活码。
    // 凭证是下单时种下的 HttpOnly cookie，激活码不进 URL、不存本机。
    var deliveryTimer = null;
    function showDelivery(d, ref) {{
      var box = document.getElementById("deliverybox");
      if (!box) return false;
      box.textContent = "";
      if (d && d.activation) {{
        var title = document.createElement("div");
        title.textContent = "✓ 卖家已确认收款，这是你的激活码（请保存）：";
        title.style.fontWeight = "700";
        box.appendChild(title);
        var input = document.createElement("input");
        input.readOnly = true;
        input.value = d.activation;
        input.addEventListener("click", function () {{ input.select(); }});
        box.appendChild(input);
        var tip = document.createElement("div");
        tip.textContent = "订单号：" + ref + "。去在线阅读页填订单号和激活码即可解锁付费章节。";
        box.appendChild(tip);
        if (d.reader_url) {{
          var link = document.createElement("a");
          link.href = d.reader_url;
          link.textContent = "去在线阅读 →";
          box.appendChild(link);
        }}
        return true;
      }}
      var state = (d && d.state) || "";
      box.textContent = state === "pending"
        ? "已提交付款，等待卖家确认到账；确认后本页会自动显示激活码，请保持页面打开，或稍后回来点「查询交付」。"
        : state === "rejected"
        ? "卖家未查到到账，已驳回" + (d.reason ? "：" + d.reason : "") + "。请核对后重新付款并提交。"
        : state === "refunded" ? "该订单已退款，激活码已失效。"
        : state === "paid" ? "卖家已确认，正在生成激活码，请稍等…"
        : "尚未确认收款。付款后点「我已付款」，卖家确认后这里会显示激活码。";
      return false;
    }}
    function checkDelivery(ref) {{
      return fetch("/api/order-delivery", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ order_ref: ref }})
      }}).then(function (r) {{ return r.json(); }}).then(function (d) {{
        if (!d.ok) throw new Error(d.error || "查询失败");
        return showDelivery(d, ref) || d.state === "rejected" || d.state === "refunded";
      }});
    }}
    function startDeliveryPoll(ref) {{
      if (deliveryTimer) clearInterval(deliveryTimer);
      var tries = 0, fails = 0;
      var stop = function () {{
        if (deliveryTimer) clearInterval(deliveryTimer);
        deliveryTimer = null;
      }};
      var tick = function () {{
        tries++;
        checkDelivery(ref).then(function (done) {{
          fails = 0;
          if (done || tries >= 120) stop();
        }}).catch(function () {{
          fails++;
          if (fails === 1) {{
            var box = document.getElementById("deliverybox");
            if (box) box.textContent = "交付查询失败：请核对订单号，且须在下单的同一浏览器查询（交付凭证在下单浏览器里）。";
          }}
          if (fails >= 3 || tries >= 120) stop();
        }});
      }};
      tick();
      deliveryTimer = setInterval(tick, 5000);
    }}
    var checkBtn = document.getElementById("checkdelivery");
    if (checkBtn && !checkBtn.dataset.bound) {{
      checkBtn.dataset.bound = "1";
      checkBtn.addEventListener("click", function () {{
        var ref = (document.getElementById("payref").value || "").trim();
        var msg = document.getElementById("paymsg");
        if (!ref) {{ msg.style.color = "#e03131"; msg.textContent = "请先填订单号"; return; }}
        startDeliveryPoll(ref);
      }});
    }}
    // 回访恢复：订单号存本机（激活码不存），回来自动查一次交付状态。
    try {{
      var savedRef = localStorage.getItem("ebook_order:" + (document.body.dataset.book || ""));
      if (savedRef && !document.getElementById("payref").value) {{
        document.getElementById("payref").value = savedRef;
        document.getElementById("orderref").textContent = "订单号：" + savedRef;
        checkDelivery(savedRef).catch(function () {{}});
      }}
    }} catch (e) {{}}

    var btn = document.getElementById("claimpay");
    if (!btn || btn.dataset.bound) return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", function () {{
      var ref = (document.getElementById("payref").value || "").trim();
      var msg = document.getElementById("paymsg");
      if (!ref) {{ msg.style.color = "#e03131"; msg.textContent = "请先填订单号"; return; }}
      btn.disabled = true;
      fetch("/api/claim-paid", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ order_ref: ref,
          amount_cents: parseInt(document.body.dataset.amountCents || "0", 10) || 0,
          // buyer_id 必须带上：卖家核对到账时要看到「谁付的」。
          // 原来没传，pay_confirm.buyer_id 全是空字符串，对账时只能靠猜。
          buyer_id: (document.getElementById("buyer") || {{}}).value || "",
          channel: "",
          note: document.body.dataset.book || "" }})
      }}).then(function (r) {{ return r.json(); }}).then(function (d) {{
        if (d.ok) {{
          msg.style.color = "#2f9e44";
          msg.textContent = "已提交，卖家确认到账后本页会自动显示激活码。";
          startDeliveryPoll(ref);
        }} else {{
          msg.style.color = "#e03131";
          msg.textContent = d.error || "提交失败，请稍后重试";
          btn.disabled = false;
          // 可能卖家已确认（重复提交）：直接查交付，别让买家卡在报错上。
          startDeliveryPoll(ref);
        }}
      }}).catch(function () {{
        msg.style.color = "#e03131";
        msg.textContent = "网络异常，请稍后重试";
        btn.disabled = false;
      }});
    }});
  }}
  if (document.readyState === "loading") {{
    document.addEventListener("DOMContentLoaded", bind);
  }} else {{
    bind();
  }}
}})();
</script>"""
        except Exception:
            # 收款码渲染失败不能静默：否则卖家以为配好了，买家却看不到码。
            import logging
            logging.getLogger("ebook_orders").exception("渲染收款码区块失败")
            qr_block = ""

        escape = lambda value: html.escape(value, quote=True)

        return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{escape(title)} - 电子书购买</title>
<style>
* {{ box-sizing: border-box; }}
body {{
    margin: 0;
    min-height: 100vh;
    padding: 24px;
    display: grid;
    place-items: center;
    background: #f2f5fa;
    color: #172033;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI",
                 "Microsoft YaHei", sans-serif;
}}
main {{
    width: min(100%, 480px);
    padding: 34px;
    border: 1px solid #e1e7ef;
    border-radius: 22px;
    background: white;
    box-shadow: 0 14px 48px #14274512;
}}
.badge {{
    color: #3456d1;
    font-size: 13px;
    font-weight: 650;
    letter-spacing: 1px;
}}
h1 {{
    margin: 14px 0;
    font-size: 28px;
    line-height: 1.4;
    overflow-wrap: anywhere;
}}
.description {{
    color: #627085;
    line-height: 1.8;
    white-space: pre-wrap;
}}
.price {{
    margin: 25px 0;
    font-size: 30px;
    font-weight: 750;
    color: #224bc2;
}}
label {{
    display: block;
    margin: 14px 0 8px;
    font-weight: 600;
}}
input, button {{
    display: block;
    width: 100%;
    padding: 14px;
    border-radius: 10px;
    font: inherit;
}}
input {{
    border: 1px solid #cdd6e4;
}}
input:focus {{
    outline: 2px solid #7897f5;
    outline-offset: 2px;
}}
input[type="hidden"] {{
    display: none;
}}
button {{
    margin-top: 18px;
    border: 0;
    background: #254ed4;
    color: white;
    cursor: pointer;
    font-weight: 650;
}}
button:hover {{ background: #173cad; }}
small {{
    display: block;
    margin-top: 18px;
    color: #68758a;
    line-height: 1.6;
}}
</style>
</head>
<body data-amount-cents="{book.amount_cents if book else 0}" data-book="{escape(book_key)}">
<main>
<div class="badge">数字阅读 · 电子书</div>
<h1>{escape(title)}</h1>
<p class="description">{escape(description)}</p>
<div class="price">{escape(price)}</div>
<form id="purchase" method="post" action="{escape(action)}"
      accept-charset="UTF-8">
    <input type="hidden" name="book_key" id="book"
           value="{escape(book_key)}">
    <input type="hidden" name="ref" id="ref"
           value="{escape(ref_code)}">
    <label for="buyer">邮箱或昵称</label>
    <input id="buyer" name="buyer_id" type="text"
           required maxlength="320" autocomplete="username"
           placeholder="请输入购买账号">
    <button type="submit">立即购买</button>
</form>
{qr_block}
<small>请保存购买账号。付款成功后，您将获得专属激活码和下载链接。</small>
</main>
<script>
(function () {{
    "use strict";
    const book = document.getElementById("book").value;
    const ref = document.getElementById("ref");
    const key = "ebook_ref:" + book;
    const params = new URLSearchParams(window.location.search);
    try {{
        const incoming = params.get("ref");
        if (incoming) {{
            sessionStorage.setItem(key, incoming);
            ref.value = incoming;
        }} else if (!ref.value) {{
            ref.value = sessionStorage.getItem(key) || "";
        }}
        document.getElementById("purchase")
            .addEventListener("submit", function () {{
                if (!ref.value) {{
                    ref.value = sessionStorage.getItem(key) || "";
                }}
            }});
    }} catch (error) {{
        // 浏览器禁用 sessionStorage 时，仍保留服务端提供的推荐码。
        console.warn("无法保存推荐来源", error);
    }}
}})();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

def single_query_value(
    query: dict[str, list[str]],
    key: str,
    default: str = "",
) -> str:
    values = query.get(key)

    if not values:
        return default

    if len(values) != 1:
        raise APIError(400, "duplicate_query_parameter")

    return values[0]


class OrderHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(
        self,
        address: tuple[str, int],
        service: OrderService,
    ) -> None:
        self.service = service
        super().__init__(address, OrderHandler)


class OrderHandler(BaseHTTPRequestHandler):
    server_version = "EbookOrders/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def service(self) -> OrderService:
        return self.server.service  # type: ignore[attr-defined]

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, fmt: str, *args: Any) -> None:
        # 默认请求日志包含完整 URL，会泄漏 token 和下载签名。
        LOG.info(
            "HTTP client=%s method=%s path=%s",
            self.client_address[0],
            getattr(self, "command", "-"),
            getattr(self, "path", "").split("?", 1)[0][:256],
        )

    def send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if getattr(self, "_checkout_cookie", "") and status == 200:
            self.send_header("Set-Cookie", self._checkout_cookie)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()

        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(
        self,
        status: int,
        payload: dict[str, Any],
    ) -> None:
        self.send_bytes(
            status,
            json_text(payload).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def send_html(
        self,
        status: int,
        content: str,
    ) -> None:
        self.send_bytes(
            status,
            content.encode("utf-8"),
            "text/html; charset=utf-8",
        )

    def send_download(self, path: Path) -> None:
        try:
            stream = path.open("rb")
        except FileNotFoundError as exc:
            raise APIError(404, "book_file_not_found") from exc

        with stream:
            size = os.fstat(stream.fileno()).st_size
            content_type = (
                mimetypes.guess_type(path.name)[0]
                or "application/octet-stream"
            )

            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''"
                + quote(path.name, safe=""),
            )
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

            if self.command != "HEAD":
                shutil.copyfileobj(
                    stream,
                    self.wfile,
                    length=64 * 1024,
                )

    def read_json_request(self) -> tuple[dict[str, Any], str]:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise APIError(400, "unsupported_transfer_encoding")

        lengths = self.headers.get_all("Content-Length", [])

        if len(lengths) != 1:
            self.close_connection = True
            raise APIError(411, "content_length_required")

        raw_length = lengths[0]

        if re.fullmatch(r"[0-9]{1,10}", raw_length) is None:
            self.close_connection = True
            raise APIError(400, "invalid_content_length")

        length = int(raw_length)

        if length > MAX_BODY_BYTES:
            self.close_connection = True
            raise APIError(413, "payload_too_large")

        if length <= 0:
            raise APIError(400, "empty_body")

        if self.headers.get_content_type() != "application/json":
            self.close_connection = True
            raise APIError(415, "unsupported_content_type")

        body = self.rfile.read(length)

        if len(body) != length:
            self.close_connection = True
            raise APIError(400, "incomplete_body")

        return parse_json_body(body)

    def reader_transport(self, *, browser=False) -> str:
        """订单后端只授信受控回环反代，公网不得直接访问后端端口。"""
        origin = self.service.config.origin
        if (not origin or not origin.startswith("https://")
                or self.client_address[0] != "127.0.0.1"
                or self.headers.get_all("Host") != [urlsplit(origin).netloc]
                or self.headers.get_all("X-Forwarded-Proto") != ["https"]
                or (browser and self.headers.get_all("Origin") != [origin])):
            raise APIError(403, "untrusted_origin")
        addresses = self.headers.get_all("X-Real-IP", [])
        try:
            if len(addresses) == 1:
                return str(ipaddress.ip_address(addresses[0]))
        except ValueError:
            pass
        raise APIError(403, "untrusted_source")

    def order_owner(self, db, ref):
        if not re.fullmatch(r"ORD[A-F0-9]{40}", ref):
            raise APIError(403, "access_denied")
        cookies = self.headers.get_all("Cookie", [])
        if len(cookies) != 1:
            raise APIError(403, "access_denied")
        jar = SimpleCookie()
        jar.load(cookies[0])
        cookie = jar.get("__Host-read-" + ref)
        if not cookie or not re.fullmatch("[0-9a-f]{64}", cookie.value):
            raise APIError(403, "access_denied")
        digest = hashlib.sha256(cookie.value.encode()).digest()
        owner = db.execute("""SELECT o.buyer_id,v.owner_digest FROM online_orders v
                              JOIN orders o USING(order_ref) WHERE order_ref=?""", (ref,)).fetchone()
        if not owner or not hmac.compare_digest(owner[1], digest):
            raise APIError(403, "access_denied")
        return owner[0]

    def read_online(self, path):
        source = self.reader_transport(browser=True)
        data, _ = self.read_json_request()
        ref = checked_text(data, "order_ref", required=False, max_length=64)
        cfg = self.service.config
        if path == "/api/redeem":
            with write_db(cfg.db_path) as db:
                principal = self.order_owner(db, ref)
                status = activation_v2.redeem_v2(
                    db, principal, ref, data.get("code"), source,
                    cfg.activation_key(), kid=cfg.key_id)
            # 失败/限流也必须提交。禁止在写事务内抛 HTTP 异常回滚计数。
            if status != 200:
                raise APIError(status, "access_denied")
            return self.send_json(200, {"ok": True})
        name = checked_text(data, "book_key")
        book = cfg.books.get(name)
        if not book or not book.edition:
            raise APIError(404, "not_online")
        with read_db(cfg.db_path) as db:
            allowed = bool(ref) and activation_v2.granted(
                db, self.order_owner(db, ref), ref, name, book.edition)
        try:
            result = online_reader.chapter(cfg.book_dir, book.filename, name, book.edition,
                                           data.get("number"), cfg.content_key(), allowed)
        except (ValueError, OSError, TypeError, KeyError, IndexError) as exc:
            raise APIError(403, "access_denied") from exc
        self.send_json(200, result)

    def dispatch_get(self) -> None:
        location = urlsplit(self.path)

        try:
            query = parse_qs(
                location.query,
                keep_blank_values=True,
                encoding="utf-8",
                errors="strict",
                max_num_fields=32,
            )
        except (ValueError, UnicodeError) as exc:
            raise APIError(400, "invalid_query") from exc

        if not self.service.config.offline_fixture and location.path != "/health":
            self.reader_transport()
        if location.path == "/read":
            name = single_query_value(query, "book")
            book = self.service.config.books.get(name)
            if not book or not book.edition:
                raise APIError(404, "not_online")
            return self.send_html(200, online_reader.page(name, book.title))
        if location.path == "/buy":
            content = self.service.landing_page(
                single_query_value(query, "book"),
                single_query_value(query, "ref"),
            )
            self.send_html(200, content)
            return

        # 买家侧收款码图片（公开，不需要登录，只给已启用的码）
        if location.path.startswith("/payqr/img/"):
            try:
                import pay_qr as _pqr
                qid = int(location.path.rsplit("/", 1)[-1])
                db = self.service.config.db_path
                got = _pqr.get_qr_image(db, qid) if db else None
            except Exception:
                got = None
            if not got:
                raise APIError(404, "not_found")
            raw, mime = got
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "public, max-age=300")
            self.end_headers()
            self.wfile.write(raw)
            return

        if location.path == "/api/activation":
            if not self.service.config.offline_fixture:
                raise APIError(405, "use_authenticated_post")
            result = self.service.query_activation(
                single_query_value(query, "order_ref"),
                single_query_value(query, "token"),
            )
            self.send_json(200, result)
            return

        if location.path == "/download":
            path = self.service.resolve_download(
                single_query_value(query, "ref"),
                single_query_value(query, "expires"),
                single_query_value(query, "sig"),
            )
            self.send_download(path)
            return

        if location.path == "/health":
            with read_db(self.service.config.db_path) as conn:
                conn.execute(
                    "SELECT 1 FROM orders LIMIT 1"
                ).fetchone()

            self.send_json(
                200,
                {
                    "ok": True,
                    "service": "ebook_orders",
                    "time": now_text(),
                },
            )
            return

        raise APIError(404, "not_found")

    def handle_create_order(self, source_ip: str = "") -> None:
        """买家点「立即购买」→ 先建一笔待付款订单，拿到订单号再去扫码。

        为什么必须有这一步：收款码流程里买家要在「我已付款」里填订单号，
        但在此之前系统从没给过他订单号 —— 付款页让他填一个不存在的东西，
        实际结果是这条链路走不通（审计实测：买家只会乱填或直接放弃）。
        所以改成：先落订单（status=unpaid），把订单号显示在收款码旁边，
        卖家确认到账后再把状态推到 paid 并出书。
        """
        payload, _raw = self.read_json_request()
        cfg = self.service.config
        book_key = checked_text(payload, "book_key", max_length=255).strip()
        buyer_id = checked_text(payload, "buyer_id", max_length=255).strip()
        ref_code = checked_text(payload, "ref", required=False, max_length=64).strip()
        book = cfg.books.get(book_key)
        if not book or not book.edition:
            raise APIError(409, "online_edition_required", "新订单须配置在线版次")
        retry_after = self.service.create_order_limiter.check(
            source_ip or self.client_address[0], buyer_id)
        if retry_after:
            err = APIError(429, "rate_limited", "下单过于频繁，请稍后重试")
            err.retry_after = retry_after
            raise err
        cfg.content_key()
        if ref_code and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ref_code):
            raise APIError(400, "bad_ref", "推广码格式不对")
        order_ref = "ORD" + now_bj().strftime("%Y%m%d") + uuid.uuid4().hex.upper()
        owner = secrets.token_hex(32)
        created_at = now_text()

        with write_db(self.service.config.db_path) as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    id, order_ref, buyer_id, buyer_name,
                    book_key, amount_cents, currency,
                    ref_code, activation, stat_sig,
                    status, paid_at, raw_payload, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex,
                    order_ref,
                    buyer_id,
                    "",
                    book_key,
                    book.amount_cents,
                    "CNY",
                    ref_code,
                    "",          # 未付款不出激活码
                    "",
                    "unpaid",    # 待付款；卖家确认后由 pay_qr 推到 paid
                    "",          # 未付款不写 paid_at
                    json_text({"source": "qr_checkout"}),
                    created_at,
                ),
            )

            conn.execute("INSERT INTO online_orders VALUES (?,?,?,?,?)",
                         (order_ref, book.edition, hashlib.sha256(owner.encode()).digest(),
                          cfg.channel, cfg.merchant))

        self._checkout_cookie = (f"__Host-read-{order_ref}={owner}; Path=/; HttpOnly; Secure; "
                                 "SameSite=Strict; Max-Age=2592000")
        self.send_json(200, {
            "ok": True,
            "order_ref": order_ref,
            "amount_cents": book.amount_cents,
            "book_key": book_key,
            "buyer_id": buyer_id,
        })

    def handle_order_delivery(self) -> None:
        """买家交付查询（P0-4 买方路径）。

        收款确认后 v2 码原来只回给卖家后台，买家无任何可见路径：
        /api/activation 要卖家令牌，购买页提交后只说「发到邮箱」。
        这里凭下单时种下的 owner cookie（order_owner 校验）查询：
        未确认只回状态不回码；已付款才重派生同一激活码并给阅读入口。
        码不进 URL、不落日志。
        """
        payload, _raw = self.read_json_request()
        cfg = self.service.config
        ref = checked_text(payload, "order_ref", max_length=64)
        with write_db(cfg.db_path) as db:
            self.order_owner(db, ref)
            order = find_order(db, ref)
            if order is None:
                raise APIError(403, "access_denied")
            result: dict[str, Any] = {
                "ok": True,
                "order_ref": ref,
                "book_key": order["book_key"],
                "activation": "",
            }
            if order["refunded_at"] or order["status"] == "refunded":
                result["state"] = "refunded"
            elif order["status"] in ("paid", "released"):
                online = db.execute(
                    "SELECT edition FROM online_orders WHERE order_ref=?",
                    (ref,),
                ).fetchone()
                result["state"] = "paid"
                if online:
                    result["activation"] = activation_v2.issue_v2(
                        db, ref, cfg.activation_key(),
                        edition=online[0], kid=cfg.key_id)
                    result["reader_url"] = "/read?" + urlencode(
                        {"book": order["book_key"]})
                elif order["activation"]:
                    result["activation"] = order["activation"]
            else:
                claim = None
                if db.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='pay_confirm'"
                ).fetchone():
                    claim = db.execute(
                        "SELECT rejected_at, reject_reason FROM pay_confirm "
                        "WHERE order_ref=?",
                        (ref,),
                    ).fetchone()
                if claim and claim[0]:
                    result["state"] = "rejected"
                    result["reason"] = claim[1] or ""
                elif claim:
                    result["state"] = "pending"
                else:
                    result["state"] = "unpaid"
        self.send_json(200, result)

    def dispatch_post(self) -> None:
        location = urlsplit(self.path)

        if location.path in ("/api/redeem", "/api/chapter"):
            return self.read_online(location.path)
        source_ip = self.client_address[0]
        if not self.service.config.offline_fixture:
            source_ip = self.reader_transport(browser=location.path in ("/api/create-order", "/api/claim-paid", "/api/order-delivery"))
            if location.path == "/api/activation":
                data, _ = self.read_json_request()
                auth = self.headers.get_all("Authorization", [])
                if len(auth) != 1 or not auth[0].startswith("Bearer "):
                    raise APIError(401, "unauthorized")
                result = self.service.query_activation(checked_text(data, "order_ref"), auth[0][7:])
                return self.send_json(200, result)

        if location.path == "/api/order-delivery":
            self.handle_order_delivery()
            return

        if location.path == "/api/create-order":
            self.handle_create_order(source_ip)
            return

        if location.path == "/payment-not-configured":
            self.close_connection = True
            raise APIError(
                503,
                "payment_not_configured",
                "尚未配置外部支付地址 EBOOK_PAYMENT_URL",
            )

        # 买家点「我已付款」：只入队等卖家确认，不直接发书。
        # 单独处理，不走支付回调的签名校验（这里本来就没有第三方签名）。
        if location.path == "/api/claim-paid":
            payload, _raw = self.read_json_request()
            try:
                import pay_qr as _pqr
                db = self.service.config.db_path
                if not db:
                    raise APIError(503, "no_orders_db")
                ref = checked_text(payload, "order_ref", max_length=64)
                with read_db(db) as c:
                    buyer = self.order_owner(c, ref)
                    order = find_order(c, ref)
                if order["status"] != "unpaid":
                    raise APIError(409, "order_not_unpaid")
                r = _pqr.claim_paid(
                    db, ref, buyer_id=buyer, amount_cents=order["amount_cents"],
                    channel=str(payload.get("channel") or ""),
                    note=str(payload.get("note") or ""),
                )
            except _pqr.PayQRError as exc:
                self.send_json(400, {"ok": False, "error": str(exc)})
                return
            self.send_json(200, r)
            return

        if location.path not in (
            "/api/pay/callback",
            "/api/refund/callback",
        ):
            self.close_connection = True
            raise APIError(404, "not_found")

        payload, raw = self.read_json_request()

        if not self.service.config.offline_fixture:
            signatures = self.headers.get_all("X-Callback-Signature", [])
            if len(signatures) != 1:
                raise APIError(401, "bad_sign")
            result = self.service.accept_callback(raw.encode(), signatures[0],
                                                  refund=location.path == "/api/refund/callback")
        elif location.path == "/api/pay/callback":
            result = self.service.pay_callback(payload, raw)
        else:
            result = self.service.refund_callback(payload)

        self.send_json(200, result)

    def run_request(self, method: Callable[[], None]) -> None:
        try:
            method()
        except APIError as exc:
            retry_after = getattr(exc, "retry_after", 0)
            if retry_after:
                body = json_text(exc.payload()).encode("utf-8")
                self.send_response(exc.status)
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Retry-After", str(retry_after))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            else:
                self.send_json(exc.status, exc.payload())
        except AffiliateError:
            LOG.exception("分销服务调用失败")
            self.send_json(
                503,
                {
                    "ok": False,
                    "error": "affiliate_service_failed",
                },
            )
        except sqlite3.Error:
            LOG.exception("订单数据库操作失败")
            self.send_json(
                503,
                {
                    "ok": False,
                    "error": "database_error",
                },
            )
        except ConfigError:
            LOG.exception("服务配置错误")
            self.send_json(
                500,
                {
                    "ok": False,
                    "error": "configuration_error",
                },
            )
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
            LOG.warning("客户端连接中断或超时")
        except Exception:
            LOG.exception("未处理的 HTTP 请求异常")
            self.close_connection = True
            self.send_json(
                500,
                {
                    "ok": False,
                    "error": "internal_error",
                },
            )

    def do_GET(self) -> None:
        self.run_request(self.dispatch_get)

    def do_HEAD(self) -> None:
        self.run_request(self.dispatch_get)

    def do_POST(self) -> None:
        self.run_request(self.dispatch_post)


# ---------------------------------------------------------------------------
# selftest 专用分销契约实现
#
# 此实现只用于临时 SQLite 库，不会作为生产分销引擎的降级替代。
# 原系统未提供创建推广员、设置上下级、模拟提现的公共 API，
# 因此测试夹具在独立数据库中建立可控的三级推荐链。
# ---------------------------------------------------------------------------

TEST_AFF_SCHEMA = """
CREATE TABLE IF NOT EXISTS affiliates (
    code        TEXT PRIMARY KEY,
    parent_code TEXT
);

CREATE TABLE IF NOT EXISTS bindings (
    buyer_id TEXT PRIMARY KEY,
    ref_code TEXT NOT NULL,
    source   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversions (
    order_ref    TEXT PRIMARY KEY,
    buyer_id     TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    product_id   TEXT NOT NULL,
    occurred_at  TEXT NOT NULL,
    status       TEXT NOT NULL,
    void_reason  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS commissions (
    order_ref      TEXT NOT NULL,
    affiliate_code TEXT NOT NULL,
    tier           INTEGER NOT NULL,
    amount_cents   INTEGER NOT NULL,
    status         TEXT NOT NULL,
    PRIMARY KEY (order_ref, tier)
);

CREATE TABLE IF NOT EXISTS calls (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    operation TEXT NOT NULL,
    order_ref TEXT NOT NULL
);
"""


class TestAffiliateEngine:
    RATES = (30, 10, 5)

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    @classmethod
    def initialize(cls, db_path: str) -> None:
        with read_db(db_path) as conn:
            conn.execute("PRAGMA journal_mode = WAL")

            try:
                conn.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + TEST_AFF_SCHEMA
                    + "\nCOMMIT;"
                )
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

        with write_db(db_path) as conn:
            conn.executemany(
                """
                INSERT INTO affiliates (code, parent_code)
                VALUES (?, ?)
                """,
                [
                    ("carol", None),
                    ("bob", "carol"),
                    ("alice", "bob"),
                ],
            )

    def bind_referral(
        self,
        buyer_id: str,
        ref_code: str,
        source: str = "link",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        with write_db(self.db_path) as conn:
            affiliate = conn.execute(
                "SELECT code FROM affiliates WHERE code = ?",
                (ref_code,),
            ).fetchone()

            if affiliate is None:
                return False, "ref_not_found", None

            already = conn.execute(
                """
                SELECT buyer_id, ref_code, source
                FROM bindings
                WHERE buyer_id = ?
                """,
                (buyer_id,),
            ).fetchone()

            if already is not None:
                return False, "already_bound", dict(already)

            if buyer_id == ref_code:
                return False, "self_referral", None

            conn.execute(
                """
                INSERT INTO bindings (buyer_id, ref_code, source)
                VALUES (?, ?, ?)
                """,
                (buyer_id, ref_code, source),
            )

            return (
                True,
                "bound",
                {
                    "buyer_id": buyer_id,
                    "ref_code": ref_code,
                    "source": source,
                },
            )

    def record_conversion(
        self,
        order_ref: str,
        buyer_id: str,
        amount_cents: int,
        product_id: str = "",
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        with write_db(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO calls (operation, order_ref)
                VALUES (?, ?)
                """,
                ("record_conversion", order_ref),
            )

            old = conn.execute(
                """
                SELECT * FROM conversions
                WHERE order_ref = ?
                """,
                (order_ref,),
            ).fetchone()

            if old is not None:
                if (
                    old["buyer_id"] != buyer_id
                    or old["amount_cents"] != amount_cents
                    or old["product_id"] != product_id
                ):
                    return {
                        "ok": False,
                        "error": "conversion_conflict",
                    }

                return {
                    "ok": True,
                    "duplicate": True,
                    "order_ref": order_ref,
                }

            conn.execute(
                """
                INSERT INTO conversions (
                    order_ref, buyer_id, amount_cents,
                    product_id, occurred_at, status
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    order_ref,
                    buyer_id,
                    amount_cents,
                    product_id,
                    occurred_at or now_text(),
                    "pending",
                ),
            )

            binding = conn.execute(
                """
                SELECT ref_code FROM bindings
                WHERE buyer_id = ?
                """,
                (buyer_id,),
            ).fetchone()

            current = binding["ref_code"] if binding else None
            seen: set[str] = set()
            commission_count = 0

            for tier, rate in enumerate(self.RATES, start=1):
                if not current or current in seen:
                    break

                seen.add(current)

                affiliate = conn.execute(
                    """
                    SELECT code, parent_code
                    FROM affiliates
                    WHERE code = ?
                    """,
                    (current,),
                ).fetchone()

                if affiliate is None:
                    break

                commission = amount_cents * rate // 100

                if commission > 0:
                    conn.execute(
                        """
                        INSERT INTO commissions (
                            order_ref, affiliate_code,
                            tier, amount_cents, status
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            order_ref,
                            current,
                            tier,
                            commission,
                            "pending",
                        ),
                    )
                    commission_count += 1

                current = affiliate["parent_code"]

            return {
                "ok": True,
                "order_ref": order_ref,
                "commission_count": commission_count,
            }

    def release_commissions(
        self,
        order_ref: str,
    ) -> dict[str, Any]:
        with write_db(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO calls (operation, order_ref)
                VALUES (?, ?)
                """,
                ("release_commissions", order_ref),
            )

            conversion = conn.execute(
                """
                SELECT status FROM conversions
                WHERE order_ref = ?
                """,
                (order_ref,),
            ).fetchone()

            if conversion is None:
                return {
                    "ok": False,
                    "error": "conversion_not_found",
                }

            if conversion["status"] == "void":
                return {
                    "ok": False,
                    "error": "conversion_void",
                }

            cursor = conn.execute(
                """
                UPDATE commissions
                SET status = ?
                WHERE order_ref = ? AND status = ?
                """,
                ("available", order_ref, "pending"),
            )

            conn.execute(
                """
                UPDATE conversions
                SET status = ?
                WHERE order_ref = ? AND status = ?
                """,
                ("released", order_ref, "pending"),
            )

            return {
                "ok": True,
                "released": cursor.rowcount,
            }

    def void_conversion(
        self,
        order_ref: str,
        reason: str,
    ) -> dict[str, Any]:
        with write_db(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO calls (operation, order_ref)
                VALUES (?, ?)
                """,
                ("void_conversion", order_ref),
            )

            conversion = conn.execute(
                """
                SELECT status FROM conversions
                WHERE order_ref = ?
                """,
                (order_ref,),
            ).fetchone()

            if conversion is None:
                return {
                    "ok": False,
                    "error": "conversion_not_found",
                }

            if conversion["status"] == "void":
                return {
                    "ok": True,
                    "duplicate": True,
                }

            paid = conn.execute(
                """
                SELECT 1 FROM commissions
                WHERE order_ref = ? AND status = ?
                LIMIT 1
                """,
                (order_ref, "paid"),
            ).fetchone()

            if paid is not None:
                return {
                    "ok": False,
                    "error": "commission_withdrawn",
                }

            cursor = conn.execute(
                """
                UPDATE commissions
                SET status = ?
                WHERE order_ref = ?
                  AND status IN (?, ?)
                """,
                ("void", order_ref, "pending", "available"),
            )

            conn.execute(
                """
                UPDATE conversions
                SET status = ?, void_reason = ?
                WHERE order_ref = ?
                """,
                ("void", reason, order_ref),
            )

            return {
                "ok": True,
                "voided": cursor.rowcount,
            }

    def get_balance(
        self,
        affiliate_code: str,
    ) -> dict[str, int]:
        with read_db(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT status, COALESCE(SUM(amount_cents), 0) AS amount
                FROM commissions
                WHERE affiliate_code = ?
                  AND status IN (?, ?, ?)
                GROUP BY status
                """,
                (
                    affiliate_code,
                    "pending",
                    "available",
                    "paid",
                ),
            ).fetchall()

        result = {
            "pending": 0,
            "available": 0,
            "paid": 0,
        }

        for row in rows:
            result[row["status"]] = row["amount"]

        result["total"] = (
            result["pending"]
            + result["available"]
            + result["paid"]
        )

        return result

    def simulate_withdrawal(
        self,
        order_ref: str,
    ) -> None:
        with write_db(self.db_path) as conn:
            cursor = conn.execute(
                """
                UPDATE commissions
                SET status = ?
                WHERE order_ref = ? AND status = ?
                """,
                ("paid", order_ref, "available"),
            )

            if cursor.rowcount == 0:
                raise AssertionError("没有可提现佣金")

    def commissions(
        self,
        order_ref: str,
    ) -> list[dict[str, Any]]:
        with read_db(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT affiliate_code, tier, amount_cents, status
                FROM commissions
                WHERE order_ref = ?
                ORDER BY tier
                """,
                (order_ref,),
            ).fetchall()

            return [dict(row) for row in rows]

    def call_count(
        self,
        operation: str,
        order_ref: str,
    ) -> int:
        with read_db(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM calls
                WHERE operation = ? AND order_ref = ?
                """,
                (operation, order_ref),
            ).fetchone()

            return row["n"]

    def binding(
        self,
        buyer_id: str,
    ) -> str | None:
        with read_db(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT ref_code
                FROM bindings
                WHERE buyer_id = ?
                """,
                (buyer_id,),
            ).fetchone()

            return row["ref_code"] if row else None


# ---------------------------------------------------------------------------
# selftest：不监听端口，通过内存 HTTP 请求直接执行真实 Handler
# ---------------------------------------------------------------------------

class MemorySocket:
    def __init__(self, request: bytes) -> None:
        self.input = io.BytesIO(request)
        self.output = io.BytesIO()

    def makefile(
        self,
        mode: str,
        buffering: int = -1,
    ) -> io.BytesIO:
        if "r" in mode:
            return self.input
        return self.output

    def sendall(self, data: bytes) -> None:
        self.output.write(data)

    def settimeout(self, timeout: int) -> None:
        return None


class MemoryServer:
    def __init__(self, service: OrderService) -> None:
        self.service = service


def memory_http(
    service: OrderService,
    method: str,
    target: str,
    payload: dict[str, Any] | None = None,
    *,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    if body is None:
        body = (
            json_text(payload).encode("utf-8")
            if payload is not None
            else b""
        )

    headers = [
        f"{method} {target} HTTP/1.1",
        "Host: localhost",
        "Connection: close",
    ]

    if method == "POST":
        headers.extend(
            [
                "Content-Type: application/json",
                f"Content-Length: {len(body)}",
            ]
        )

    raw_request = (
        "\r\n".join(headers) + "\r\n\r\n"
    ).encode("ascii") + body

    socket = MemorySocket(raw_request)

    OrderHandler(
        socket,  # type: ignore[arg-type]
        ("127.0.0.1", 12345),
        MemoryServer(service),  # type: ignore[arg-type]
    )

    raw_response = socket.output.getvalue()
    raw_headers, separator, response_body = raw_response.partition(
        b"\r\n\r\n"
    )

    if not separator:
        raise AssertionError("HTTP 响应缺少头部结束标记")

    lines = raw_headers.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])

    response_headers: dict[str, str] = {}
    for line in lines[1:]:
        name, value = line.split(":", 1)
        response_headers[name.lower()] = value.strip()

    expected_length = response_headers.get("content-length")

    if (
        expected_length is not None
        and method != "HEAD"
        and int(expected_length) != len(response_body)
    ):
        raise AssertionError("HTTP Content-Length 不一致")

    return status, response_headers, response_body


def memory_json(
    service: OrderService,
    method: str,
    target: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    status, _, body = memory_http(
        service,
        method,
        target,
        payload,
    )

    return status, json.loads(body.decode("utf-8"))


def require(condition: bool, message: str) -> None:
    # 不使用 assert，确保 python -O 下测试仍然有效。
    if not condition:
        raise AssertionError(message)


def reference_activation(
    buyer: str,
    book: str,
    secret: str,
) -> str:
    """
    独立按题目中 commercialize.py 的原始代码计算。
    """
    msg = f"{buyer}|{book}".encode("utf-8")
    return hmac.new(
        secret.encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()[:12].upper()


def reference_stat_signature(
    buyer: str,
    book: str,
    secret: str,
    mode: str,
) -> str:
    """
    独立计算统计签名，不调用被测函数。
    """
    options: dict[str, Any] = {}

    if mode in ("compact", "default"):
        options["ensure_ascii"] = False

    if mode in ("compact", "compact-ascii"):
        options["separators"] = (",", ":")

    serialized = json.dumps(
        ["stat-v1", buyer, book],
        **options,
    )

    digest = hmac.digest(
        secret.encode("utf-8"),
        serialized.encode("utf-8"),
        "sha256",
    )

    return digest.hex()[:16]


def load_commercialize_references() -> dict[str, Callable[..., str]]:
    """正常导入真实出书模块，避免 AST 提取遗漏依赖。"""
    from commercialize import make_activation, make_stat_signature
    return {"make_activation": make_activation, "make_stat_signature": make_stat_signature}


class TestContext:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.db_path = str(directory / "orders.db")
        self.aff_db_path = str(directory / "aff.db")
        self.book_dir = directory / "books"
        self.book_dir.mkdir()

        (self.book_dir / "test.html").write_text(
            "<!doctype html><title>测试书</title>",
            encoding="utf-8",
        )

        init_db(self.db_path)
        TestAffiliateEngine.initialize(self.aff_db_path)

        mode = os.environ.get("EBOOK_STAT_JSON", "compact")

        # 临时随机密钥，既不依赖也不读取生产密钥。
        self.config = Config(
            db_path=self.db_path,
            aff_db_path=self.aff_db_path,
            offline_fixture=True,
            pay_secret=secrets.token_hex(32),
            act_secret=secrets.token_hex(32),
            order_token=secrets.token_urlsafe(32),
            hold_days=7,
            payment_url="https://payments.example.invalid/checkout",
            books={
                "测试书": Book(
                    title="测试书",
                    amount_cents=9900,
                    description="测试商品",
                    filename="test.html",
                ),
                "x": Book(
                    title="测试电子书",
                    amount_cents=9900,
                    description="落地页测试",
                    filename="test.html",
                ),
            },
            book_dir=self.book_dir,
            stat_json=mode,
        )

        self.service = OrderService(
            self.config,
            lambda: TestAffiliateEngine(self.aff_db_path),
        )

        self.engine = TestAffiliateEngine(self.aff_db_path)

    def payload(
        self,
        order_ref: str,
        *,
        buyer: str | None = None,
        ref: str = "alice",
        book: str = "测试书",
        amount: int = 9900,
        ts: int | None = None,
        refund: bool = False,
    ) -> dict[str, Any]:
        if buyer is None:
            buyer = f"buyer_{order_ref}"

        if ts is None:
            ts = unix_time()

        # 测试签名从规定的原始消息独立算出，
        # 避免签名生成与签名验证同时写错却仍然通过。
        message = f"{order_ref}|{buyer}|{amount}|{ts}"
        if refund:
            message = "refund|" + message

        sign = hmac.digest(
            self.config.pay_secret.encode("utf-8"),
            message.encode("utf-8"),
            "sha256",
        ).hex()

        result: dict[str, Any] = {
            "order_ref": order_ref,
            "buyer_id": buyer,
            "amount_cents": amount,
            "ts": ts,
            "sign": sign,
        }

        if refund:
            result["reason"] = "测试退款"
        else:
            result.update(
                {
                    "buyer_name": "张三",
                    "book_key": book,
                    "ref": ref,
                }
            )

        return result

    def pay(
        self,
        order_ref: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        status, result = memory_json(
            self.service,
            "POST",
            "/api/pay/callback",
            self.payload(order_ref, **kwargs),
        )

        require(
            status == 200 and result.get("ok") is True,
            f"支付失败：{status} {result}",
        )

        return result

    def refund(
        self,
        order_ref: str,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        return memory_json(
            self.service,
            "POST",
            "/api/refund/callback",
            self.payload(
                order_ref,
                refund=True,
                **kwargs,
            ),
        )

    def set_age(self, order_ref: str, days: int) -> None:
        paid_at = format_time(
            now_bj() - timedelta(days=days)
        )

        with write_db(self.db_path) as conn:
            cursor = conn.execute(
                """
                UPDATE orders
                SET paid_at = ?
                WHERE order_ref = ?
                """,
                (paid_at, order_ref),
            )

            require(
                cursor.rowcount == 1,
                f"无法设置订单时间：{order_ref}",
            )

    def order(self, order_ref: str) -> dict[str, Any]:
        row = get_order(self.db_path, order_ref)
        if row is None:
            raise AssertionError(f"订单不存在：{order_ref}")
        return row

    def order_count(self, order_ref: str) -> int:
        with read_db(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM orders
                WHERE order_ref = ?
                """,
                (order_ref,),
            ).fetchone()

            return row["n"]


def test_activation(ctx: TestContext) -> None:
    refs = load_commercialize_references()
    reference = refs.get(
        "make_activation",
        reference_activation,
    )

    cases = [
        ("u_123", "AI员工与Agent工程化"),
        ("张三@example.com", "测试书"),
        ("用户😀", '含有"引号"和反斜杠\\的书'),
        ("buyer", "book"),
        (" 账号 ", " 空格 "),
        ("A|B", "C"),
        ("", ""),
    ]

    for buyer, book in cases:
        secret = ctx.config.act_secret
        actual = make_activation(buyer, book, secret)
        expected = reference(buyer, book, secret)

        require(
            actual.encode("utf-8") == expected.encode("utf-8"),
            f"激活码不一致：{buyer!r} {book!r}",
        )

        require(
            re.fullmatch(r"[0-9A-F]{12}", actual) is not None,
            "激活码格式错误",
        )


def test_stat_signature(ctx: TestContext) -> None:
    refs = load_commercialize_references()
    real_reference = refs.get("make_stat_signature")

    cases = [
        ("u_123", "AI员工与Agent工程化"),
        ("张三@example.com", "测试书"),
        ("用户😀", '含有"引号"和反斜杠\\的书'),
        ("buyer", "book"),
        ("", ""),
    ]

    for buyer, book in cases:
        secret = ctx.config.act_secret
        actual = make_stat_signature(
            buyer,
            book,
            secret,
            ctx.config.stat_json,
        )

        if real_reference is not None:
            expected = real_reference(
                buyer,
                book,
                secret,
            )
        else:
            expected = reference_stat_signature(
                buyer,
                book,
                secret,
                ctx.config.stat_json,
            )

        require(
            actual.encode("utf-8") == expected.encode("utf-8"),
            "统计签名不一致，请检查 commercialize.py 的 "
            "json.dumps 参数及 EBOOK_STAT_JSON 配置",
        )

        require(
            re.fullmatch(r"[0-9a-f]{64}", actual) is not None,
            "统计签名格式错误（应为 64 位小写 hex，与 commercialize.py 一致）",
        )


def test_valid_payment(ctx: TestContext) -> None:
    result = ctx.pay("T03")
    row = ctx.order("T03")

    require(
        re.fullmatch(
            r"[A-F0-9]{12}",
            result["activation"],
        ) is not None,
        "激活码不是 12 位大写十六进制",
    )

    require(row["status"] == "paid", "订单状态错误")
    require(row["amount_cents"] == 9900, "支付金额错误")
    require(row["buyer_name"] == "张三", "买家名称错误")
    require(row["activation"] == result["activation"], "发码未落库")
    require(len(row["stat_sig"]) == 64, "统计签名未落库（应为 64 位）")
    require(row["currency"] == "CNY", "货币错误")
    require(result["book_key"] == "测试书", "返回书名错误")
    require(
        result["download_url"].startswith("/download?ref="),
        "未返回下载 URL",
    )

    raw = json.loads(row["raw_payload"])
    require(raw["order_ref"] == "T03", "原始回调未正确保存")


def test_bad_signature(ctx: TestContext) -> None:
    payload = ctx.payload("T04")
    original = payload["sign"]

    payload["sign"] = (
        ("0" if original[0] != "0" else "1")
        + original[1:]
    )

    status, result = memory_json(
        ctx.service,
        "POST",
        "/api/pay/callback",
        payload,
    )

    require(status == 401, "错误签名没有返回 401")
    require(result == {"ok": False, "error": "bad_sign"}, str(result))
    require(ctx.order_count("T04") == 0, "错误签名创建了订单")


def test_expired_signature(ctx: TestContext) -> None:
    for suffix, delta in (("past", -600), ("future", 600)):
        order_ref = "T05_" + suffix
        payload = ctx.payload(
            order_ref,
            ts=unix_time() + delta,
        )

        status, result = memory_json(
            ctx.service,
            "POST",
            "/api/pay/callback",
            payload,
        )

        require(status == 401, "过期时间戳没有返回 401")
        require(result["error"] == "expired", str(result))
        require(ctx.order_count(order_ref) == 0, "过期请求创建了订单")


def test_idempotency(ctx: TestContext) -> None:
    first = ctx.pay("T06")
    before = ctx.engine.commissions("T06")
    second = ctx.pay("T06")
    after = ctx.engine.commissions("T06")

    require(
        first["activation"] == second["activation"],
        "重复支付返回了不同激活码",
    )
    require(before == after, "重复支付改变了佣金")
    require(len(after) == 3, "三级佣金数量错误")
    require(ctx.order_count("T06") == 1, "订单数量不是 1")
    require(
        ctx.engine.call_count("record_conversion", "T06") == 1,
        "重复调用了 record_conversion",
    )


def test_three_level_referral(ctx: TestContext) -> None:
    ctx.pay(
        "T07",
        buyer="u_三级分销",
        ref="alice",
    )

    require(
        ctx.engine.binding("u_三级分销") == "alice",
        "买家没有正确绑定推荐人",
    )

    actual = ctx.engine.commissions("T07")
    expected = [
        {
            "affiliate_code": "alice",
            "tier": 1,
            "amount_cents": 2970,
            "status": "pending",
        },
        {
            "affiliate_code": "bob",
            "tier": 2,
            "amount_cents": 990,
            "status": "pending",
        },
        {
            "affiliate_code": "carol",
            "tier": 3,
            "amount_cents": 495,
            "status": "pending",
        },
    ]

    require(actual == expected, f"三级佣金错误：{actual}")

    for code, amount in (
        ("alice", 2970),
        ("bob", 990),
        ("carol", 495),
    ):
        balance = ctx.engine.get_balance(code)
        require(
            balance["pending"] == amount,
            f"{code} 待释放佣金错误",
        )
        require(
            balance["available"] == 0,
            f"{code} 在观察期内出现可提现佣金",
        )


def test_no_referral(ctx: TestContext) -> None:
    result = ctx.pay("T08", ref="")

    require(len(result["activation"]) == 12, "没有正常发码")
    require(ctx.order("T08")["status"] == "paid", "订单状态错误")
    require(ctx.engine.commissions("T08") == [], "无推荐人产生佣金")
    require(
        ctx.engine.binding("buyer_T08") is None,
        "无推荐人却创建了绑定",
    )


def test_invalid_referral(ctx: TestContext) -> None:
    result = ctx.pay(
        "T09",
        ref="推广码不存在",
    )

    require(len(result["activation"]) == 12, "无效推荐码阻止了发码")
    require(ctx.order("T09")["status"] == "paid", "订单状态错误")
    require(ctx.engine.commissions("T09") == [], "无效推荐码产生佣金")
    require(
        ctx.engine.binding("buyer_T09") is None,
        "无效推荐码被绑定",
    )


def test_pending_refund(ctx: TestContext) -> None:
    ctx.pay("T10")

    status, result = ctx.refund("T10")

    require(status == 200, f"退款失败：{result}")
    require(result["status"] == "refunded", "退款结果状态错误")

    row = ctx.order("T10")
    require(row["status"] == "refunded", "退款状态未落库")
    require(bool(row["refunded_at"]), "未记录退款时间")

    commissions = ctx.engine.commissions("T10")

    require(
        len(commissions) == 3
        and all(item["status"] == "void" for item in commissions),
        "待释放佣金未全部撤销",
    )

    repeated_status, repeated_result = ctx.refund("T10")

    require(repeated_status == 200, "重复退款未幂等成功")
    require(
        repeated_result["refunded_at"] == result["refunded_at"],
        "重复退款修改了原退款时间",
    )
    require(
        ctx.engine.call_count("void_conversion", "T10") == 1,
        "重复退款多次调用了 void_conversion",
    )


def test_withdrawn_refund(ctx: TestContext) -> None:
    ctx.pay("T11")
    ctx.set_age("T11", 8)

    settled = ctx.service.settle()
    require(settled["released"] == 1, "测试订单未释放")

    ctx.engine.simulate_withdrawal("T11")

    status, result = ctx.refund("T11")

    require(status == 409, f"已提现退款没有拒绝：{result}")
    require(
        result["error"] == "commission_withdrawn",
        "已提现退款错误码不明确",
    )

    row = ctx.order("T11")
    require(row["status"] == "released", "拒绝退款后改变了订单状态")
    require(row["refunded_at"] is None, "拒绝退款后写入退款时间")

    commissions = ctx.engine.commissions("T11")
    require(
        all(item["status"] == "paid" for item in commissions),
        "错误扣除了已提现佣金",
    )


def test_settlement_age(ctx: TestContext) -> None:
    ctx.pay("T12_OLD")
    ctx.pay("T12_NEW")

    ctx.set_age("T12_OLD", 8)
    ctx.set_age("T12_NEW", 1)

    result = ctx.service.settle()

    require(result["ok"] is True, str(result))
    require(result["released"] == 1, "到期订单释放数量错误")

    old_order = ctx.order("T12_OLD")
    new_order = ctx.order("T12_NEW")

    require(old_order["status"] == "released", "8 天订单未释放")
    require(bool(old_order["released_at"]), "未保存释放时间")
    require(new_order["status"] == "paid", "1 天订单被提前释放")
    require(new_order["released_at"] is None, "新订单存在释放时间")

    require(
        all(
            item["status"] == "available"
            for item in ctx.engine.commissions("T12_OLD")
        ),
        "到期佣金没有进入 available",
    )

    require(
        all(
            item["status"] == "pending"
            for item in ctx.engine.commissions("T12_NEW")
        ),
        "未到期佣金状态错误",
    )


def test_repeated_settlement(ctx: TestContext) -> None:
    ctx.pay("T13")
    ctx.set_age("T13", 8)

    first = ctx.service.settle()
    balance_before = ctx.engine.get_balance("alice")
    released_at = ctx.order("T13")["released_at"]

    second = ctx.service.settle()
    balance_after = ctx.engine.get_balance("alice")

    require(first["released"] == 1, "第一次未正常释放")
    require(second["released"] == 0, "重复执行再次释放")
    require(balance_before == balance_after, "重复执行改变余额")
    require(
        ctx.order("T13")["released_at"] == released_at,
        "重复执行修改释放时间",
    )
    require(
        ctx.engine.call_count("release_commissions", "T13") == 1,
        "重复调用 release_commissions",
    )


def test_landing_page(ctx: TestContext) -> None:
    status, headers, body = memory_http(
        ctx.service,
        "GET",
        "/buy?book=x&ref=alice",
    )

    page = body.decode("utf-8")

    require(status == 200, "落地页没有返回 200")
    require(
        headers["content-type"].startswith("text/html"),
        "落地页 Content-Type 错误",
    )

    require(
        re.search(
            r'<input\s+type="hidden"\s+name="ref"'
            r'[^>]*value="alice"',
            page,
        ) is not None,
        "落地页缺少 ref 隐藏字段",
    )

    require('name="buyer_id"' in page, "缺少买家账号字段")
    require('name="book_key"' in page, "缺少商品隐藏字段")
    require("sessionStorage.setItem" in page, "没有保存推荐码")
    require("sessionStorage.getItem" in page, "没有恢复推荐码")
    require("ebook_ref:" in page, "推荐码缓存未按书区分")
    require("¥99.00" in page, "商品价格显示错误")
    require("测试电子书" in page, "未显示商品标题")


def test_concurrent_payment(ctx: TestContext) -> None:
    payload = ctx.payload("T15")
    barrier = threading.Barrier(10)

    def worker() -> tuple[int, dict[str, Any]]:
        barrier.wait(timeout=15)
        return memory_json(
            ctx.service,
            "POST",
            "/api/pay/callback",
            payload,
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [
            pool.submit(worker)
            for _ in range(10)
        ]
        results = [
            future.result(timeout=60)
            for future in futures
        ]

    require(
        all(
            status == 200 and result.get("ok") is True
            for status, result in results
        ),
        f"并发回调存在失败：{results}",
    )

    codes = {
        result["activation"]
        for _, result in results
    }

    require(len(codes) == 1, "并发回调产生不同激活码")
    require(ctx.order_count("T15") == 1, "并发回调产生重复订单")

    commissions = ctx.engine.commissions("T15")

    require(len(commissions) == 3, "并发回调产生重复佣金组")
    require(
        sum(item["amount_cents"] for item in commissions) == 4455,
        "并发回调佣金总额错误",
    )
    require(
        ctx.engine.call_count("record_conversion", "T15") == 1,
        "并发回调重复调用 record_conversion",
    )


def test_released_unpaid_refund(ctx: TestContext) -> None:
    ctx.pay("T16")
    ctx.set_age("T16", 8)
    ctx.service.settle()

    before = ctx.engine.get_balance("alice")

    require(before["available"] == 2970, "释放后余额错误")

    status, result = ctx.refund("T16")

    require(status == 200, f"已释放未提现退款失败：{result}")
    require(ctx.order("T16")["status"] == "refunded", "订单未退款")

    after = ctx.engine.get_balance("alice")

    require(after["available"] == 0, "可用佣金未回退")
    require(after["total"] == 0, "撤销后佣金总额错误")


def test_activation_authorization(ctx: TestContext) -> None:
    result = ctx.pay("T17")

    status, unauthorized = memory_json(
        ctx.service,
        "GET",
        "/api/activation?order_ref=T17&token="
        + quote(secrets.token_urlsafe(24)),
    )

    require(status == 401, "错误鉴权令牌没有被拒绝")
    require(unauthorized["error"] == "unauthorized", str(unauthorized))

    url = "/api/activation?" + urlencode(
        {
            "order_ref": "T17",
            "token": ctx.config.order_token,
        }
    )

    status, authorized = memory_json(
        ctx.service,
        "GET",
        url,
    )

    require(status == 200, "正确鉴权令牌查询失败")
    require(
        authorized["activation"] == result["activation"],
        "查询激活码与支付结果不一致",
    )

    ctx.refund("T17")

    status, refunded = memory_json(ctx.service, "GET", url)

    require(status == 409, "退款后仍可查询激活码")
    require(refunded["error"] == "order_refunded", str(refunded))


def test_download(ctx: TestContext) -> None:
    result = ctx.pay("T18")

    status, headers, body = memory_http(
        ctx.service,
        "GET",
        result["download_url"],
    )

    require(status == 200, "签名下载失败")
    require(
        body == (ctx.book_dir / "test.html").read_bytes(),
        "下载文件内容错误",
    )
    require(
        headers["content-disposition"].startswith("attachment"),
        "电子书不是附件下载",
    )

    invalid_url = result["download_url"] + "0"

    status, _ = memory_json(
        ctx.service,
        "GET",
        invalid_url,
    )

    require(status == 401, "被修改的下载签名未拒绝")

    ctx.refund("T18")

    status, refunded = memory_json(
        ctx.service,
        "GET",
        result["download_url"],
    )

    require(status == 403, "退款后仍然允许下载")
    require(refunded["error"] == "order_refunded", str(refunded))


def test_refund_signature_domain(ctx: TestContext) -> None:
    ctx.pay("T19")

    payment_payload = ctx.payload("T19")

    status, result = memory_json(
        ctx.service,
        "POST",
        "/api/refund/callback",
        payment_payload,
    )

    require(status == 401, "支付签名可以用于退款")
    require(result["error"] == "bad_sign", str(result))
    require(ctx.order("T19")["status"] == "paid", "伪退款改变了状态")


def test_integer_amounts(ctx: TestContext) -> None:
    payload = ctx.payload("T20")
    payload["amount_cents"] = True

    status, result = memory_json(
        ctx.service,
        "POST",
        "/api/pay/callback",
        payload,
    )

    require(status == 400, "布尔值被当作金额")
    require(result["error"] == "invalid_amount_cents", str(result))

    payload = ctx.payload("T20_NEG", amount=-1)

    status, result = memory_json(
        ctx.service,
        "POST",
        "/api/pay/callback",
        payload,
    )

    require(status == 400, "负金额未被拒绝")

    payload = ctx.payload("T20_DECIMAL")
    raw = json_text(payload).replace(
        '"amount_cents":9900',
        '"amount_cents":9900.00',
    ).encode("utf-8")

    status, _, body = memory_http(
        ctx.service,
        "POST",
        "/api/pay/callback",
        body=raw,
    )

    require(status == 400, "浮点金额未被拒绝")
    require(json.loads(body)["error"] == "invalid_json", str(body))


def test_order_conflict(ctx: TestContext) -> None:
    original = ctx.pay("T21")

    different = ctx.payload(
        "T21",
        buyer="another_buyer",
    )

    status, result = memory_json(
        ctx.service,
        "POST",
        "/api/pay/callback",
        different,
    )

    require(status == 409, "冲突支付单号未拒绝")
    require(result["error"] == "order_conflict", str(result))
    require(
        ctx.order("T21")["activation"] == original["activation"],
        "冲突回调覆盖了原激活码",
    )

    status, result = ctx.refund("T21", amount=1)

    require(status == 409, "不匹配的退款金额未拒绝")
    require(result["error"] == "order_conflict", str(result))
    require(ctx.order("T21")["status"] == "paid", "错误退款改变订单")


SELFTEST_CASES: list[
    tuple[str, Callable[[TestContext], None]]
] = [
    ("激活码算法逐字节一致", test_activation),
    ("统计签名算法逐字节一致", test_stat_signature),
    ("正确支付签名及 12 位大写激活码", test_valid_payment),
    ("错误支付签名拒绝", test_bad_signature),
    ("过去及未来 600 秒时间戳拒绝", test_expired_signature),
    ("支付幂等，激活码和佣金不重复", test_idempotency),
    ("自动推荐绑定及三级 30/10/5% 佣金", test_three_level_referral),
    ("无 ref 正常发码且无佣金", test_no_referral),
    ("无效 ref 不影响已支付订单", test_invalid_referral),
    ("未释放退款及重复退款幂等", test_pending_refund),
    ("已释放已提现退款返回 409", test_withdrawn_refund),
    ("settle 释放 8 天订单，保留 1 天订单", test_settlement_age),
    ("settle 重复执行不重复释放", test_repeated_settlement),
    ("落地页、ref 隐藏字段及 sessionStorage", test_landing_page),
    ("10 线程并发回调仅一笔订单和一组佣金", test_concurrent_payment),
    ("已释放未提现佣金可正常撤销", test_released_unpaid_refund),
    ("激活码查询鉴权及退款后拒绝查询", test_activation_authorization),
    ("签名下载及退款后禁止下载", test_download),
    ("支付签名与退款签名隔离", test_refund_signature_domain),
    ("整数金额校验及浮点金额拒绝", test_integer_amounts),
    ("订单号冲突及退款金额不匹配拒绝", test_order_conflict),
]


def run_selftests() -> int:
    passed = 0
    failed = 0

    commercialize_path = Path(__file__).resolve().with_name(
        "commercialize.py"
    )

    print("ebook_orders.py selftest")
    print("订单库：独立临时 SQLite")
    print("分销库：独立临时 SQLite 契约测试实现")
    print("HTTP：内存请求，不监听端口")

    if commercialize_path.is_file():
        print("算法对照：同目录 commercialize.py 真实纯函数")
    else:
        print(
            "算法对照：题目提供的激活码源码及独立统计签名参考实现"
        )

    print(
        "统计 JSON 模式："
        + os.environ.get("EBOOK_STAT_JSON", "compact")
    )
    print("-" * 72)

    old_level = LOG.level
    LOG.setLevel(logging.ERROR)

    try:
        with tempfile.TemporaryDirectory(
            prefix="ebook_orders_selftest_"
        ) as root:
            root_path = Path(root)

            for index, (name, test) in enumerate(
                SELFTEST_CASES,
                start=1,
            ):
                directory = root_path / f"case_{index:02d}"
                directory.mkdir()

                try:
                    # 每项测试拥有自己的数据库，避免顺序依赖和余额污染。
                    ctx = TestContext(directory)
                    test(ctx)
                except Exception:
                    failed += 1
                    print(
                        f"[{index:02d}] FAIL  {name}",
                        flush=True,
                    )
                    traceback.print_exc(file=sys.stdout)
                else:
                    passed += 1
                    print(
                        f"[{index:02d}] PASS  {name}",
                        flush=True,
                    )
    finally:
        LOG.setLevel(old_level)

    print("-" * 72)
    print(
        f"总数：{len(SELFTEST_CASES)}  "
        f"PASS：{passed}  FAIL：{failed}"
    )

    return 0 if failed == 0 else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def positive_limit(value: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是整数") from exc

    if not 1 <= result <= 10000:
        raise argparse.ArgumentTypeError("必须介于 1 和 10000 之间")

    return result


def amount_argument(value: str) -> int:
    if re.fullmatch(r"[0-9]+", value) is None:
        raise argparse.ArgumentTypeError("金额必须为正整数，单位为分")

    try:
        amount = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("金额无效") from exc

    if not valid_amount(amount):
        raise argparse.ArgumentTypeError("金额超出允许范围")

    return amount


def port_argument(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("端口必须为整数") from exc

    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须介于 1 和 65535 之间")

    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ebook_orders.py",
        description="电子书订单、发码、分佣桥接服务",
    )

    parser.add_argument(
        "--db",
        default="orders.db",
        help="订单 SQLite 数据库路径，默认 orders.db",
    )

    parser.add_argument(
        "--selftest",
        action="store_true",
        help="运行全部自测，与 selftest 子命令等价",
    )

    parser.add_argument(
        "--verbose",
        action="store_true",
        help="显示详细运行日志",
    )

    commands = parser.add_subparsers(
        dest="command",
        metavar="COMMAND",
    )

    commands.add_parser(
        "init",
        help="初始化订单数据库",
    )

    serve = commands.add_parser(
        "serve",
        help="启动多线程 HTTP 服务",
    )

    serve.add_argument(
        "--host",
        default="127.0.0.1",
        help="监听地址，默认 127.0.0.1",
    )

    serve.add_argument(
        "--port",
        type=port_argument,
        default=8901,
        help="监听端口，默认 8901",
    )

    settle = commands.add_parser(
        "settle",
        help="释放超过观察期的佣金",
    )

    settle.add_argument(
        "--hold-days",
        type=int,
        default=None,
        help="覆盖 EBOOK_HOLD_DAYS",
    )

    order = commands.add_parser(
        "order",
        help="查询单笔订单",
    )

    order.add_argument(
        "--order-ref",
        required=True,
        help="外部支付订单号",
    )

    listing = commands.add_parser(
        "list",
        help="显示最近订单",
    )

    listing.add_argument(
        "--limit",
        type=positive_limit,
        default=20,
        help="返回条数，默认 20",
    )

    commands.add_parser(
        "selftest",
        help="使用临时 SQLite 库运行自动测试",
    )

    commands.add_parser("drain", help="补跑订单待办，按业务键幂等")
    sim = commands.add_parser(
        "sim-pay",
        help="模拟支付成功回调，会写入指定订单库和分销库",
    )

    sim.add_argument(
        "--order-ref",
        required=True,
    )

    sim.add_argument(
        "--buyer",
        required=True,
    )

    sim.add_argument(
        "--buyer-name",
        default="",
    )

    sim.add_argument(
        "--book",
        required=True,
    )

    sim.add_argument(
        "--amount",
        required=True,
        type=amount_argument,
        help="支付金额，单位为分",
    )

    sim.add_argument(
        "--ref",
        default="",
        help="推荐人推广码",
    )

    return parser


def run_serve(
    config: Config,
    host: str,
    port: int,
) -> int:
    parsed = urlsplit(config.origin)
    if (host != "127.0.0.1" or config.offline_fixture or parsed.scheme != "https"
            or not parsed.hostname or parsed.username is not None or parsed.path
            or parsed.query or parsed.fragment):
        raise ConfigError("仅允许回环代理及固定 EBOOK_READER_ORIGIN HTTPS 来源")
    if any(b.edition for b in config.books.values()):
        config.content_key()
    init_db(config.db_path)

    factory = production_engine_factory(
        config.aff_db_path, config.settings_db_path)
    service = OrderService(config, factory)

    # 启动时尽早发现分销引擎依赖、数据库和初始化问题。
    engine = service.new_engine()

    required_methods = (
        "bind_referral",
        "record_conversion",
        "release_commissions",
        "void_conversion",
        "get_balance",
    )

    for method in required_methods:
        if not callable(getattr(engine, method, None)):
            raise ConfigError(
                f"AffiliateEngine 缺少必要方法：{method}"
            )

    engine.close()
    service.drain_events()

    # 兜底重扫（P0-1）：只在回调里 drain 的话，进程中途崩过一次，
    # 其它订单 done=0 的事件就永远没人处理 -> 买家付钱收不到书、佣金漏记。
    stop_drain = threading.Event()

    def drain_forever() -> None:
        interval = _drain_interval()
        LOG.info("订单待办兜底重扫已启动，间隔 %d 秒", interval)
        while not stop_drain.wait(interval):
            try:
                done = service.drain_events()
                if done:
                    LOG.info("兜底重扫补齐 %d 条订单待办", done)
            except Exception:  # noqa: BLE001 兜底线程不能死
                LOG.exception("订单待办兜底重扫失败，下一轮重试")

    drainer = threading.Thread(target=drain_forever, name="order-drain",
                               daemon=True)
    drainer.start()

    if not config.payment_url:
        LOG.warning(
            "未设置 EBOOK_PAYMENT_URL，落地页提交将返回 "
            "payment_not_configured"
        )

    if not config.books:
        LOG.warning(
            "未设置 EBOOK_BOOKS_FILE；无法校验商品价格，"
            "请确保外部支付系统校验商品与金额"
        )

    with OrderHTTPServer((host, port), service) as server:
        LOG.info(
            "HTTP 服务启动：http://%s:%d "
            "orders_db=%s aff_db=%s hold_days=%d",
            host,
            port,
            config.db_path,
            config.aff_db_path,
            config.hold_days,
        )

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            LOG.info("收到停止信号，正在关闭 HTTP 服务")
        finally:
            stop_drain.set()
            drainer.join(2)

    return 0


def run_sim_pay(
    config: Config,
    args: argparse.Namespace,
) -> int:
    init_db(config.db_path)

    service = OrderService(
        config,
        production_engine_factory(
            config.aff_db_path, config.settings_db_path
        ),
    )

    ts = unix_time()

    payload = {
        "order_ref": args.order_ref,
        "buyer_id": args.buyer,
        "buyer_name": args.buyer_name,
        "book_key": args.book,
        "amount_cents": args.amount,
        "ref": args.ref,
        "ts": ts,
        "sign": make_pay_signature(
            args.order_ref,
            args.buyer,
            args.amount,
            ts,
            config.pay_secret,
        ),
    }

    result = service.pay_callback(
        payload,
        json_text(payload),
    )

    print_json(result)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt=TIME_FORMAT,
    )

    # 日志与订单时间统一使用北京时间，不依赖服务器系统时区。
    logging.Formatter.converter = staticmethod(
        lambda seconds: datetime.fromtimestamp(
            seconds,
            BEIJING,
        ).timetuple()
    )

    if args.selftest:
        if args.command not in (None, "selftest"):
            parser.error("--selftest 不可与其他子命令一起使用")
        return run_selftests()

    if args.command == "selftest":
        return run_selftests()

    if not args.command:
        parser.print_help()
        return 2

    try:
        if args.command == "init":
            init_db(args.db)
            print_json(
                {
                    "ok": True,
                    "db": str(Path(args.db).resolve()),
                    "initialized_at": now_text(),
                }
            )
            return 0

        if args.command == "order":
            init_db(args.db)
            row = get_order(
                args.db,
                args.order_ref,
            )

            if row is None:
                print_json(
                    {
                        "ok": False,
                        "error": "order_not_found",
                    }
                )
                return 1

            print_json(
                {
                    "ok": True,
                    "order": row,
                }
            )
            return 0

        if args.command == "list":
            init_db(args.db)
            rows = list_orders(
                args.db,
                args.limit,
            )

            print_json(
                {
                    "ok": True,
                    "count": len(rows),
                    "orders": rows,
                }
            )
            return 0

        if args.command == "drain":
            config = Config.from_env(args.db, require_secrets=False)
            init_db(config.db_path)
            service = OrderService(config, production_engine_factory(
                config.aff_db_path, config.settings_db_path))
            print_json({"processed": service.drain_events()})
            return 0
        if args.command == "serve":
            config = Config.from_env(
                args.db,
                require_secrets=True,
            )

            return run_serve(
                config,
                args.host,
                args.port,
            )

        if args.command == "sim-pay":
            config = Config.from_env(
                args.db,
                require_secrets=True,
            )

            return run_sim_pay(
                config,
                args,
            )

        if args.command == "settle":
            hold_days = args.hold_days

            if hold_days is None:
                hold_days = env_int(
                    "EBOOK_HOLD_DAYS",
                    7,
                    0,
                    36500,
                )

            if not 0 <= hold_days <= 36500:
                raise ConfigError(
                    "--hold-days 必须介于 0 和 36500 之间"
                )

            # 释放佣金无需访问支付、激活码或查询密钥。
            config = Config(
                db_path=args.db,
                aff_db_path=os.environ.get(
                    "EBOOK_AFF_DB",
                    "aff.db",
                ),
                hold_days=hold_days,
            )

            init_db(config.db_path)

            service = OrderService(
                config,
                production_engine_factory(
            config.aff_db_path, config.settings_db_path
        ),
            )

            result = service.settle()
            print_json(result)

            return 0 if result["ok"] else 1

        parser.error("未知命令")
        return 2

    except APIError as exc:
        print_json(exc.payload())
        return 1

    except ConfigError as exc:
        print(
            f"配置错误：{exc}",
            file=sys.stderr,
        )
        return 1

    except AffiliateError as exc:
        LOG.error("分销引擎错误：%s", exc)
        if args.verbose:
            traceback.print_exc()
        return 1

    except sqlite3.Error as exc:
        LOG.error("SQLite 数据库错误：%s", exc)
        if args.verbose:
            traceback.print_exc()
        return 1

    except OSError as exc:
        LOG.error("系统或文件操作错误：%s", exc)
        if args.verbose:
            traceback.print_exc()
        return 1

    except KeyboardInterrupt:
        print("操作已取消", file=sys.stderr)
        return 130

    except Exception:
        LOG.exception("未处理的程序异常")
        return 1


if __name__ == "__main__":
    sys.exit(main())