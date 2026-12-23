#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
ebook_affiliate.py

三级电子书分销引擎，Python 3.10+，仅使用标准库。

设计原则：
1. 所有资金均使用整数（分），费率使用整数基点（bps）。
2. 使用 SQLite BEGIN IMMEDIATE 串行化写事务，保证跨线程、跨连接幂等。
3. 推荐关系不可重复绑定，已绑定的买家注册分销员时自动继承推荐关系。
4. 停用的分销员不发佣金，但仍占据原有层级，不发生佣金越级。
5. 新佣金初始为 pending，必须显式调用 release_commissions 才可提现。
6. 提现使用独立的资金分配明细，支持部分提现，避免重复支出。
7. 提现申请冻结余额，拒绝后解冻，实际打款后才计入 paid。
8. 已发生实际打款的订单禁止直接撤销。
9. 审计日志与业务变更在同一事务提交。
10. 时间统一为北京时间 YYYY-MM-DD HH:MM:SS。

使用示例：

    python ebook_affiliate.py --db aff.db init
    python ebook_affiliate.py --db aff.db create --code alice --name 爱丽丝 --user-id u1
    python ebook_affiliate.py --db aff.db create --code bob --name 鲍勃 --parent alice
    python ebook_affiliate.py --db aff.db bind --buyer u123 --ref alice
    python ebook_affiliate.py --db aff.db convert --order O001 --buyer u123 --amount 9900
    python ebook_affiliate.py --db aff.db release --order O001
    python ebook_affiliate.py --db aff.db balance --code alice
    python ebook_affiliate.py --db aff.db payout --code alice --amount 2000 --request-id R1 --destination-ref D1
    python ebook_affiliate.py --db aff.db overview
    python ebook_affiliate.py --db aff.db selftest

Python 调用示例：

    with AffiliateEngine("aff.db") as engine:
        engine.create_affiliate("alice", "爱丽丝", user_id="u1")
        engine.bind_referral("u2", "alice")
        result = engine.record_conversion("O001", "u2", 9900)
        engine.release_commissions("O001")

注意：
- user_id 必须由可信的用户身份系统提供，不能直接信任客户端声明。
- ref 仅用于首次绑定，订单金额应来自经过验证的支付结果。
- IP 应来自可信服务端采集结果，不能直接信任任意转发请求头。
- approve_payout 只表示审核通过，不表示实际支付成功。
- mark_payout_paid 应在外部支付渠道确认成功后调用。
- 本程序不直接连接支付渠道，也不自动发起真实转账。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sqlite3
import sys
import tempfile
import threading
import uuid

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable, Iterator, Mapping


# ============================================================================
# 常量与配置
# ============================================================================

DEFAULT_RATES_BPS = {
    1: 3000,
    2: 1000,
    3: 500,
}

MAX_LEVELS = 3
MAX_TREE_DEPTH = MAX_LEVELS * 4
MAX_TRAVERSAL = 64

BPS_DENOMINATOR = 10000
MAX_COMMISSION_BPS = 5000
MIN_PAYOUT_CENTS = 1000

IP_WINDOW_HOURS = 24
IP_BUYER_LIMIT = 20

SQLITE_MAX_INTEGER = 9223372036854775807
BUSY_TIMEOUT_MS = 30000

BEIJING_TZ = timezone(timedelta(hours=8))
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

VALID_REFERRAL_SOURCES = frozenset({"link", "manual", "import"})

SCHEMA_VERSION = 2


# ============================================================================
# 错误处理
# ============================================================================

class AffiliateError(Exception):
    """带有稳定机器可读错误码的业务异常。"""

    def __init__(
        self,
        code: str,
        message: str,
        detail: Any = None,
    ) -> None:
        self.code = code
        self.message = message
        self.detail = detail
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        result = {
            "error": self.code,
            "message": self.message,
        }
        if self.detail is not None:
            result["detail"] = self.detail
        return result


# ============================================================================
# 通用工具
# ============================================================================

def now_beijing() -> str:
    """生成北京时间字符串，不使用时间戳浮点数。"""
    return datetime.now(BEIJING_TZ).strftime(TIME_FORMAT)


def normalize_time(value: str | datetime | None) -> str:
    """将输入时间规范化为北京时间，未指定时使用当前时间。"""
    if value is None:
        return now_beijing()

    if isinstance(value, datetime):
        dt = value

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BEIJING_TZ)
        else:
            dt = dt.astimezone(BEIJING_TZ)

        return dt.strftime(TIME_FORMAT)

    if not isinstance(value, str):
        raise AffiliateError(
            "invalid_time",
            "时间必须是 YYYY-MM-DD HH:MM:SS 字符串或 datetime 对象",
        )

    try:
        dt = datetime.strptime(value, TIME_FORMAT)
    except ValueError as exc:
        raise AffiliateError(
            "invalid_time",
            "时间格式必须是 YYYY-MM-DD HH:MM:SS",
        ) from exc

    normalized = dt.strftime(TIME_FORMAT)

    if normalized != value:
        raise AffiliateError(
            "invalid_time",
            "时间格式必须严格使用 YYYY-MM-DD HH:MM:SS",
        )

    return normalized


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def require_text(
    value: Any,
    field: str,
    *,
    allow_empty: bool = False,
    max_length: int = 255,
) -> str:
    if not isinstance(value, str):
        raise AffiliateError(
            "invalid_argument",
            f"{field} 必须是字符串",
        )

    value = value.strip()

    if not allow_empty and not value:
        raise AffiliateError(
            "invalid_argument",
            f"{field} 不能为空",
        )

    if len(value) > max_length:
        raise AffiliateError(
            "invalid_argument",
            f"{field} 长度不能超过 {max_length}",
        )

    if "\x00" in value:
        raise AffiliateError(
            "invalid_argument",
            f"{field} 不能包含空字符",
        )

    return value


def require_integer(
    value: Any,
    field: str,
    *,
    minimum: int | None = None,
    maximum: int | None = SQLITE_MAX_INTEGER,
) -> int:
    # bool 是 int 的子类，但不应被当作金额或费率接受。
    if type(value) is not int:
        raise AffiliateError(
            "invalid_integer",
            f"{field} 必须是整数",
        )

    if minimum is not None and value < minimum:
        raise AffiliateError(
            "invalid_integer",
            f"{field} 不能小于 {minimum}",
        )

    if maximum is not None and value > maximum:
        raise AffiliateError(
            "invalid_integer",
            f"{field} 不能大于 {maximum}",
        )

    return value


def normalize_ip(ip: str | None) -> str:
    if ip is None or ip == "":
        return ""

    ip = require_text(ip, "ip", max_length=64)

    try:
        address = ipaddress.ip_address(ip)
    except ValueError as exc:
        raise AffiliateError(
            "invalid_ip",
            "IP 地址格式不正确",
        ) from exc

    # 避免同一个 IPv4 地址通过 IPv4-mapped IPv6 形式绕过统计。
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)

    return str(address)


def commission_of(amount_cents: int, rate_bps: int) -> int:
    """
    使用整数计算佣金，单位为分。

    采用 round half away from zero：
        0.5 分 -> 1 分
       -0.5 分 -> -1 分
        0.3 分 -> 0 分

    不使用内置 round，避免银行家舍入和浮点误差。
    """
    require_integer(
        amount_cents,
        "amount_cents",
        minimum=None,
        maximum=None,
    )
    require_integer(
        rate_bps,
        "rate_bps",
        minimum=0,
        maximum=None,
    )

    numerator = amount_cents * rate_bps
    absolute = abs(numerator)

    rounded = (
        absolute + BPS_DENOMINATOR // 2
    ) // BPS_DENOMINATOR

    return -rounded if numerator < 0 else rounded


def validate_rates(
    rates_bps: Mapping[int, int] | None,
) -> dict[int, int]:
    """
    缺少的层级视为费率为 0。

    默认配置仅在 rates_bps 为 None 时使用，
    因此传入空字典可以明确关闭全部返佣。
    """
    source = DEFAULT_RATES_BPS if rates_bps is None else rates_bps

    if not isinstance(source, Mapping):
        raise AffiliateError(
            "invalid_rate",
            "费率配置必须是层级到整数基点的映射",
        )

    result = {
        level: 0
        for level in range(1, MAX_LEVELS + 1)
    }

    for level, rate in source.items():
        if type(level) is not int or not 1 <= level <= MAX_LEVELS:
            raise AffiliateError(
                "invalid_rate",
                f"佣金层级必须介于 1 和 {MAX_LEVELS} 之间",
            )

        if type(rate) is not int or rate < 0:
            raise AffiliateError(
                "invalid_rate",
                "佣金费率必须是非负整数基点",
            )

        if rate > MAX_COMMISSION_BPS:
            raise AffiliateError(
                "rate_too_high",
                "单级佣金费率不能超过 50%",
            )

        result[level] = rate

    total = sum(result.values())

    if total > MAX_COMMISSION_BPS:
        raise AffiliateError(
            "rate_too_high",
            "所有层级佣金费率合计不能超过 50%",
            {
                "total_bps": total,
                "maximum_bps": MAX_COMMISSION_BPS,
            },
        )

    return result


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


# ============================================================================
# SQLite 数据结构
# ============================================================================

# 表结构使用静态 SQL；所有业务数据均通过参数绑定传入。
#
# 在基础表之外增加：
# - payout_allocations：每笔提现实际占用了哪些佣金。
# - conversions.result_json：保存首次计算结果，保证重放返回原始结果。
# - commissions.reserved_cents：已经被冻结但尚未实际支付的金额。
# - commissions.paid_cents：已经实际支付的金额。
#
# 使用这些字段可以正确处理一条佣金被拆成多次提现的情况。

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS affiliates (
        id            TEXT PRIMARY KEY,
        code          TEXT NOT NULL UNIQUE,
        name          TEXT NOT NULL DEFAULT '',
        user_id       TEXT NOT NULL DEFAULT '',
        parent_id     TEXT REFERENCES affiliates(id) ON DELETE RESTRICT,
        level         INTEGER NOT NULL DEFAULT 0
                      CHECK(level >= 0 AND level <= 12),
        is_active     INTEGER NOT NULL DEFAULT 1
                      CHECK(is_active IN (0, 1)),
        created_at    TEXT NOT NULL,
        CHECK(parent_id IS NULL OR parent_id <> id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS referrals (
        buyer_id      TEXT PRIMARY KEY,
        affiliate_id  TEXT NOT NULL
                      REFERENCES affiliates(id) ON DELETE RESTRICT,
        bound_at      TEXT NOT NULL,
        source        TEXT NOT NULL DEFAULT 'link'
                      CHECK(source IN ('link', 'manual', 'import'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversions (
        id             TEXT PRIMARY KEY,
        order_ref      TEXT NOT NULL UNIQUE,
        buyer_id       TEXT NOT NULL,
        product_id     TEXT NOT NULL DEFAULT '',
        amount_cents   INTEGER NOT NULL
                       CHECK(typeof(amount_cents) = 'integer'
                             AND amount_cents > 0),
        currency       TEXT NOT NULL DEFAULT 'CNY',
        occurred_at    TEXT NOT NULL,
        created_at     TEXT NOT NULL,
        ip             TEXT NOT NULL DEFAULT '',
        suspicious_ip  INTEGER NOT NULL DEFAULT 0
                       CHECK(suspicious_ip IN (0, 1)),
        status         TEXT NOT NULL DEFAULT 'active'
                       CHECK(status IN ('active', 'void')),
        void_reason    TEXT NOT NULL DEFAULT '',
        voided_at      TEXT,
        result_json    TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS commissions (
        id              TEXT PRIMARY KEY,
        conversion_id   TEXT NOT NULL
                        REFERENCES conversions(id) ON DELETE RESTRICT,
        affiliate_id    TEXT NOT NULL
                        REFERENCES affiliates(id) ON DELETE RESTRICT,
        level           INTEGER NOT NULL
                        CHECK(level BETWEEN 1 AND 3),
        rate_bps        INTEGER NOT NULL
                        CHECK(typeof(rate_bps) = 'integer'
                              AND rate_bps BETWEEN 0 AND 5000),
        amount_cents    INTEGER NOT NULL
                        CHECK(typeof(amount_cents) = 'integer'
                              AND amount_cents >= 0),
        reserved_cents  INTEGER NOT NULL DEFAULT 0
                        CHECK(typeof(reserved_cents) = 'integer'
                              AND reserved_cents >= 0),
        paid_cents      INTEGER NOT NULL DEFAULT 0
                        CHECK(typeof(paid_cents) = 'integer'
                              AND paid_cents >= 0),
        status          TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN (
                            'pending', 'available', 'paid', 'void'
                        )),
        created_at      TEXT NOT NULL,
        released_at     TEXT,
        voided_at       TEXT,
        CHECK(reserved_cents <= amount_cents - paid_cents),
        CHECK(paid_cents <= amount_cents),
        CHECK(status <> 'paid' OR paid_cents = amount_cents),
        CHECK(status <> 'void'
              OR (paid_cents = 0 AND reserved_cents = 0)),
        CHECK(status <> 'pending'
              OR (paid_cents = 0 AND reserved_cents = 0)),
        UNIQUE(conversion_id, affiliate_id),
        UNIQUE(conversion_id, level)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payouts (
        id             TEXT PRIMARY KEY,
        affiliate_id   TEXT NOT NULL
                       REFERENCES affiliates(id) ON DELETE RESTRICT,
        amount_cents   INTEGER NOT NULL
                       CHECK(typeof(amount_cents) = 'integer'
                             AND amount_cents > 0),
        status         TEXT NOT NULL DEFAULT 'requested'
                       CHECK(status IN (
                           'requested', 'approved', 'paid', 'rejected'
                       )),
        note           TEXT NOT NULL DEFAULT '',
        created_at     TEXT NOT NULL,
        settled_at     TEXT,
        approved_at    TEXT,
        reject_reason  TEXT NOT NULL DEFAULT '',
        payment_ref    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payout_allocations (
        payout_id      TEXT NOT NULL
                       REFERENCES payouts(id) ON DELETE RESTRICT,
        commission_id  TEXT NOT NULL
                       REFERENCES commissions(id) ON DELETE RESTRICT,
        amount_cents   INTEGER NOT NULL
                       CHECK(typeof(amount_cents) = 'integer'
                             AND amount_cents > 0),
        created_at     TEXT NOT NULL,
        PRIMARY KEY(payout_id, commission_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payout_requests (
        payout_id TEXT PRIMARY KEY REFERENCES payouts(id),
        affiliate_id TEXT NOT NULL REFERENCES affiliates(id),
        request_id TEXT NOT NULL,
        destination_ref TEXT NOT NULL,
        UNIQUE(affiliate_id, request_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payout_dispatch (
        payout_id TEXT PRIMARY KEY REFERENCES payouts(id),
        channel TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('in_flight','paid','failed')),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS refund_events (
        refund_key TEXT PRIMARY KEY NOT NULL,
        conversion_id TEXT NOT NULL REFERENCES conversions(id),
        amount_cents INTEGER NOT NULL CHECK(typeof(amount_cents)='integer' AND amount_cents>0),
        currency TEXT NOT NULL CHECK(currency='CNY'),
        status TEXT NOT NULL CHECK(status IN ('void','review')),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_refund_conversion ON refund_events(conversion_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS refund_receivable (
        refund_key TEXT NOT NULL REFERENCES refund_events(refund_key),
        payout_id TEXT NOT NULL,
        commission_id TEXT NOT NULL,
        due_cents INTEGER NOT NULL CHECK(typeof(due_cents)='integer' AND due_cents>0),
        status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','settled','waived')),
        created_at TEXT NOT NULL,
        PRIMARY KEY(refund_key,payout_id,commission_id),
        UNIQUE(payout_id,commission_id),
        FOREIGN KEY(payout_id,commission_id)
            REFERENCES payout_allocations(payout_id,commission_id)
    )
    """,
    """
    CREATE VIEW IF NOT EXISTS commission_funds AS
    SELECT c.*,
        CASE WHEN v.status='void' THEN c.paid_cents+c.reserved_cents
             ELSE c.amount_cents END AS effective_cents,
        EXISTS(SELECT 1 FROM refund_events r WHERE r.conversion_id=c.conversion_id)
            AS blocked
    FROM commissions c JOIN conversions v ON v.id=c.conversion_id
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        entity      TEXT NOT NULL,
        entity_id   TEXT NOT NULL,
        action      TEXT NOT NULL,
        detail      TEXT NOT NULL,
        created_at  TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_affiliates_code
    ON affiliates(code)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_affiliates_parent
    ON affiliates(parent_id)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_affiliates_user_id_unique
    ON affiliates(user_id)
    WHERE user_id <> ''
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_referrals_affiliate
    ON referrals(affiliate_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_commissions_affiliate_status
    ON commissions(affiliate_id, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_commissions_conversion
    ON commissions(conversion_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversions_buyer
    ON conversions(buyer_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversions_ip_time
    ON conversions(ip, occurred_at, buyer_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversions_status
    ON conversions(status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_payouts_affiliate_status
    ON payouts(affiliate_id, status)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_payouts_payment_ref
    ON payouts(payment_ref)
    WHERE payment_ref IS NOT NULL AND payment_ref <> ''
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_allocations_commission
    ON payout_allocations(commission_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_audit_entity
    ON audit_log(entity, entity_id, id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS audit_log_no_update
    BEFORE UPDATE ON audit_log
    BEGIN
        SELECT RAISE(ABORT, 'audit_log_is_append_only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
    BEFORE DELETE ON audit_log
    BEGIN
        SELECT RAISE(ABORT, 'audit_log_is_append_only');
    END
    """,
)


# ============================================================================
# 事务装饰器
# ============================================================================

def write_transaction(method: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(method)
    def wrapper(self: "AffiliateEngine", *args: Any, **kwargs: Any) -> Any:
        with self._transaction(write=True):
            return method(self, *args, **kwargs)

    return wrapper


def read_transaction(method: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(method)
    def wrapper(self: "AffiliateEngine", *args: Any, **kwargs: Any) -> Any:
        with self._transaction(write=False):
            return method(self, *args, **kwargs)

    return wrapper


# ============================================================================
# 核心引擎
# ============================================================================

class AffiliateEngine:
    """
    可线程共享的 SQLite 分销引擎。

    同一个实例使用 RLock 保护连接；
    不同实例或不同进程通过 SQLite 写事务协调。

    业务方法不应在事务外直接修改数据库。
    """

    def __init__(
        self,
        db_path: str | os.PathLike[str] = "aff.db",
        rates_bps: Mapping[int, int] | None = None,
        min_payout_cents: int | None = None,
    ) -> None:
        # 先验证费率，再创建数据库，避免非法配置产生半初始化文件。
        self._rates_bps = validate_rates(rates_bps)
        # 最低提现额原来是模块常量，后台设置项无人读取，
        # 导致「后台设 5000 分、引擎仍按 1000 放行」。这里做成构造参数。
        if min_payout_cents is None:
            self._min_payout_cents = MIN_PAYOUT_CENTS
        else:
            _mp = int(min_payout_cents)
            if _mp < 0:
                raise AffiliateError(
                    "invalid_min_payout",
                    "最低提现额不能为负数",
                    {"min_payout_cents": _mp},
                )
            self._min_payout_cents = _mp
        self.db_path = os.fspath(db_path)
        self._lock = threading.RLock()
        self._closed = False

        try:
            self._conn = sqlite3.connect(
                self.db_path,
                isolation_level=None,
                check_same_thread=False,
                timeout=30,
            )
            self._conn.row_factory = sqlite3.Row

            # PRAGMA 为固定配置，不接受来自用户的 SQL 片段。
            self._conn.execute("PRAGMA busy_timeout = 30000")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL").fetchone()
            self._conn.execute("PRAGMA synchronous = FULL")

            self._initialize_schema()

        except sqlite3.Error as exc:
            if hasattr(self, "_conn"):
                self._conn.close()
            self._closed = True
            raise self._database_error(exc) from exc

        except BaseException:
            if hasattr(self, "_conn"):
                self._conn.close()
            self._closed = True
            raise

    @property
    def rates_bps(self) -> dict[int, int]:
        # 返回副本，防止调用者绕过配置校验修改运行中的费率。
        return dict(self._rates_bps)

    @property
    def min_payout_cents(self) -> int:
        return self._min_payout_cents

    def __enter__(self) -> "AffiliateEngine":
        return self

    def __exit__(
        self,
        exc_type: Any,
        exc_value: Any,
        traceback: Any,
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    @staticmethod
    def _database_error(exc: sqlite3.Error) -> AffiliateError:
        message = str(exc)
        lowered = message.lower()

        if "locked" in lowered or "busy" in lowered:
            return AffiliateError(
                "database_busy",
                "数据库繁忙，请稍后重试",
                message,
            )

        if "integer overflow" in lowered:
            return AffiliateError(
                "amount_overflow",
                "数据库整数汇总超出支持范围",
                message,
            )

        if isinstance(exc, sqlite3.IntegrityError):
            return AffiliateError(
                "integrity_error",
                "数据库完整性约束失败",
                message,
            )

        return AffiliateError(
            "database_error",
            "数据库操作失败",
            message,
        )

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[None]:
        """
        在读取幂等键之前获取写锁，消除先查后写的并发竞争。

        不使用 executescript，因为它可能隐式提交已有事务。
        """
        with self._lock:
            if self._closed:
                raise AffiliateError(
                    "engine_closed",
                    "分销引擎已经关闭",
                )

            if self._conn.in_transaction:
                raise AffiliateError(
                    "nested_transaction",
                    "不允许嵌套公共事务",
                )

            try:
                if write:
                    self._conn.execute("BEGIN IMMEDIATE")
                else:
                    self._conn.execute("BEGIN")

                yield

                self._conn.commit()

            except sqlite3.Error as exc:
                if self._conn.in_transaction:
                    self._conn.rollback()

                raise self._database_error(exc) from exc

            except BaseException:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def _initialize_schema(self) -> None:
        with self._transaction(write=True):
            version = self._conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]

            if version not in (0, 1, SCHEMA_VERSION):
                raise AffiliateError(
                    "unsupported_schema",
                    "数据库版本与当前程序不兼容",
                    {
                        "database_version": version,
                        "supported_version": SCHEMA_VERSION,
                    },
                )

            for statement in SCHEMA_STATEMENTS:
                self._conn.execute(statement)

            import ops_audit
            ops_audit.init_schema(self._conn, "affiliate")

            # 固定静态版本号，不拼接任何外部输入。
            self._conn.execute("PRAGMA user_version = 2")

    def init(self) -> dict[str, Any]:
        """数据库在构造时自动初始化，此方法返回初始化信息。"""
        return {
            "ok": True,
            "database": self.db_path,
            "schema_version": SCHEMA_VERSION,
            "rates_bps": self.rates_bps,
            "total_rate_bps": sum(self._rates_bps.values()),
            "max_levels": MAX_LEVELS,
            "max_tree_depth": MAX_TREE_DEPTH,
            "min_payout_cents": self._min_payout_cents,
            "currency": "CNY",
        }

    def _audit(
        self,
        entity: str,
        entity_id: str,
        action: str,
        detail: dict[str, Any],
        at: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO audit_log (
                entity, entity_id, action, detail, created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                entity,
                entity_id,
                action,
                json_dumps(detail),
                at if at is not None else now_beijing(),
            ),
        )

    @read_transaction
    def list_audit_log(
        self,
        entity: str | None = None,
        entity_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        require_integer(limit, "limit", minimum=1, maximum=10000)

        rows = self._conn.execute(
            """
            SELECT *
            FROM audit_log
            WHERE (? IS NULL OR entity = ?)
              AND (? IS NULL OR entity_id = ?)
            ORDER BY id DESC
            LIMIT ?
            """,
            (entity, entity, entity_id, entity_id, limit),
        ).fetchall()

        results = []

        for row in rows:
            data = dict(row)
            data["detail"] = json.loads(data["detail"])
            results.append(data)

        return results

    # ========================================================================
    # 分销员及推荐关系内部工具
    # ========================================================================

    def _affiliate_by_code(self, code: str) -> sqlite3.Row | None:
        return self._conn.execute(
            """
            SELECT *
            FROM affiliates
            WHERE code = ?
            """,
            (code,),
        ).fetchone()

    def _affiliate_by_id(self, affiliate_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            """
            SELECT *
            FROM affiliates
            WHERE id = ?
            """,
            (affiliate_id,),
        ).fetchone()

    def _affiliate_by_user(self, user_id: str) -> sqlite3.Row | None:
        if not user_id:
            return None

        return self._conn.execute(
            """
            SELECT *
            FROM affiliates
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    def _require_affiliate(self, code: str) -> sqlite3.Row:
        code = require_text(code, "code")
        affiliate = self._affiliate_by_code(code)

        if affiliate is None:
            raise AffiliateError(
                "affiliate_not_found",
                "分销员不存在",
                {"code": code},
            )

        return affiliate

    def _referrer(self, buyer_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            """
            SELECT a.*
            FROM referrals AS r
            JOIN affiliates AS a ON a.id = r.affiliate_id
            WHERE r.buyer_id = ?
            """,
            (buyer_id,),
        ).fetchone()

    def _ancestor_chain(
        self,
        start_id: str | None,
        *,
        forbidden_id: str | None = None,
        check_depth: bool = True,
    ) -> list[sqlite3.Row]:
        """
        从指定节点向上遍历，检查重复节点、缺失父节点和过深关系。

        即使数据库被外部程序修改，也有独立的 64 次硬上限。
        """
        chain: list[sqlite3.Row] = []
        seen: set[str] = set()
        current_id = start_id

        for _ in range(MAX_TRAVERSAL):
            if current_id is None:
                return chain

            if current_id == forbidden_id or current_id in seen:
                raise AffiliateError(
                    "cycle",
                    "推荐关系形成环",
                )

            seen.add(current_id)
            current = self._affiliate_by_id(current_id)

            if current is None:
                raise AffiliateError(
                    "broken_tree",
                    "推荐关系中存在缺失的上级节点",
                )

            chain.append(current)

            if check_depth and len(chain) > MAX_TREE_DEPTH + 1:
                raise AffiliateError(
                    "tree_too_deep",
                    "推荐关系超过允许的最大深度",
                )

            current_id = current["parent_id"]

        if current_id is None:
            return chain

        raise AffiliateError(
            "tree_too_deep",
            "推荐关系遍历超过安全上限",
        )

    def _check_new_parent(
        self,
        child_id: str,
        parent_id: str,
    ) -> int:
        if child_id == parent_id:
            raise AffiliateError(
                "self_referral",
                "不能把自己设为自己的推荐人",
            )

        chain = self._ancestor_chain(
            parent_id,
            forbidden_id=child_id,
        )

        # 上级链中包含直接上级，因此链长度正好等于新节点层级。
        new_level = len(chain)

        if new_level > MAX_TREE_DEPTH:
            raise AffiliateError(
                "tree_too_deep",
                f"分销树不能超过 {MAX_TREE_DEPTH} 级",
            )

        return new_level

    def _collect_subtree(
        self,
        root_id: str,
    ) -> list[tuple[sqlite3.Row, int]]:
        """
        收集现有子树，用于首次挂接一个已经存在下级的顶层分销员。

        深度限制针对路径长度，而不是下级人数。
        """
        root = self._affiliate_by_id(root_id)

        if root is None:
            raise AffiliateError(
                "affiliate_not_found",
                "分销员不存在",
            )

        results: list[tuple[sqlite3.Row, int]] = []
        stack: list[tuple[sqlite3.Row, int]] = [(root, 0)]
        seen: set[str] = set()

        while stack:
            node, depth = stack.pop()

            if node["id"] in seen:
                raise AffiliateError(
                    "cycle",
                    "分销子树存在环",
                )

            if depth > MAX_TREE_DEPTH or depth >= MAX_TRAVERSAL:
                raise AffiliateError(
                    "tree_too_deep",
                    "分销子树超过允许的最大深度",
                )

            seen.add(node["id"])
            results.append((node, depth))

            children = self._conn.execute(
                """
                SELECT *
                FROM affiliates
                WHERE parent_id = ?
                ORDER BY code
                """,
                (node["id"],),
            ).fetchall()

            for child in children:
                stack.append((child, depth + 1))

        return results

    def _insert_referral(
        self,
        buyer_id: str,
        affiliate: sqlite3.Row,
        source: str,
        at: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO referrals (
                buyer_id, affiliate_id, bound_at, source
            )
            VALUES (?, ?, ?, ?)
            """,
            (buyer_id, affiliate["id"], at, source),
        )

        self._audit(
            "referral",
            buyer_id,
            "bind",
            {
                "affiliate_id": affiliate["id"],
                "affiliate_code": affiliate["code"],
                "source": source,
            },
            at,
        )

    def _attach_existing_affiliate(
        self,
        child: sqlite3.Row,
        parent: sqlite3.Row,
        at: str,
    ) -> None:
        """
        只允许没有上级的节点首次挂接，不提供随意换绑接口。

        挂接顶层分销员时，其原有下级的层级也必须一起更新。
        """
        new_level = self._check_new_parent(
            child["id"],
            parent["id"],
        )

        if child["parent_id"] is not None:
            raise AffiliateError(
                "already_referred",
                "该分销员已经绑定上级",
            )

        original = self._referrer(child["user_id"])

        if original is not None and original["id"] != parent["id"]:
            raise AffiliateError(
                "already_referred",
                "该用户已经绑定其他推荐人",
            )

        subtree = self._collect_subtree(child["id"])

        if any(
            new_level + relative_depth > MAX_TREE_DEPTH
            for _, relative_depth in subtree
        ):
            raise AffiliateError(
                "tree_too_deep",
                "挂接后下级分销树将超过最大深度",
            )

        self._conn.execute(
            """
            UPDATE affiliates
            SET parent_id = ?
            WHERE id = ?
            """,
            (parent["id"], child["id"]),
        )

        for node, relative_depth in subtree:
            target_level = new_level + relative_depth

            self._conn.execute(
                """
                UPDATE affiliates
                SET level = ?
                WHERE id = ?
                """,
                (target_level, node["id"]),
            )

            self._audit(
                "affiliate",
                node["id"],
                "set_parent" if relative_depth == 0 else "update_level",
                {
                    "old_level": node["level"],
                    "new_level": target_level,
                    "parent_id": (
                        parent["id"]
                        if relative_depth == 0
                        else node["parent_id"]
                    ),
                },
                at,
            )

    # ========================================================================
    # 分销员管理
    # ========================================================================

    @write_transaction
    def create_affiliate(
        self,
        code: str,
        name: str,
        user_id: str = "",
        parent_code: str | None = None,
    ) -> dict[str, Any]:
        code = require_text(code, "code")
        name = require_text(name, "name", allow_empty=True)
        user_id = require_text(user_id, "user_id", allow_empty=True)

        if self._affiliate_by_code(code) is not None:
            raise AffiliateError(
                "duplicate_code",
                "推广码已经存在",
            )

        if user_id and self._affiliate_by_user(user_id) is not None:
            raise AffiliateError(
                "duplicate_user",
                "该用户已经注册为分销员",
            )

        affiliate_id = new_id("aff")
        parent = None
        existing_referrer = self._referrer(user_id) if user_id else None

        if parent_code is not None:
            parent_code = require_text(parent_code, "parent_code")

            if parent_code == code:
                raise AffiliateError(
                    "self_referral",
                    "不能把自己的推广码设为上级",
                )

            parent = self._affiliate_by_code(parent_code)

            if parent is None or not parent["is_active"]:
                raise AffiliateError(
                    "invalid_code",
                    "上级推广码不存在或已停用",
                )

            if (
                existing_referrer is not None
                and existing_referrer["id"] != parent["id"]
            ):
                raise AffiliateError(
                    "already_referred",
                    "该用户已经绑定其他推荐人",
                )

        elif existing_referrer is not None:
            # 先购买、后注册分销员时，继承原有推荐关系。
            parent = existing_referrer

        level = 0
        parent_id = None

        if parent is not None:
            if user_id and parent["user_id"] == user_id:
                raise AffiliateError(
                    "self_referral",
                    "不能推荐自己",
                )

            parent_id = parent["id"]
            level = self._check_new_parent(affiliate_id, parent_id)

        at = now_beijing()

        self._conn.execute(
            """
            INSERT INTO affiliates (
                id, code, name, user_id, parent_id,
                level, is_active, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                affiliate_id,
                code,
                name,
                user_id,
                parent_id,
                level,
                1,
                at,
            ),
        )

        self._audit(
            "affiliate",
            affiliate_id,
            "create",
            {
                "code": code,
                "name": name,
                "user_id": user_id,
                "parent_id": parent_id,
                "level": level,
            },
            at,
        )

        # 保持分销员树与买家归属一致。
        if user_id and parent is not None and existing_referrer is None:
            self._insert_referral(user_id, parent, "manual", at)

        created = self._affiliate_by_id(affiliate_id)

        if created is None:
            raise AffiliateError(
                "integrity_error",
                "创建分销员后读取失败",
            )

        return dict(created)

    @read_transaction
    def get_affiliate(self, code: str) -> dict[str, Any] | None:
        code = require_text(code, "code")
        return row_dict(self._affiliate_by_code(code))

    @write_transaction
    def set_active(
        self,
        code: str,
        active: bool,
    ) -> dict[str, Any]:
        if type(active) is not bool:
            raise AffiliateError(
                "invalid_argument",
                "active 必须是布尔值",
            )

        affiliate = self._require_affiliate(code)
        target = 1 if active else 0

        if affiliate["is_active"] != target:
            self._conn.execute(
                """
                UPDATE affiliates
                SET is_active = ?
                WHERE id = ?
                """,
                (target, affiliate["id"]),
            )

            self._audit(
                "affiliate",
                affiliate["id"],
                "activate" if active else "deactivate",
                {
                    "old_is_active": affiliate["is_active"],
                    "new_is_active": target,
                },
            )

        return dict(self._require_affiliate(code))

    @write_transaction
    def set_parent(
        self,
        code: str,
        parent_code: str,
    ) -> dict[str, Any]:
        """
        为尚未绑定上级的分销员设置上级。

        先检查环，再检查是否已绑定，确保主动构造的环返回 cycle。
        """
        child = self._require_affiliate(code)
        parent_code = require_text(parent_code, "parent_code")
        parent = self._affiliate_by_code(parent_code)

        if parent is None or not parent["is_active"]:
            raise AffiliateError(
                "invalid_code",
                "上级推广码不存在或已停用",
            )

        at = now_beijing()

        self._attach_existing_affiliate(child, parent, at)

        if child["user_id"]:
            original = self._referrer(child["user_id"])

            if original is None:
                self._insert_referral(
                    child["user_id"],
                    parent,
                    "manual",
                    at,
                )

        return dict(self._require_affiliate(code))

    @read_transaction
    def list_affiliates(
        self,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        require_integer(limit, "limit", minimum=1, maximum=100000)

        rows = self._conn.execute(
            """
            SELECT
                a.*,
                (
                    SELECT COUNT(*)
                    FROM affiliates AS child
                    WHERE child.parent_id = a.id
                ) AS child_count,
                (
                    SELECT COUNT(*)
                    FROM referrals AS r
                    WHERE r.affiliate_id = a.id
                ) AS referral_count,
                COALESCE((
                    SELECT SUM(c.amount_cents)
                    FROM commissions AS c
                    WHERE c.affiliate_id = a.id
                      AND c.status <> 'void'
                ), 0) AS total_commission_cents
            FROM affiliates AS a
            ORDER BY a.created_at DESC, a.code ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        return [dict(row) for row in rows]

    # ========================================================================
    # 推荐关系绑定
    # ========================================================================

    @write_transaction
    def bind_referral(
        self,
        buyer_id: str,
        ref_code: str,
        source: str = "link",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        buyer_id = require_text(buyer_id, "buyer_id")
        ref_code = require_text(ref_code, "ref_code")
        source = require_text(source, "source")

        if source not in VALID_REFERRAL_SOURCES:
            raise AffiliateError(
                "invalid_source",
                "source 必须是 link、manual 或 import",
            )

        original = self._referrer(buyer_id)

        if original is not None:
            return False, "already_referred", dict(original)

        affiliate = self._affiliate_by_code(ref_code)

        if affiliate is None or not affiliate["is_active"]:
            return False, "invalid_code", None

        buyer_affiliate = self._affiliate_by_user(buyer_id)

        if (
            affiliate["user_id"] == buyer_id
            or (
                buyer_affiliate is not None
                and buyer_affiliate["id"] == affiliate["id"]
            )
        ):
            return False, "self_referral", None

        # 如果买家本身已经是分销员，则绑定同时修改其树结构。
        # 所有可预期的拒绝都必须在发生写入之前完成。
        if buyer_affiliate is not None:
            if buyer_affiliate["parent_id"] is not None:
                existing = self._affiliate_by_id(
                    buyer_affiliate["parent_id"]
                )
                return False, "already_referred", row_dict(existing)

            try:
                new_level = self._check_new_parent(
                    buyer_affiliate["id"],
                    affiliate["id"],
                )

                subtree = self._collect_subtree(buyer_affiliate["id"])

                if any(
                    new_level + relative_depth > MAX_TREE_DEPTH
                    for _, relative_depth in subtree
                ):
                    return False, "tree_too_deep", None

            except AffiliateError as exc:
                if exc.code in {
                    "cycle",
                    "tree_too_deep",
                    "self_referral",
                }:
                    return False, exc.code, None
                raise

        else:
            # 普通买家同样不能绑定到已经超过深度上限的推荐链。
            try:
                chain = self._ancestor_chain(affiliate["id"])
            except AffiliateError as exc:
                if exc.code in {"cycle", "tree_too_deep"}:
                    return False, exc.code, None
                raise

            if len(chain) > MAX_TREE_DEPTH:
                return False, "tree_too_deep", None

        at = now_beijing()

        if buyer_affiliate is not None:
            self._attach_existing_affiliate(
                buyer_affiliate,
                affiliate,
                at,
            )

        self._insert_referral(buyer_id, affiliate, source, at)

        return True, "ok", dict(affiliate)

    @read_transaction
    def get_referrer(
        self,
        buyer_id: str,
    ) -> dict[str, Any] | None:
        buyer_id = require_text(buyer_id, "buyer_id")
        return row_dict(self._referrer(buyer_id))

    # ========================================================================
    # 订单与佣金
    # ========================================================================

    def _conversion_by_order(
        self,
        order_ref: str,
    ) -> sqlite3.Row | None:
        return self._conn.execute(
            """
            SELECT *
            FROM conversions
            WHERE order_ref = ?
            """,
            (order_ref,),
        ).fetchone()

    def _require_conversion(self, order_ref: str) -> sqlite3.Row:
        order_ref = require_text(order_ref, "order_ref")
        conversion = self._conversion_by_order(order_ref)

        if conversion is None:
            raise AffiliateError(
                "conversion_not_found",
                "订单不存在",
                {"order_ref": order_ref},
            )

        return conversion

    @staticmethod
    def _public_conversion(
        conversion: sqlite3.Row,
    ) -> dict[str, Any]:
        result = dict(conversion)

        # 不在常规订单结果中回传原始 IP 和内部幂等快照。
        result.pop("result_json", None)
        result.pop("ip", None)

        result["suspicious_ip"] = bool(result["suspicious_ip"])

        result["flags"] = (
            ["suspicious_ip"]
            if result["suspicious_ip"]
            else []
        )

        return result

    def _check_suspicious_ip(
        self,
        ip: str,
        buyer_id: str,
        occurred_at: str,
    ) -> bool:
        if not ip:
            return False

        current = datetime.strptime(occurred_at, TIME_FORMAT)

        try:
            lower = (
                current - timedelta(hours=IP_WINDOW_HOURS)
            ).strftime(TIME_FORMAT)
        except OverflowError as exc:
            raise AffiliateError(
                "invalid_time",
                "订单时间超出支持范围",
            ) from exc

        # 排除当前买家后再加一，重复购买不会重复计入不同买家数量。
        count = self._conn.execute(
            """
            SELECT COUNT(DISTINCT buyer_id)
            FROM conversions
            WHERE ip = ?
              AND occurred_at > ?
              AND occurred_at <= ?
              AND buyer_id <> ?
            """,
            (ip, lower, occurred_at, buyer_id),
        ).fetchone()[0]

        return count + 1 > IP_BUYER_LIMIT

    @write_transaction
    def record_conversion(
        self,
        order_ref: str,
        buyer_id: str,
        amount_cents: int,
        product_id: str = "",
        occurred_at: str | datetime | None = None,
        ip: str | None = None,
    ) -> dict[str, Any]:
        """
        记录支付成功订单并生成最多三级佣金。

        幂等键为 order_ref。重复请求始终返回第一次成功落库时的结果，
        即使当前费率、分销员状态或佣金结算状态已经发生变化。

        当前实时状态请使用 get_conversion 查询。
        """
        order_ref = require_text(order_ref, "order_ref")

        # 必须在同一个 BEGIN IMMEDIATE 事务内先查幂等键。
        existing = self._conversion_by_order(order_ref)

        if existing is not None:
            if not existing["result_json"]:
                raise AffiliateError(
                    "missing_idempotency_snapshot",
                    "订单缺少幂等结果快照",
                )

            try:
                return json.loads(existing["result_json"])
            except json.JSONDecodeError as exc:
                raise AffiliateError(
                    "invalid_idempotency_snapshot",
                    "订单幂等结果快照损坏",
                ) from exc

        buyer_id = require_text(buyer_id, "buyer_id")
        product_id = require_text(
            product_id,
            "product_id",
            allow_empty=True,
        )

        if type(amount_cents) is not int or not (
            0 < amount_cents <= SQLITE_MAX_INTEGER
        ):
            raise AffiliateError(
                "invalid_amount",
                "订单金额必须是正整数分，且不能超出 SQLite 整数范围",
            )

        event_time = normalize_time(occurred_at)
        at = now_beijing()
        normalized_ip = normalize_ip(ip)

        suspicious = self._check_suspicious_ip(
            normalized_ip,
            buyer_id,
            event_time,
        )

        conversion_id = new_id("conv")

        self._conn.execute(
            """
            INSERT INTO conversions (
                id, order_ref, buyer_id, product_id,
                amount_cents, currency, occurred_at, created_at,
                ip, suspicious_ip, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversion_id,
                order_ref,
                buyer_id,
                product_id,
                amount_cents,
                "CNY",
                event_time,
                at,
                normalized_ip,
                1 if suspicious else 0,
                "active",
            ),
        )

        self._audit(
            "conversion",
            conversion_id,
            "create",
            {
                "order_ref": order_ref,
                "buyer_id": buyer_id,
                "product_id": product_id,
                "amount_cents": amount_cents,
                "suspicious_ip": suspicious,
            },
            at,
        )

        if suspicious:
            self._audit(
                "conversion",
                conversion_id,
                "suspicious_ip",
                {
                    "window_hours": IP_WINDOW_HOURS,
                    "buyer_limit": IP_BUYER_LIMIT,
                    "blocked": False,
                },
                at,
            )

        commissions: list[dict[str, Any]] = []
        referrer = self._referrer(buyer_id)

        # 单笔佣金总额使用向下取整的硬上限。
        # 分级独立四舍五入可能导致小额订单合计超过 50%，
        # 因此优先保留低层级佣金，再限制剩余层级的可分配额度。
        remaining_cap = (
            amount_cents * MAX_COMMISSION_BPS
        ) // BPS_DENOMINATOR

        if referrer is not None:
            # 先验证整条上级链，防止损坏的数据造成重复返佣。
            chain = self._ancestor_chain(referrer["id"])

            for level, affiliate in enumerate(
                chain[:MAX_LEVELS],
                start=1,
            ):
                # 自荐防御采用双层检查：绑定时拒绝，计算时再次过滤。
                if (
                    affiliate["user_id"]
                    and affiliate["user_id"] == buyer_id
                ):
                    self._audit(
                        "conversion",
                        conversion_id,
                        "self_referral",
                        {
                            "affiliate_id": affiliate["id"],
                            "level": level,
                            "blocked": True,
                        },
                        at,
                    )
                    continue

                if not affiliate["is_active"]:
                    continue

                rate_bps = self._rates_bps[level]

                if rate_bps == 0:
                    continue

                calculated = commission_of(amount_cents, rate_bps)
                actual = min(calculated, remaining_cap)

                if actual != calculated:
                    self._audit(
                        "conversion",
                        conversion_id,
                        "commission_cap_applied",
                        {
                            "level": level,
                            "calculated_cents": calculated,
                            "actual_cents": actual,
                        },
                        at,
                    )

                # 零佣金不生成无意义的待结算流水。
                if actual == 0:
                    continue

                commission_id = new_id("com")

                self._conn.execute(
                    """
                    INSERT INTO commissions (
                        id, conversion_id, affiliate_id,
                        level, rate_bps, amount_cents,
                        reserved_cents, paid_cents, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        commission_id,
                        conversion_id,
                        affiliate["id"],
                        level,
                        rate_bps,
                        actual,
                        0,
                        0,
                        "pending",
                        at,
                    ),
                )

                remaining_cap -= actual

                self._audit(
                    "commission",
                    commission_id,
                    "create",
                    {
                        "conversion_id": conversion_id,
                        "order_ref": order_ref,
                        "affiliate_id": affiliate["id"],
                        "affiliate_code": affiliate["code"],
                        "level": level,
                        "rate_bps": rate_bps,
                        "amount_cents": actual,
                        "status": "pending",
                    },
                    at,
                )

                commissions.append(
                    {
                        "level": level,
                        "affiliate_code": affiliate["code"],
                        "amount_cents": actual,
                        "rate_bps": rate_bps,
                    }
                )

        conversion = self._require_conversion(order_ref)

        result = {
            "conversion": self._public_conversion(conversion),
            "commissions": commissions,
        }

        self._conn.execute(
            """
            UPDATE conversions
            SET result_json = ?
            WHERE id = ?
            """,
            (json_dumps(result), conversion_id),
        )

        return result

    @read_transaction
    def get_conversion(
        self,
        order_ref: str,
    ) -> dict[str, Any]:
        """返回订单与佣金当前状态，而不是首次计算快照。"""
        conversion = self._require_conversion(order_ref)

        rows = self._conn.execute(
            """
            SELECT
                c.*,
                a.code AS affiliate_code
            FROM commissions AS c
            JOIN affiliates AS a ON a.id = c.affiliate_id
            WHERE c.conversion_id = ?
            ORDER BY c.level
            """,
            (conversion["id"],),
        ).fetchall()

        return {
            "conversion": self._public_conversion(conversion),
            "commissions": [dict(row) for row in rows],
        }

    @read_transaction
    def list_commissions(
        self,
        affiliate_code: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        require_integer(limit, "limit", minimum=1, maximum=100000)

        if status is not None and status not in {
            "pending",
            "available",
            "paid",
            "void",
        }:
            raise AffiliateError(
                "invalid_status",
                "无效的佣金状态",
            )

        affiliate_id = None

        if affiliate_code is not None:
            affiliate_id = self._require_affiliate(
                affiliate_code
            )["id"]

        rows = self._conn.execute(
            """
            SELECT
                c.*,
                a.code AS affiliate_code,
                v.order_ref,
                v.buyer_id,
                v.product_id
            FROM commissions AS c
            JOIN affiliates AS a ON a.id = c.affiliate_id
            JOIN conversions AS v ON v.id = c.conversion_id
            WHERE (? IS NULL OR c.affiliate_id = ?)
              AND (? IS NULL OR c.status = ?)
            ORDER BY c.created_at DESC, c.id DESC
            LIMIT ?
            """,
            (
                affiliate_id,
                affiliate_id,
                status,
                status,
                limit,
            ),
        ).fetchall()

        return [dict(row) for row in rows]

    @write_transaction
    def release_due(self, order_ref: str, cutoff_utc: int, hold_seconds: int,
                    refund_seconds: int) -> dict[str, Any]:
        """自动释放使用固定 UTC 秒截点和两个显式配置的窗口。"""
        cutoff = require_integer(cutoff_utc, "cutoff_utc", minimum=0)
        window = max(require_integer(hold_seconds, "hold_seconds", minimum=0),
                     require_integer(refund_seconds, "refund_seconds", minimum=0))
        conversion = self._require_conversion(order_ref)
        paid = datetime.strptime(conversion["occurred_at"], TIME_FORMAT).replace(tzinfo=BEIJING_TZ)
        if cutoff < int(paid.timestamp()) + window or self._has_refund(conversion["id"]):
            return {"order_ref": order_ref, "released_count": 0, "released_cents": 0}
        return self._release_commissions(conversion)

    def _has_refund(self, conversion_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM refund_events WHERE conversion_id=?", (conversion_id,)
        ).fetchone() is not None

    @write_transaction
    def release_commissions(
        self,
        order_ref: str,
    ) -> dict[str, Any]:
        """
        将指定订单的 pending 佣金转为 available。

        应由可信结算任务在退款观察期结束后调用。
        重复释放不会重复增加余额。
        """
        return self._release_commissions(self._require_conversion(order_ref))

    def _release_commissions(self, conversion: sqlite3.Row) -> dict[str, Any]:
        if self._has_refund(conversion["id"]):
            raise AffiliateError("refund_blocked", "退款订单停止释放")
        if conversion["status"] == "void":
            raise AffiliateError(
                "conversion_void",
                "已撤销的订单不能释放佣金",
            )

        rows = self._conn.execute(
            """
            SELECT *
            FROM commissions
            WHERE conversion_id = ?
              AND status = 'pending'
            ORDER BY level
            """,
            (conversion["id"],),
        ).fetchall()

        at = now_beijing()
        released_cents = 0

        for row in rows:
            cursor = self._conn.execute(
                """
                UPDATE commissions
                SET status = 'available', released_at = ?
                WHERE id = ?
                  AND status = 'pending'
                """,
                (at, row["id"]),
            )

            if cursor.rowcount != 1:
                raise AffiliateError(
                    "ledger_inconsistent",
                    "佣金释放状态不一致",
                )

            released_cents += row["amount_cents"]

            self._audit(
                "commission",
                row["id"],
                "release",
                {
                    "old_status": "pending",
                    "new_status": "available",
                    "amount_cents": row["amount_cents"],
                    "order_ref": conversion["order_ref"],
                },
                at,
            )

        return {
            "order_ref": conversion["order_ref"],
            "released_count": len(rows),
            "released_cents": released_cents,
        }

    @write_transaction
    def void_conversion(
        self,
        order_ref: str,
        reason: str,
    ) -> dict[str, Any]:
        """
        撤销订单佣金。

        - 已实际支付（包括部分支付）的佣金禁止直接撤销。
        - 未审核的提现申请自动整笔拒绝并解冻。
        - 已审核的提现可能已经进入外部支付流程，因此先阻断撤销，
          必须确认未打款并显式拒绝该提现后才能继续退款。
        """
        conversion = self._require_conversion(order_ref)
        reason = require_text(reason, "reason", max_length=2000)
        if self._has_refund(conversion["id"]) and conversion["status"] != "void":
            raise AffiliateError("refund_blocked", "部分退款待复核")

        if conversion["status"] == "void":
            return {
                "order_ref": conversion["order_ref"],
                "status": "void",
                "already_void": True,
                "voided_count": 0,
                "voided_cents": 0,
                "rejected_payout_ids": [],
            }

        rows = self._conn.execute(
            """
            SELECT *
            FROM commissions
            WHERE conversion_id = ?
            ORDER BY level
            """,
            (conversion["id"],),
        ).fetchall()

        for row in rows:
            if row["status"] == "paid" or row["paid_cents"] > 0:
                raise AffiliateError(
                    "commission_already_paid",
                    "订单包含已支付或部分支付的佣金，不能直接撤销",
                    {
                        "commission_id": row["id"],
                        "paid_cents": row["paid_cents"],
                    },
                )

        associated_payouts = self._conn.execute(
            """
            SELECT DISTINCT p.*
            FROM payouts AS p
            JOIN payout_allocations AS pa ON pa.payout_id = p.id
            JOIN commissions AS c ON c.id = pa.commission_id
            WHERE c.conversion_id = ?
              AND p.status IN ('requested', 'approved')
            ORDER BY p.id
            """,
            (conversion["id"],),
        ).fetchall()

        approved_ids = [
            payout["id"]
            for payout in associated_payouts
            if payout["status"] == "approved"
        ]

        if approved_ids:
            raise AffiliateError(
                "payout_in_progress",
                "相关提现已审核，请先确认未打款并拒绝提现",
                {"payout_ids": approved_ids},
            )

        at = now_beijing()
        rejected_ids: list[str] = []

        for payout in associated_payouts:
            self._reject_payout_internal(
                payout,
                f"订单退款自动解除冻结：{conversion['order_ref']}",
                at,
            )
            rejected_ids.append(payout["id"])

        voided_count = 0
        voided_cents = 0

        for row in rows:
            if row["status"] == "void":
                continue

            cursor = self._conn.execute(
                """
                UPDATE commissions
                SET status = 'void', voided_at = ?
                WHERE id = ?
                  AND status IN ('pending', 'available')
                  AND paid_cents = 0
                  AND reserved_cents = 0
                """,
                (at, row["id"]),
            )

            if cursor.rowcount != 1:
                raise AffiliateError(
                    "ledger_inconsistent",
                    "佣金存在未解除的冻结金额或状态异常",
                    {"commission_id": row["id"]},
                )

            voided_count += 1
            voided_cents += row["amount_cents"]

            self._audit(
                "commission",
                row["id"],
                "void",
                {
                    "old_status": row["status"],
                    "new_status": "void",
                    "reason": reason,
                    "amount_cents": row["amount_cents"],
                    "order_ref": conversion["order_ref"],
                },
                at,
            )

        self._conn.execute(
            """
            UPDATE conversions
            SET status = 'void', void_reason = ?, voided_at = ?
            WHERE id = ?
            """,
            (reason, at, conversion["id"]),
        )

        self._audit(
            "conversion",
            conversion["id"],
            "void",
            {
                "reason": reason,
                "voided_count": voided_count,
                "voided_cents": voided_cents,
                "rejected_payout_ids": rejected_ids,
            },
            at,
        )

        return {
            "order_ref": conversion["order_ref"],
            "status": "void",
            "already_void": False,
            "voided_count": voided_count,
            "voided_cents": voided_cents,
            "rejected_payout_ids": rejected_ids,
        }

    @write_transaction
    def apply_refund(self, order_ref: str, refund_key: str, amount_cents: int,
                     currency: str = "CNY") -> dict[str, Any]:
        """仅供已验真渠道或后台二次确认调用。分笔退款整体挂起，禁止推断分摊。"""
        v = self._require_conversion(order_ref)
        key = require_text(refund_key, "refund_key", max_length=2048)
        require_integer(amount_cents, "amount_cents", minimum=1)
        if currency != v["currency"] or currency != "CNY":
            raise AffiliateError("refund_currency", "币种不匹配")
        old = self._conn.execute("SELECT * FROM refund_events WHERE refund_key=?", (key,)).fetchone()
        if old:
            if old["conversion_id"] != v["id"] or old["amount_cents"] != amount_cents:
                raise AffiliateError("refund_conflict", "退款号与业务字段冲突")
            return {"status": old["status"], "duplicate": True}

        prior = self._conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) FROM refund_events WHERE conversion_id=?",
            (v["id"],)
        ).fetchone()[0]
        if v["status"] != "active" or prior + amount_cents > v["amount_cents"]:
            raise AffiliateError("refund_limit", "重复撤销或累计退款超限")
        if self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='affiliate_debts'"
        ).fetchone() and self._conn.execute(
            "SELECT 1 FROM affiliate_debts WHERE source_order=?", (order_ref,)
        ).fetchone():
            raise AffiliateError("legacy_debt", "存量欠款须人工对账")

        at = now_beijing()
        status = "void" if amount_cents == v["amount_cents"] else "review"
        self._conn.execute(
            "INSERT INTO refund_events VALUES(?,?,?,?,?,?)",
            (key, v["id"], amount_cents, currency, status, at)
        )
        self._audit("conversion", v["id"], "refund", {
            "amount_cents": amount_cents, "status": status
        }, at)
        if status == "void":
            # 未派发的整笔申请取消。旧版已批订单没有派发记录，保留冻结等人工查单。
            cancellable = self._conn.execute("""
                SELECT DISTINCT p.* FROM payouts p
                JOIN payout_allocations a ON a.payout_id=p.id
                JOIN commissions c ON c.id=a.commission_id
                LEFT JOIN payout_requests r ON r.payout_id=p.id
                LEFT JOIN payout_dispatch d ON d.payout_id=p.id
                WHERE c.conversion_id=? AND d.payout_id IS NULL
                  AND (p.status='requested' OR (p.status='approved' AND r.payout_id IS NOT NULL))
            """, (v["id"],)).fetchall()
            for payout in cancellable:
                self._reject_payout_internal(payout, "全额退款，未派发", at)
            self._conn.execute("""
                UPDATE conversions SET status='void', voided_at=?, void_reason='refund'
                WHERE id=?
            """, (at, v["id"]))
            self._finish_refund(v["id"], at)
        return {"status": status, "duplicate": False}

    def _finish_refund(self, conversion_id: str, at: str) -> None:
        """退款和查单共用。只按实付分配记账，已付、在途和剩余作废金额分开计算。"""
        refund = self._conn.execute(
            "SELECT refund_key FROM refund_events WHERE conversion_id=? AND status='void'",
            (conversion_id,)
        ).fetchone()
        if not refund:
            return
        rows = self._conn.execute(
            "SELECT * FROM commissions WHERE conversion_id=?", (conversion_id,)
        ).fetchall()
        for c in rows:
            allocations = self._conn.execute("""
                SELECT a.amount_cents, p.id, p.status, p.payment_ref, p.affiliate_id
                FROM payout_allocations a JOIN payouts p ON p.id=a.payout_id
                WHERE a.commission_id=? AND p.status!='rejected'
            """, (c["id"],)).fetchall()
            paid = [a for a in allocations if a["status"] == "paid"]
            if (sum(a["amount_cents"] for a in paid) != c["paid_cents"]
                    or sum(a["amount_cents"] for a in allocations) != c["paid_cents"] + c["reserved_cents"]
                    or any(a["affiliate_id"] != c["affiliate_id"] for a in allocations)
                    or any(not a["payment_ref"] for a in paid)):
                raise AffiliateError("ledger_inconsistent", "分配无法追溯，请人工复核")
            for a in paid:
                inserted = self._conn.execute("""
                    INSERT INTO refund_receivable
                    (refund_key,payout_id,commission_id,due_cents,created_at) VALUES(?,?,?,?,?)
                    ON CONFLICT(refund_key,payout_id,commission_id) DO NOTHING
                """, (refund["refund_key"], a["id"], c["id"], a["amount_cents"], at))
                if inserted.rowcount:
                    self._audit("commission", c["id"], "due", {
                        "payout_id": a["id"], "amount_cents": a["amount_cents"]
                    }, at)
            if c["status"] != "void" and not (c["reserved_cents"] or c["paid_cents"]):
                self._conn.execute(
                    "UPDATE commissions SET status='void',voided_at=? WHERE id=?", (at, c["id"])
                )
                self._audit("commission", c["id"], "void", {"amount_cents": c["amount_cents"]}, at)

    # ========================================================================
    # 余额与提现
    # ========================================================================

    def _balance_details(
        self,
        affiliate_id: str,
    ) -> dict[str, int]:
        row = self._conn.execute(
            """
            SELECT
                COALESCE(SUM(
                    CASE WHEN status = 'pending' OR blocked
                         THEN effective_cents - paid_cents - reserved_cents ELSE 0 END
                ), 0) AS unreleased,
                COALESCE(SUM(
                    CASE WHEN status = 'available' AND NOT blocked
                         THEN effective_cents - paid_cents - reserved_cents
                         ELSE 0 END
                ), 0) AS available,
                COALESCE(SUM(reserved_cents), 0) AS frozen,
                COALESCE(SUM(paid_cents), 0) AS paid,
                COALESCE(SUM(effective_cents), 0) AS total
            FROM commission_funds
            WHERE affiliate_id = ?
              AND status <> 'void'
            """,
            (affiliate_id,),
        ).fetchone()

        result = {
            "unreleased": row["unreleased"],
            "available": row["available"],
            "frozen": row["frozen"],
            "paid": row["paid"],
            "total": row["total"],
        }

        accounted = (
            result["unreleased"]
            + result["available"]
            + result["frozen"]
            + result["paid"]
        )

        if accounted != result["total"]:
            raise AffiliateError(
                "ledger_inconsistent",
                "佣金余额不满足资金守恒",
                result,
            )

        return result

    def _balance(
        self,
        affiliate_id: str,
    ) -> dict[str, int]:
        details = self._balance_details(affiliate_id)

        # 对外四项余额中，pending 包括待释放和提现冻结两部分。
        # 因此始终满足 pending + available + paid = total。
        return {
            "pending": details["unreleased"] + details["frozen"],
            "available": details["available"],
            "paid": details["paid"],
            "total": details["total"],
        }

    @read_transaction
    def get_balance(
        self,
        affiliate_code: str,
    ) -> dict[str, int]:
        affiliate = self._require_affiliate(affiliate_code)
        return self._balance(affiliate["id"])

    @read_transaction
    def get_balance_details(
        self,
        affiliate_code: str,
    ) -> dict[str, int]:
        affiliate = self._require_affiliate(affiliate_code)
        return self._balance_details(affiliate["id"])

    def _require_payout(self, payout_id: str) -> sqlite3.Row:
        payout_id = require_text(payout_id, "payout_id")

        payout = self._conn.execute(
            """
            SELECT *
            FROM payouts
            WHERE id = ?
            """,
            (payout_id,),
        ).fetchone()

        if payout is None:
            raise AffiliateError(
                "payout_not_found",
                "提现申请不存在",
            )

        return payout

    def _payout_allocations(
        self,
        payout_id: str,
    ) -> list[sqlite3.Row]:
        return self._conn.execute(
            """
            SELECT
                pa.payout_id,
                pa.commission_id,
                pa.amount_cents AS allocated_cents,
                c.affiliate_id,
                c.amount_cents AS commission_cents,
                c.reserved_cents,
                c.paid_cents,
                c.status AS commission_status
            FROM payout_allocations AS pa
            JOIN commissions AS c ON c.id = pa.commission_id
            WHERE pa.payout_id = ?
            ORDER BY pa.commission_id
            """,
            (payout_id,),
        ).fetchall()

    def _validate_payout_allocations(
        self,
        payout: sqlite3.Row,
    ) -> list[sqlite3.Row]:
        allocations = self._payout_allocations(payout["id"])

        allocated_total = sum(
            row["allocated_cents"]
            for row in allocations
        )

        if not allocations or allocated_total != payout["amount_cents"]:
            raise AffiliateError(
                "ledger_inconsistent",
                "提现金额与资金分配明细不一致",
            )

        for allocation in allocations:
            if allocation["affiliate_id"] != payout["affiliate_id"]:
                raise AffiliateError(
                    "ledger_inconsistent",
                    "提现资金归属不一致",
                )

            if (
                allocation["commission_status"] != "available"
                or allocation["reserved_cents"]
                < allocation["allocated_cents"]
            ):
                raise AffiliateError(
                    "ledger_inconsistent",
                    "提现冻结金额不足或佣金状态异常",
                )

        return allocations

    @write_transaction
    def request_payout(
        self,
        affiliate_code: str,
        amount_cents: int,
        note: str = "",
        *,
        request_id: str | None = None,
        destination_ref: str | None = None,
    ) -> dict[str, Any]:
        """
        申请提现并冻结可用余额。

        按佣金释放时间先进先出分配，支持单条佣金部分提现。
        此处只冻结余额，不将其提前计入已支付。
        """
        affiliate = self._require_affiliate(affiliate_code)
        note = require_text(
            note,
            "note",
            allow_empty=True,
            max_length=2000,
        )

        if type(amount_cents) is not int or not (
            0 < amount_cents <= SQLITE_MAX_INTEGER
        ):
            raise AffiliateError(
                "invalid_amount",
                "提现金额必须是正整数分",
            )

        # 旧调用没有请求号，仍按单次申请处理。新接入方重试须携带原请求号。
        request_id = new_id("req") if request_id is None else require_text(request_id, "request_id")
        destination_ref = (affiliate["id"] if destination_ref is None
                           else require_text(destination_ref, "destination_ref"))
        previous = self._conn.execute("""
            SELECT r.destination_ref, r.payout_id, p.amount_cents
            FROM payout_requests r JOIN payouts p ON p.id=r.payout_id
            WHERE r.affiliate_id=? AND r.request_id=?
        """, (affiliate["id"], request_id)).fetchone()
        if previous:
            if previous["amount_cents"] != amount_cents or previous["destination_ref"] != destination_ref:
                raise AffiliateError("request_conflict", "提现请求号与金额或目的地冲突")
            return dict(self._require_payout(previous["payout_id"]))

        if amount_cents < self._min_payout_cents:
            raise AffiliateError(
                "below_min_payout",
                f"最低提现金额为 {self._min_payout_cents} 分",
                {"minimum_cents": self._min_payout_cents},
            )

        if not affiliate["is_active"]:
            raise AffiliateError(
                "affiliate_inactive",
                "该分销员已停用，不能申请提现",
            )

        balance = self._balance_details(affiliate["id"])

        if balance["available"] < amount_cents:
            raise AffiliateError(
                "insufficient_balance",
                "可提现余额不足",
                {
                    "available_cents": balance["available"],
                    "requested_cents": amount_cents,
                },
            )

        payout_id = new_id("pay")
        at = now_beijing()

        self._conn.execute(
            """
            INSERT INTO payouts (
                id, affiliate_id, amount_cents,
                status, note, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                payout_id,
                affiliate["id"],
                amount_cents,
                "requested",
                note,
                at,
            ),
        )

        self._conn.execute(
            "INSERT INTO payout_requests VALUES(?,?,?,?)",
            (payout_id, affiliate["id"], request_id, destination_ref)
        )
        rows = self._conn.execute(
            """
            SELECT *
            FROM commission_funds
            WHERE affiliate_id = ?
              AND NOT blocked AND status = 'available'
              AND amount_cents - paid_cents - reserved_cents > 0
            ORDER BY released_at ASC, created_at ASC, id ASC
            """,
            (affiliate["id"],),
        ).fetchall()

        remaining = amount_cents
        allocation_count = 0

        for row in rows:
            if remaining == 0:
                break

            usable = (
                row["amount_cents"]
                - row["paid_cents"]
                - row["reserved_cents"]
            )

            allocated = min(usable, remaining)

            if allocated <= 0:
                continue

            cursor = self._conn.execute(
                """
                UPDATE commissions
                SET reserved_cents = reserved_cents + ?
                WHERE id = ?
                  AND status = 'available'
                  AND amount_cents - paid_cents - reserved_cents >= ?
                """,
                (allocated, row["id"], allocated),
            )

            if cursor.rowcount != 1:
                raise AffiliateError(
                    "ledger_inconsistent",
                    "冻结佣金时可用金额发生异常",
                )

            self._conn.execute(
                """
                INSERT INTO payout_allocations (
                    payout_id, commission_id, amount_cents, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (payout_id, row["id"], allocated, at),
            )

            self._audit(
                "commission",
                row["id"],
                "reserve",
                {
                    "payout_id": payout_id,
                    "amount_cents": allocated,
                    "old_reserved_cents": row["reserved_cents"],
                    "new_reserved_cents": (
                        row["reserved_cents"] + allocated
                    ),
                },
                at,
            )

            remaining -= allocated
            allocation_count += 1

        if remaining != 0:
            raise AffiliateError(
                "ledger_inconsistent",
                "可提现余额与资金明细不一致",
            )

        self._audit(
            "payout",
            payout_id,
            "create",
            {
                "affiliate_id": affiliate["id"],
                "affiliate_code": affiliate["code"],
                "amount_cents": amount_cents,
                "status": "requested",
                "allocation_count": allocation_count,
                "note": note,
            },
            at,
        )

        return dict(self._require_payout(payout_id))

    def _ensure_payable(self, payout: sqlite3.Row) -> None:
        if not self._affiliate_by_id(payout["affiliate_id"])["is_active"]:
            raise AffiliateError("affiliate_inactive", "收款方已停用")
        if self._conn.execute("""
            SELECT 1 FROM payout_allocations a JOIN commission_funds c ON c.id=a.commission_id
            WHERE a.payout_id=? AND c.blocked
        """, (payout["id"],)).fetchone():
            raise AffiliateError("refund_blocked", "退款订单停止出款")

    def _ensure_no_dispatch(self, payout_id: str) -> None:
        if self._conn.execute("""
            SELECT 1 FROM payout_dispatch WHERE payout_id=? AND status='in_flight'
        """, (payout_id,)).fetchone():
            raise AffiliateError("payout_in_progress", "出款结果未知，须先查单")

    @write_transaction
    def claim_dispatch(self, payout_id: str, channel: str) -> dict[str, Any]:
        """已审核出款仅一次返回 send=True。提交后才允许适配器发送，重试按原号查单。"""
        payout = self._require_payout(payout_id)
        channel = require_text(channel, "channel")
        request = self._conn.execute("""
            SELECT r.destination_ref, d.channel, d.status FROM payout_requests r
            LEFT JOIN payout_dispatch d USING(payout_id) WHERE r.payout_id=?
        """, (payout["id"],)).fetchone()
        if not request:
            raise AffiliateError("legacy_payout", "历史提现请人工查单")
        intent = {"payout_id": payout["id"], "channel": channel, "currency": "CNY",
                  "amount_cents": payout["amount_cents"], "destination_ref": request["destination_ref"]}
        if request["channel"] is not None:
            if request["channel"] != channel:
                raise AffiliateError("channel_conflict", "不得跨渠道重试")
            return {"send": False, "status": request["status"], "intent": intent}
        if payout["status"] != "approved":
            raise AffiliateError("invalid_payout_status", "仅允许派发已批提现")
        self._validate_payout_allocations(payout)
        self._ensure_payable(payout)
        self._conn.execute(
            "INSERT INTO payout_dispatch VALUES(?,?,'in_flight',?)",
            (payout["id"], channel, now_beijing())
        )
        self._audit("payout", payout["id"], "dispatch", {"amount_cents": payout["amount_cents"]})
        return {"send": True, "status": "in_flight", "intent": intent}

    @write_transaction
    def resolve_dispatch(self, payout_id: str, *, channel: str, destination_ref: str,
                         currency: str, amount_cents: int, status: str,
                         payment_ref: str | None = None) -> dict[str, Any]:
        """仅接收可信适配器核验过的结果。failed 必须是确定未付款的终态。"""
        payout = self._require_payout(payout_id)
        dispatch = self._conn.execute("""
            SELECT d.*, r.destination_ref FROM payout_dispatch d
            JOIN payout_requests r USING(payout_id) WHERE d.payout_id=?
        """, (payout["id"],)).fetchone()
        if (not dispatch or dispatch["channel"] != channel or currency != "CNY"
                or dispatch["destination_ref"] != destination_ref
                or type(amount_cents) is not int or payout["amount_cents"] != amount_cents
                or status not in ("unknown", "paid", "failed")
                or (status != "paid" and payment_ref is not None)):
            raise AffiliateError("result_conflict", "查单结果与提现不符")
        if dispatch["status"] != "in_flight":
            if dispatch["status"] != status or payout["payment_ref"] != payment_ref:
                raise AffiliateError("result_conflict", "查单终态冲突")
            return dict(payout)
        if status == "unknown":
            return dict(payout)
        if status == "paid":
            result = self._mark_paid(payout, require_text(payment_ref, "payment_ref"))
        else:
            result = self._reject_payout_internal(payout, "查单确认未付", now_beijing())
        self._conn.execute("UPDATE payout_dispatch SET status=? WHERE payout_id=?",
                           (status, payout["id"]))
        self._finish_payout_refunds(payout["id"])
        return result

    def _finish_payout_refunds(self, payout_id: str) -> None:
        rows = self._conn.execute("""
            SELECT DISTINCT c.conversion_id FROM commissions c
            JOIN payout_allocations a ON a.commission_id=c.id WHERE a.payout_id=?
        """, (payout_id,)).fetchall()
        for row in rows:
            self._finish_refund(row["conversion_id"], now_beijing())

    @write_transaction
    def approve_payout(
        self,
        payout_id: str,
    ) -> dict[str, Any]:
        payout = self._require_payout(payout_id)

        if payout["status"] == "approved":
            return dict(payout)

        if payout["status"] != "requested":
            raise AffiliateError(
                "invalid_payout_status",
                "只有 requested 状态的提现可以审核通过",
                {"status": payout["status"]},
            )

        self._validate_payout_allocations(payout)
        self._ensure_payable(payout)

        at = now_beijing()

        self._conn.execute(
            """
            UPDATE payouts
            SET status = 'approved', approved_at = ?
            WHERE id = ?
              AND status = 'requested'
            """,
            (at, payout["id"]),
        )

        self._audit(
            "payout",
            payout["id"],
            "approve",
            {
                "old_status": "requested",
                "new_status": "approved",
                "amount_cents": payout["amount_cents"],
            },
            at,
        )

        return dict(self._require_payout(payout["id"]))

    def _reject_payout_internal(
        self,
        payout: sqlite3.Row,
        reason: str,
        at: str,
    ) -> dict[str, Any]:
        if payout["status"] == "rejected":
            return dict(payout)

        if payout["status"] not in {"requested", "approved"}:
            raise AffiliateError(
                "invalid_payout_status",
                "已支付的提现不能拒绝",
                {"status": payout["status"]},
            )

        allocations = self._validate_payout_allocations(payout)

        for allocation in allocations:
            amount = allocation["allocated_cents"]

            cursor = self._conn.execute(
                """
                UPDATE commissions
                SET reserved_cents = reserved_cents - ?
                WHERE id = ?
                  AND status = 'available'
                  AND reserved_cents >= ?
                """,
                (
                    amount,
                    allocation["commission_id"],
                    amount,
                ),
            )

            if cursor.rowcount != 1:
                raise AffiliateError(
                    "ledger_inconsistent",
                    "提现解冻失败",
                )

            self._audit(
                "commission",
                allocation["commission_id"],
                "unreserve",
                {
                    "payout_id": payout["id"],
                    "amount_cents": amount,
                    "reason": reason,
                    "old_reserved_cents": allocation["reserved_cents"],
                    "new_reserved_cents": (
                        allocation["reserved_cents"] - amount
                    ),
                },
                at,
            )

        self._conn.execute(
            """
            UPDATE payouts
            SET status = 'rejected',
                reject_reason = ?,
                settled_at = ?
            WHERE id = ?
            """,
            (reason, at, payout["id"]),
        )

        self._audit(
            "payout",
            payout["id"],
            "reject",
            {
                "old_status": payout["status"],
                "new_status": "rejected",
                "reason": reason,
                "amount_cents": payout["amount_cents"],
            },
            at,
        )

        return dict(self._require_payout(payout["id"]))

    @write_transaction
    def reject_payout(
        self,
        payout_id: str,
        reason: str,
    ) -> dict[str, Any]:
        """
        拒绝提现并释放冻结资金。

        对于已经 approved 的提现，调用者必须先确认外部渠道未打款。
        """
        payout = self._require_payout(payout_id)
        reason = require_text(reason, "reason", max_length=2000)

        self._ensure_no_dispatch(payout["id"])
        result = self._reject_payout_internal(payout, reason, now_beijing())
        self._finish_payout_refunds(payout["id"])
        return result

    @write_transaction
    def mark_payout_paid(
        self,
        payout_id: str,
        payment_ref: str,
    ) -> dict[str, Any]:
        """
        外部渠道确认支付成功后登记实际打款。

        payment_ref 必须是可信支付渠道提供的唯一流水号。
        相同提现号和相同渠道流水号可以安全重放。
        """
        payout = self._require_payout(payout_id)
        payment_ref = require_text(payment_ref, "payment_ref")
        self._ensure_no_dispatch(payout["id"])
        if payout["status"] == "approved":
            self._ensure_payable(payout)
        return self._mark_paid(payout, payment_ref)

    def _mark_paid(self, payout: sqlite3.Row, payment_ref: str) -> dict[str, Any]:
        if payout["status"] == "paid":
            if payout["payment_ref"] == payment_ref:
                return dict(payout)

            raise AffiliateError(
                "payment_ref_mismatch",
                "该提现已经使用其他渠道流水号支付",
            )

        if payout["status"] != "approved":
            raise AffiliateError(
                "invalid_payout_status",
                "只有审核通过的提现可以登记支付成功",
                {"status": payout["status"]},
            )

        duplicate = self._conn.execute(
            """
            SELECT id
            FROM payouts
            WHERE payment_ref = ?
            """,
            (payment_ref,),
        ).fetchone()

        if duplicate is not None:
            raise AffiliateError(
                "duplicate_payment_ref",
                "支付渠道流水号已经被其他提现使用",
            )

        allocations = self._validate_payout_allocations(payout)
        at = now_beijing()

        for allocation in allocations:
            amount = allocation["allocated_cents"]
            old_paid = allocation["paid_cents"]
            new_paid = old_paid + amount

            new_status = (
                "paid"
                if new_paid == allocation["commission_cents"]
                else "available"
            )

            cursor = self._conn.execute(
                """
                UPDATE commissions
                SET reserved_cents = reserved_cents - ?,
                    paid_cents = paid_cents + ?,
                    status = ?
                WHERE id = ?
                  AND status = 'available'
                  AND reserved_cents >= ?
                  AND amount_cents - paid_cents >= ?
                """,
                (
                    amount,
                    amount,
                    new_status,
                    allocation["commission_id"],
                    amount,
                    amount,
                ),
            )

            if cursor.rowcount != 1:
                raise AffiliateError(
                    "ledger_inconsistent",
                    "佣金支付登记失败",
                )

            self._audit(
                "commission",
                allocation["commission_id"],
                "pay",
                {
                    "payout_id": payout["id"],
                    "payment_ref": payment_ref,
                    "amount_cents": amount,
                    "old_paid_cents": old_paid,
                    "new_paid_cents": new_paid,
                    "new_status": new_status,
                },
                at,
            )

        self._conn.execute(
            """
            UPDATE payouts
            SET status = 'paid',
                payment_ref = ?,
                settled_at = ?
            WHERE id = ?
              AND status = 'approved'
            """,
            (payment_ref, at, payout["id"]),
        )

        self._audit(
            "payout",
            payout["id"],
            "pay",
            {
                "old_status": "approved",
                "new_status": "paid",
                "payment_ref": payment_ref,
                "amount_cents": payout["amount_cents"],
            },
            at,
        )

        return dict(self._require_payout(payout["id"]))

    @read_transaction
    def get_payout(
        self,
        payout_id: str,
    ) -> dict[str, Any]:
        payout = self._require_payout(payout_id)
        result = dict(payout)

        result["allocations"] = [
            dict(row)
            for row in self._payout_allocations(payout["id"])
        ]

        return result

    @read_transaction
    def list_payouts(
        self,
        affiliate_code: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        require_integer(limit, "limit", minimum=1, maximum=100000)

        if status is not None and status not in {
            "requested",
            "approved",
            "paid",
            "rejected",
        }:
            raise AffiliateError(
                "invalid_status",
                "无效的提现状态",
            )

        affiliate_id = None

        if affiliate_code is not None:
            affiliate_id = self._require_affiliate(
                affiliate_code
            )["id"]

        rows = self._conn.execute(
            """
            SELECT p.*, a.code AS affiliate_code
            FROM payouts AS p
            JOIN affiliates AS a ON a.id = p.affiliate_id
            WHERE (? IS NULL OR p.affiliate_id = ?)
              AND (? IS NULL OR p.status = ?)
            ORDER BY p.created_at DESC, p.id DESC
            LIMIT ?
            """,
            (
                affiliate_id,
                affiliate_id,
                status,
                status,
                limit,
            ),
        ).fetchall()

        return [dict(row) for row in rows]

    # ========================================================================
    # 统计报表
    # ========================================================================

    @read_transaction
    def report_affiliate(
        self,
        code: str,
    ) -> dict[str, Any]:
        affiliate = self._require_affiliate(code)
        affiliate_id = affiliate["id"]

        child_count = self._conn.execute(
            """
            SELECT COUNT(*)
            FROM affiliates
            WHERE parent_id = ?
            """,
            (affiliate_id,),
        ).fetchone()[0]

        referral_count = self._conn.execute(
            """
            SELECT COUNT(*)
            FROM referrals
            WHERE affiliate_id = ?
            """,
            (affiliate_id,),
        ).fetchone()[0]

        rows = self._conn.execute(
            """
            SELECT
                level,
                COUNT(DISTINCT conversion_id) AS order_count,
                COALESCE(SUM(effective_cents), 0) AS amount_cents
            FROM commission_funds
            WHERE affiliate_id = ?
              AND status <> 'void'
            GROUP BY level
            ORDER BY level
            """,
            (affiliate_id,),
        ).fetchall()

        by_level = {
            level: {
                "level": level,
                "order_count": 0,
                "amount_cents": 0,
            }
            for level in range(1, MAX_LEVELS + 1)
        }

        for row in rows:
            by_level[row["level"]] = dict(row)

        order_count = self._conn.execute(
            """
            SELECT COUNT(DISTINCT conversion_id)
            FROM commissions
            WHERE affiliate_id = ?
              AND status <> 'void'
            """,
            (affiliate_id,),
        ).fetchone()[0]

        return {
            "affiliate": dict(affiliate),
            "child_count": child_count,
            "referral_count": referral_count,
            "order_count": order_count,
            "commissions_by_level": list(by_level.values()),
            "balance": self._balance(affiliate_id),
            "balance_details": self._balance_details(affiliate_id),
        }

    @read_transaction
    def report_tree(
        self,
        code: str,
        depth: int = MAX_LEVELS,
    ) -> dict[str, Any]:
        """
        返回分销员子树，depth 不包含根节点。

        每层佣金为该层所有分销员自身获得的有效佣金之和。
        不重复累计其下级佣金。
        """
        require_integer(
            depth,
            "depth",
            minimum=0,
            maximum=MAX_LEVELS,
        )

        root = self._require_affiliate(code)

        summary = {
            level: {
                "level": level,
                "count": 0,
                "commission_cents": 0,
            }
            for level in range(1, depth + 1)
        }

        seen: set[str] = set()

        def build_node(
            affiliate: sqlite3.Row,
            relative_depth: int,
        ) -> dict[str, Any]:
            affiliate_id = affiliate["id"]

            if affiliate_id in seen:
                raise AffiliateError(
                    "cycle",
                    "分销树查询发现环",
                )

            if relative_depth >= MAX_TRAVERSAL:
                raise AffiliateError(
                    "tree_too_deep",
                    "分销树超过遍历安全上限",
                )

            seen.add(affiliate_id)
            balance = self._balance(affiliate_id)

            node = {
                "id": affiliate_id,
                "code": affiliate["code"],
                "name": affiliate["name"],
                "level": relative_depth,
                "absolute_level": affiliate["level"],
                "is_active": bool(affiliate["is_active"]),
                "commission_cents": balance["total"],
                "children": [],
            }

            if relative_depth > 0:
                summary[relative_depth]["count"] += 1
                summary[relative_depth]["commission_cents"] += (
                    balance["total"]
                )

            if relative_depth < depth:
                children = self._conn.execute(
                    """
                    SELECT *
                    FROM affiliates
                    WHERE parent_id = ?
                    ORDER BY code ASC
                    """,
                    (affiliate_id,),
                ).fetchall()

                for child in children:
                    node["children"].append(
                        build_node(child, relative_depth + 1)
                    )

            return node

        tree = build_node(root, 0)

        return {
            "root": tree,
            "depth": depth,
            "levels": list(summary.values()),
            "total_descendants": len(seen) - 1,
        }

    @read_transaction
    def report_overview(self) -> dict[str, Any]:
        affiliate_stats = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_affiliates,
                COALESCE(SUM(is_active), 0) AS active_affiliates
            FROM affiliates
            """
        ).fetchone()

        conversion_stats = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_orders,
                COALESCE(SUM(
                    CASE WHEN status = 'active' THEN 1 ELSE 0 END
                ), 0) AS active_orders,
                COALESCE(SUM(
                    CASE WHEN status = 'void' THEN 1 ELSE 0 END
                ), 0) AS void_orders,
                COALESCE(SUM(
                    CASE WHEN status = 'active'
                         THEN amount_cents ELSE 0 END
                ), 0) AS total_sales_cents,
                COALESCE(SUM(suspicious_ip), 0) AS suspicious_orders
            FROM conversions
            """
        ).fetchone()

        commission_stats = self._conn.execute(
            """
            SELECT
                COALESCE(SUM(
                    CASE WHEN status <> 'void'
                         THEN effective_cents ELSE 0 END
                ), 0) AS total_commission_cents,
                COALESCE(SUM(
                    CASE WHEN status = 'pending' OR blocked
                         THEN effective_cents - paid_cents - reserved_cents ELSE 0 END
                ), 0) AS unreleased_cents,
                COALESCE(SUM(
                    CASE WHEN status = 'available' AND NOT blocked
                         THEN effective_cents - paid_cents - reserved_cents
                         ELSE 0 END
                ), 0) AS available_cents,
                COALESCE(SUM(reserved_cents), 0) AS frozen_cents,
                COALESCE(SUM(paid_cents), 0) AS paid_cents,
                COALESCE(SUM(
                    CASE WHEN status = 'void'
                         THEN amount_cents ELSE 0 END
                ), 0) AS void_commission_cents
            FROM commission_funds
            """
        ).fetchone()

        payout_stats = self._conn.execute(
            """
            SELECT
                COALESCE(SUM(
                    CASE WHEN status = 'requested'
                         THEN amount_cents ELSE 0 END
                ), 0) AS requested_payout_cents,
                COALESCE(SUM(
                    CASE WHEN status = 'approved'
                         THEN amount_cents ELSE 0 END
                ), 0) AS approved_payout_cents,
                COALESCE(SUM(
                    CASE WHEN status = 'paid'
                         THEN amount_cents ELSE 0 END
                ), 0) AS settled_payout_cents
            FROM payouts
            """
        ).fetchone()

        top_rows = self._conn.execute(
            """
            SELECT
                a.id,
                a.code,
                a.name,
                a.is_active,
                COUNT(DISTINCT c.conversion_id) AS order_count,
                COALESCE(SUM(c.effective_cents), 0)
                    AS total_commission_cents
            FROM affiliates AS a
            LEFT JOIN commission_funds AS c
                ON c.affiliate_id = a.id
               AND c.status <> 'void'
            GROUP BY a.id, a.code, a.name, a.is_active
            ORDER BY total_commission_cents DESC, a.code ASC
            LIMIT ?
            """,
            (10,),
        ).fetchall()

        result = {
            **dict(affiliate_stats),
            **dict(conversion_stats),
            **dict(commission_stats),
            **dict(payout_stats),
            "currency": "CNY",
            "top10": [dict(row) for row in top_rows],
        }

        result["outstanding_cents"] = (
            result["total_commission_cents"] - result["paid_cents"]
        )

        result["pending_payment_cents"] = (
            result["requested_payout_cents"]
            + result["approved_payout_cents"]
        )

        if result["pending_payment_cents"] != result["frozen_cents"]:
            raise AffiliateError(
                "ledger_inconsistent",
                "提现申请金额与冻结佣金金额不一致",
            )

        if result["settled_payout_cents"] != result["paid_cents"]:
            raise AffiliateError(
                "ledger_inconsistent",
                "已支付提现金额与佣金支付金额不一致",
            )

        if result["outstanding_cents"] != (
            result["unreleased_cents"]
            + result["available_cents"]
            + result["frozen_cents"]
        ):
            raise AffiliateError(
                "ledger_inconsistent",
                "全局佣金余额不满足资金守恒",
            )

        return result


# ============================================================================
# 自测
# ============================================================================

def _test_equal(
    actual: Any,
    expected: Any,
    description: str = "",
) -> None:
    # 不使用 assert，避免 python -O 跳过资金规则测试。
    if actual != expected:
        raise AssertionError(
            f"{description}：期望 {expected!r}，实际 {actual!r}"
        )


def _test_true(
    condition: bool,
    description: str,
) -> None:
    if not condition:
        raise AssertionError(description)


def _expect_error(
    expected_code: str,
    callback: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> AffiliateError:
    try:
        callback(*args, **kwargs)
    except AffiliateError as exc:
        if exc.code != expected_code:
            raise AssertionError(
                f"期望错误码 {expected_code!r}，实际为 {exc.code!r}"
            ) from exc
        return exc

    raise AssertionError(
        f"期望抛出错误 {expected_code!r}，但操作成功"
    )


def _make_test_chain(engine: AffiliateEngine) -> None:
    engine.create_affiliate(
        "alice",
        "爱丽丝",
        user_id="u_alice",
    )
    engine.create_affiliate(
        "bob",
        "鲍勃",
        user_id="u_bob",
        parent_code="alice",
    )
    engine.create_affiliate(
        "carol",
        "卡萝尔",
        user_id="u_carol",
        parent_code="bob",
    )
    engine.create_affiliate(
        "dave",
        "戴夫",
        user_id="u_dave",
        parent_code="carol",
    )


def _test_create_chain(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    expected = [
        ("alice", None, 0),
        ("bob", "alice", 1),
        ("carol", "bob", 2),
        ("dave", "carol", 3),
    ]

    for code, parent_code, level in expected:
        affiliate = engine.get_affiliate(code)
        _test_true(affiliate is not None, f"{code} 创建失败")

        if affiliate is None:
            raise AssertionError("分销员不存在")

        _test_equal(affiliate["level"], level, f"{code} 层级")

        if parent_code is None:
            _test_equal(affiliate["parent_id"], None, "根节点上级")
        else:
            parent = engine.get_affiliate(parent_code)

            if parent is None:
                raise AssertionError("上级分销员不存在")

            _test_equal(
                affiliate["parent_id"],
                parent["id"],
                f"{code} 上级",
            )

    referrer = engine.get_referrer("u_dave")

    if referrer is None:
        raise AssertionError("dave 未自动绑定推荐人")

    _test_equal(referrer["code"], "carol", "dave 推荐人")
    _test_equal(len(engine.list_affiliates()), 4, "分销员总数")


def _test_conversion(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    result = engine.record_conversion(
        "O001",
        "u_dave",
        9900,
        product_id="ebook_001",
    )

    _test_equal(
        result["conversion"]["amount_cents"],
        9900,
        "订单金额",
    )
    _test_equal(
        result["conversion"]["product_id"],
        "ebook_001",
        "商品编号",
    )
    _test_equal(len(result["commissions"]), 3, "三级佣金条数")

    overview = engine.report_overview()
    _test_equal(overview["total_orders"], 1, "订单数")
    _test_equal(overview["total_sales_cents"], 9900, "销售额")


def _test_commission_levels(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)
    result = engine.record_conversion("O001", "u_dave", 9900)

    expected = [
        {
            "level": 1,
            "affiliate_code": "carol",
            "amount_cents": 2970,
            "rate_bps": 3000,
        },
        {
            "level": 2,
            "affiliate_code": "bob",
            "amount_cents": 990,
            "rate_bps": 1000,
        },
        {
            "level": 3,
            "affiliate_code": "alice",
            "amount_cents": 495,
            "rate_bps": 500,
        },
    ]

    _test_equal(result["commissions"], expected, "各级佣金")

    _test_equal(
        engine.get_balance("carol")["pending"],
        2970,
        "carol 待结算佣金",
    )
    _test_equal(
        engine.get_balance("bob")["pending"],
        990,
        "bob 待结算佣金",
    )
    _test_equal(
        engine.get_balance("alice")["pending"],
        495,
        "alice 待结算佣金",
    )


def _test_commission_total(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)
    result = engine.record_conversion("O001", "u_dave", 9900)

    total = sum(
        item["amount_cents"]
        for item in result["commissions"]
    )

    _test_equal(total, 4455, "佣金总额")
    _test_equal(total, commission_of(9900, 4500), "合计费率 45%")
    _test_equal(
        engine.report_overview()["total_commission_cents"],
        4455,
        "台账佣金总额",
    )


def _test_idempotency(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    first = engine.record_conversion("O001", "u_dave", 9900)

    for _ in range(10):
        replay = engine.record_conversion(
            "O001",
            "u_dave",
            9900,
        )
        _test_equal(replay, first, "幂等结果")

    # 首次成功后，即使重试参数不一致，也不能产生第二组佣金。
    replay = engine.record_conversion("O001", "other_buyer", 20000)
    _test_equal(replay, first, "同订单号必须返回首次快照")

    _test_equal(len(engine.list_commissions()), 3, "佣金不能重复")
    _test_equal(engine.report_overview()["total_orders"], 1, "订单唯一")
    _test_equal(
        engine.report_overview()["total_commission_cents"],
        4455,
        "幂等佣金总额",
    )

    engine.release_commissions("O001")
    replay = engine.record_conversion("O001", "u_dave", 9900)
    _test_equal(replay, first, "释放佣金后的幂等快照")


def _test_self_referral(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    ok, reason, original = engine.bind_referral(
        "u_alice",
        "alice",
    )

    _test_equal(ok, False, "禁止自荐")
    _test_equal(reason, "self_referral", "自荐错误码")
    _test_equal(original, None, "自荐不会产生绑定")

    result = engine.record_conversion(
        "SELF001",
        "u_alice",
        9900,
    )

    _test_equal(result["commissions"], [], "alice 自购不返佣")
    _test_equal(engine.get_balance("alice")["total"], 0, "自购余额")

    # 已存在上级的分销员自购，只给其真实上级返佣。
    bob_order = engine.record_conversion(
        "SELF002",
        "u_bob",
        9900,
    )

    _test_equal(len(bob_order["commissions"]), 1, "bob 自购上级佣金")
    _test_equal(
        bob_order["commissions"][0]["affiliate_code"],
        "alice",
        "bob 不给自己返佣",
    )


def _test_cycle(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    _expect_error(
        "cycle",
        engine.set_parent,
        "alice",
        "dave",
    )

    result = engine.bind_referral("u_alice", "dave")

    _test_equal(result[0], False, "禁止成环绑定")
    _test_equal(result[1], "cycle", "成环错误码")

    alice = engine.get_affiliate("alice")

    if alice is None:
        raise AssertionError("alice 不存在")

    _test_equal(alice["parent_id"], None, "成环操作必须回滚")
    _test_equal(engine.get_referrer("u_alice"), None, "拒绝后无绑定")


def _test_duplicate_binding(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    first = engine.bind_referral("buyer_001", "alice")
    second = engine.bind_referral("buyer_001", "bob")

    _test_equal(first[0], True, "首次绑定")
    _test_equal(second[0], False, "重复绑定拒绝")
    _test_equal(second[1], "already_referred", "重复绑定原因")

    if second[2] is None:
        raise AssertionError("重复绑定没有返回原推荐人")

    _test_equal(second[2]["code"], "alice", "原推荐人不变")

    result = engine.record_conversion(
        "BIND001",
        "buyer_001",
        10000,
    )

    _test_equal(
        result["commissions"][0]["affiliate_code"],
        "alice",
        "订单归属原推荐人",
    )


def _test_integer_precision(engine: AffiliateEngine) -> None:
    cases = [
        (1, 3000, 0),
        (1, 5000, 1),
        (3, 5000, 2),
        (5, 1000, 1),
        (15, 1000, 2),
        (-1, 5000, -1),
        (-3, 5000, -2),
        (-1, 3000, 0),
        (9900, 3000, 2970),
        (9900, 1000, 990),
        (9900, 500, 495),
        (0, 3000, 0),
        (10000000000000001, 3000, 3000000000000000),
    ]

    for amount, rate, expected in cases:
        actual = commission_of(amount, rate)
        _test_equal(actual, expected, f"{amount} 分 × {rate} bps")
        _test_equal(type(actual), int, "佣金必须为整数")

    _expect_error(
        "invalid_integer",
        commission_of,
        True,
        3000,
    )

    _make_test_chain(engine)
    result = engine.record_conversion("TINY001", "u_dave", 1)

    _test_equal(
        result["commissions"],
        [],
        "1 分订单不应产生超过 50% 的佣金",
    )


def _test_excessive_rates(engine: AffiliateEngine) -> None:
    _expect_error(
        "rate_too_high",
        AffiliateEngine,
        ":memory:",
        {1: 3000, 2: 1500, 3: 501},
    )

    _expect_error(
        "rate_too_high",
        AffiliateEngine,
        ":memory:",
        {1: 5001},
    )

    _expect_error(
        "invalid_rate",
        AffiliateEngine,
        ":memory:",
        {1: -1},
    )

    _expect_error(
        "invalid_rate",
        AffiliateEngine,
        ":memory:",
        {4: 100},
    )

    with AffiliateEngine(
        ":memory:",
        {1: 3000, 2: 1500, 3: 500},
    ) as valid:
        _test_equal(
            sum(valid.rates_bps.values()),
            5000,
            "恰好 50% 时允许启动",
        )


def _test_void(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    original = engine.record_conversion("V001", "u_dave", 9900)
    engine.release_commissions("V001")

    result = engine.void_conversion("V001", "用户退款")

    _test_equal(result["voided_count"], 3, "撤销条数")
    _test_equal(result["voided_cents"], 4455, "撤销金额")

    for code in ("alice", "bob", "carol"):
        _test_equal(
            engine.get_balance(code),
            {
                "pending": 0,
                "available": 0,
                "paid": 0,
                "total": 0,
            },
            f"{code} 退款后余额归零",
        )

    _test_equal(
        engine.void_conversion("V001", "重复退款")["already_void"],
        True,
        "退款幂等",
    )

    replay = engine.record_conversion("V001", "u_dave", 9900)
    _test_equal(replay, original, "退款后重放原始快照")
    _test_equal(
        engine.get_conversion("V001")["conversion"]["status"],
        "void",
        "退款订单不能被重放恢复",
    )

    engine.record_conversion("V002", "u_dave", 9900)
    engine.release_commissions("V002")

    payout = engine.request_payout("carol", 2970)
    engine.approve_payout(payout["id"])
    engine.mark_payout_paid(payout["id"], "PAYMENT_V002")

    _expect_error(
        "commission_already_paid",
        engine.void_conversion,
        "V002",
        "已打款后退款",
    )

    _test_equal(
        engine.get_balance("carol")["paid"],
        2970,
        "已支付金额必须保留",
    )

    _test_equal(
        engine.get_balance("bob")["available"],
        990,
        "撤销失败不能部分撤销其他佣金",
    )


def _test_payout(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)
    engine.record_conversion("P001", "u_dave", 9900)

    _expect_error(
        "insufficient_balance",
        engine.request_payout,
        "carol",
        1000,
    )

    engine.release_commissions("P001")

    _expect_error(
        "below_min_payout",
        engine.request_payout,
        "carol",
        999,
    )

    _expect_error(
        "insufficient_balance",
        engine.request_payout,
        "carol",
        3000,
    )

    first = engine.request_payout("carol", 1000, "第一次提现")
    _test_equal(first["status"], "requested", "创建提现")

    details = engine.get_balance_details("carol")
    _test_equal(details["available"], 1970, "提现冻结后可用余额")
    _test_equal(details["frozen"], 1000, "冻结金额")

    approved = engine.approve_payout(first["id"])
    _test_equal(approved["status"], "approved", "审核通过")

    rejected = engine.reject_payout(first["id"], "收款信息错误")
    _test_equal(rejected["status"], "rejected", "审核后拒绝")
    _test_equal(
        engine.get_balance("carol")["available"],
        2970,
        "拒绝后余额恢复",
    )

    _expect_error(
        "invalid_payout_status",
        engine.approve_payout,
        first["id"],
    )

    second = engine.request_payout("carol", 1500)
    engine.approve_payout(second["id"])

    paid = engine.mark_payout_paid(second["id"], "PAYMENT_P001")

    _test_equal(paid["status"], "paid", "实际支付成功")
    _test_equal(
        engine.get_balance("carol"),
        {
            "pending": 0,
            "available": 1470,
            "paid": 1500,
            "total": 2970,
        },
        "部分提现后资金守恒",
    )

    replay = engine.mark_payout_paid(second["id"], "PAYMENT_P001")
    _test_equal(replay, paid, "支付结果重复通知幂等")

    _expect_error(
        "invalid_payout_status",
        engine.reject_payout,
        second["id"],
        "不能拒绝已支付提现",
    )

    _expect_error(
        "commission_already_paid",
        engine.void_conversion,
        "P001",
        "部分支付后禁止撤销",
    )

    third = engine.request_payout("carol", 1470)
    engine.approve_payout(third["id"])

    _expect_error(
        "duplicate_payment_ref",
        engine.mark_payout_paid,
        third["id"],
        "PAYMENT_P001",
    )

    engine.mark_payout_paid(third["id"], "PAYMENT_P002")

    _test_equal(
        engine.get_balance("carol")["paid"],
        2970,
        "剩余佣金完成提现",
    )

    _test_equal(
        engine.get_conversion("P001")["commissions"][0]["status"],
        "paid",
        "全部支付后佣金状态",
    )


def _test_tree(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)
    engine.record_conversion("TREE001", "u_dave", 9900)

    result = engine.report_tree("alice", depth=3)

    _test_equal(result["depth"], 3, "查询深度")
    _test_equal(result["total_descendants"], 3, "下级总人数")
    _test_equal(
        [item["count"] for item in result["levels"]],
        [1, 1, 1],
        "各层人数",
    )

    root = result["root"]

    _test_equal(root["code"], "alice", "树根")
    _test_equal(root["children"][0]["code"], "bob", "一级下级")
    _test_equal(
        root["children"][0]["children"][0]["code"],
        "carol",
        "二级下级",
    )
    _test_equal(
        root["children"][0]["children"][0]["children"][0]["code"],
        "dave",
        "三级下级",
    )

    _test_equal(
        [item["commission_cents"] for item in result["levels"]],
        [990, 2970, 0],
        "各层分销员自身累计佣金",
    )

    short_tree = engine.report_tree("alice", depth=1)
    _test_equal(short_tree["total_descendants"], 1, "限制树深度")


def _test_concurrent_conversion(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    workers = 12
    barrier = threading.Barrier(workers)

    # 每个线程使用独立数据库连接，测试 SQLite 的真实写竞争，
    # 而不只是测试同一个 Python 对象内部的互斥锁。
    connections = [
        AffiliateEngine(engine.db_path)
        for _ in range(workers)
    ]

    def worker(index: int) -> dict[str, Any]:
        barrier.wait(timeout=30)
        return connections[index].record_conversion(
            "CONCURRENT001",
            "u_dave",
            9900,
            product_id="ebook_concurrent",
        )

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(worker, index)
                for index in range(workers)
            ]

            results = [
                future.result(timeout=60)
                for future in futures
            ]
    finally:
        for connection in connections:
            connection.close()

    for result in results:
        _test_equal(result, results[0], "并发幂等结果")

    _test_equal(
        len(engine.list_commissions()),
        3,
        "并发只能产生一组佣金",
    )

    overview = engine.report_overview()

    _test_equal(overview["total_orders"], 1, "并发订单唯一")
    _test_equal(
        overview["total_commission_cents"],
        4455,
        "并发总佣金",
    )

    logs = engine.list_audit_log(entity="commission")

    _test_equal(
        len([row for row in logs if row["action"] == "create"]),
        3,
        "并发佣金审计不重复",
    )


def _test_suspicious_ip(engine: AffiliateEngine) -> None:
    engine.create_affiliate("alice", "爱丽丝", user_id="u_alice")

    ip = "192.0.2.88"
    event_time = "2025-06-01 12:00:00"

    for index in range(1, 22):
        buyer_id = f"ip_buyer_{index}"
        engine.bind_referral(buyer_id, "alice")

        result = engine.record_conversion(
            f"IP{index:03d}",
            buyer_id,
            1000,
            occurred_at=event_time,
            ip=ip,
        )

        _test_equal(
            result["conversion"]["suspicious_ip"],
            index > 20,
            f"同 IP 第 {index} 个不同买家的检测",
        )

        _test_equal(
            len(result["commissions"]),
            1,
            "可疑 IP 仅标记，不阻断",
        )

    out_of_window = engine.record_conversion(
        "IP_NEXT_DAY",
        "another_buyer",
        1000,
        occurred_at="2025-06-02 12:00:01",
        ip=ip,
    )

    _test_equal(
        out_of_window["conversion"]["suspicious_ip"],
        False,
        "超过 24 小时后重新统计",
    )

    _test_equal(
        engine.report_overview()["suspicious_orders"],
        1,
        "可疑订单统计",
    )


def _test_inactive(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)
    engine.set_active("bob", False)

    result = engine.record_conversion(
        "INACTIVE001",
        "u_dave",
        9900,
    )

    actual = [
        (
            item["level"],
            item["affiliate_code"],
            item["amount_cents"],
        )
        for item in result["commissions"]
    ]

    _test_equal(
        actual,
        [(1, "carol", 2970), (3, "alice", 495)],
        "停用分销员不发佣金且不越级",
    )

    rejected = engine.bind_referral("new_buyer", "bob")

    _test_equal(
        rejected,
        (False, "invalid_code", None),
        "停用推广码禁止绑定",
    )

    engine.set_active("bob", True)

    next_result = engine.record_conversion(
        "INACTIVE002",
        "u_dave",
        9900,
    )

    _test_equal(
        len(next_result["commissions"]),
        3,
        "重新启用后正常返佣",
    )


def _test_tree_depth(engine: AffiliateEngine) -> None:
    engine.create_affiliate("node0", "根节点", user_id="depth_user_0")

    for level in range(1, MAX_TREE_DEPTH + 1):
        result = engine.create_affiliate(
            f"node{level}",
            f"节点{level}",
            user_id=f"depth_user_{level}",
            parent_code=f"node{level - 1}",
        )

        _test_equal(result["level"], level, "深度计算")

    _expect_error(
        "tree_too_deep",
        engine.create_affiliate,
        "too_deep",
        "超过深度",
        "too_deep_user",
        f"node{MAX_TREE_DEPTH}",
    )

    _test_equal(
        engine.get_affiliate("too_deep"),
        None,
        "超过深度不能插入节点",
    )

    binding = engine.bind_referral(
        "too_deep_buyer",
        f"node{MAX_TREE_DEPTH}",
    )

    _test_equal(binding[1], "tree_too_deep", "绑定深度限制")

    result = engine.record_conversion(
        "DEPTH001",
        f"depth_user_{MAX_TREE_DEPTH}",
        10000,
    )

    _test_equal(
        len(result["commissions"]),
        3,
        "深树仍然只发三级佣金",
    )


def _test_unreferred(engine: AffiliateEngine) -> None:
    result = engine.record_conversion(
        "NOREF001",
        "ordinary_buyer",
        9900,
    )

    _test_equal(result["commissions"], [], "无推荐人不发佣金")
    _test_equal(engine.report_overview()["total_orders"], 1, "订单保留")

    _test_equal(
        engine.bind_referral("ordinary_buyer", "missing_code"),
        (False, "invalid_code", None),
        "无效推广码",
    )

    engine.create_affiliate("alice", "爱丽丝")

    engine.bind_referral("ordinary_buyer", "alice")

    replay = engine.record_conversion(
        "NOREF001",
        "ordinary_buyer",
        9900,
    )

    _test_equal(
        replay["commissions"],
        [],
        "事后绑定不追溯发放历史订单佣金",
    )


def _test_rounding_cap(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    for amount in range(1, 201):
        result = engine.record_conversion(
            f"ROUND{amount:03d}",
            "u_dave",
            amount,
        )

        total = sum(
            item["amount_cents"]
            for item in result["commissions"]
        )

        _test_true(
            total * BPS_DENOMINATOR <= amount * MAX_COMMISSION_BPS,
            f"{amount} 分订单的佣金超过 50%",
        )

    with AffiliateEngine(
        ":memory:",
        {1: 2500, 2: 2500, 3: 0},
    ) as custom:
        _make_test_chain(custom)

        result = custom.record_conversion(
            "CAP001",
            "u_dave",
            2,
        )

        _test_equal(
            sum(item["amount_cents"] for item in result["commissions"]),
            1,
            "各级独立舍入后仍应执行总金额上限",
        )


def _test_pending_refund(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    engine.record_conversion("REFUND001", "u_dave", 9900)
    engine.release_commissions("REFUND001")

    payout = engine.request_payout("carol", 2000)

    result = engine.void_conversion("REFUND001", "用户退款")

    _test_equal(
        result["rejected_payout_ids"],
        [payout["id"]],
        "退款自动拒绝未审核提现",
    )

    _test_equal(
        engine.get_payout(payout["id"])["status"],
        "rejected",
        "关联提现已拒绝",
    )

    _test_equal(
        engine.get_balance_details("carol")["frozen"],
        0,
        "退款后冻结余额归零",
    )

    engine.record_conversion("REFUND002", "u_dave", 9900)
    engine.release_commissions("REFUND002")

    second = engine.request_payout("carol", 2000)
    engine.approve_payout(second["id"])

    _expect_error(
        "payout_in_progress",
        engine.void_conversion,
        "REFUND002",
        "审核中的订单退款",
    )

    engine.reject_payout(second["id"], "确认渠道尚未转账")
    engine.void_conversion("REFUND002", "退款成功")

    _test_equal(
        engine.get_balance("carol")["total"],
        0,
        "拒绝审核通过的提现后可撤销佣金",
    )


def _test_concurrent_payout(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)
    engine.record_conversion("CP001", "u_dave", 9900)
    engine.release_commissions("CP001")

    workers = 8
    barrier = threading.Barrier(workers)

    connections = [
        AffiliateEngine(engine.db_path)
        for _ in range(workers)
    ]

    def worker(index: int) -> str:
        barrier.wait(timeout=30)

        try:
            connections[index].request_payout("carol", 2000)
            return "success"
        except AffiliateError as exc:
            if exc.code != "insufficient_balance":
                raise
            return exc.code

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(worker, index)
                for index in range(workers)
            ]

            results = [
                future.result(timeout=60)
                for future in futures
            ]
    finally:
        for connection in connections:
            connection.close()

    _test_equal(results.count("success"), 1, "并发提现只有一笔成功")
    _test_equal(
        results.count("insufficient_balance"),
        workers - 1,
        "并发提现不能透支",
    )

    details = engine.get_balance_details("carol")

    _test_equal(details["available"], 970, "并发提现剩余余额")
    _test_equal(details["frozen"], 2000, "并发提现冻结余额")
    _test_equal(len(engine.list_payouts()), 1, "提现记录唯一")


def _test_referral_inheritance(engine: AffiliateEngine) -> None:
    engine.create_affiliate("alice", "爱丽丝", user_id="u_alice")
    engine.create_affiliate("bob", "鲍勃", user_id="u_bob")

    engine.bind_referral("u_carol", "alice")

    _expect_error(
        "already_referred",
        engine.create_affiliate,
        "carol",
        "卡萝尔",
        "u_carol",
        "bob",
    )

    carol = engine.create_affiliate(
        "carol",
        "卡萝尔",
        user_id="u_carol",
    )

    alice = engine.get_affiliate("alice")

    if alice is None:
        raise AssertionError("alice 不存在")

    _test_equal(
        carol["parent_id"],
        alice["id"],
        "买家注册分销员时继承已有推荐关系",
    )

    engine.create_affiliate(
        "dave",
        "戴夫",
        user_id="u_dave",
        parent_code="bob",
    )

    engine.set_parent("bob", "carol")

    bob = engine.get_affiliate("bob")
    dave = engine.get_affiliate("dave")

    if bob is None or dave is None:
        raise AssertionError("子树节点不存在")

    _test_equal(bob["level"], 2, "顶层节点挂接后层级")
    _test_equal(dave["level"], 3, "顶层节点挂接后子树层级同步")


def _test_audit_and_reports(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    engine.record_conversion("AUDIT001", "u_dave", 9900)
    engine.release_commissions("AUDIT001")

    payout = engine.request_payout("carol", 1500)
    engine.approve_payout(payout["id"])
    engine.mark_payout_paid(payout["id"], "AUDIT_PAYMENT_001")

    commission_logs = engine.list_audit_log(
        entity="commission",
        limit=1000,
    )

    actions = [item["action"] for item in commission_logs]

    _test_equal(actions.count("create"), 3, "佣金创建审计")
    _test_equal(actions.count("release"), 3, "佣金释放审计")
    _test_equal(actions.count("reserve"), 1, "佣金冻结审计")
    _test_equal(actions.count("pay"), 1, "佣金支付审计")

    payout_logs = engine.list_audit_log(
        entity="payout",
        entity_id=payout["id"],
    )

    _test_equal(
        [item["action"] for item in reversed(payout_logs)],
        ["create", "approve", "pay"],
        "提现审计状态流转",
    )

    report = engine.report_affiliate("carol")

    _test_equal(report["child_count"], 1, "个人报表下级数")
    _test_equal(report["order_count"], 1, "个人报表订单数")
    _test_equal(
        report["commissions_by_level"][0]["amount_cents"],
        2970,
        "个人报表一级佣金",
    )

    overview = engine.report_overview()

    _test_equal(overview["total_affiliates"], 4, "总分销员")
    _test_equal(overview["total_orders"], 1, "总订单")
    _test_equal(overview["total_commission_cents"], 4455, "总佣金")
    _test_equal(overview["paid_cents"], 1500, "已支付金额")
    _test_equal(overview["outstanding_cents"], 2955, "未支付金额")
    _test_equal(overview["top10"][0]["code"], "carol", "排行榜")


def _test_invalid_amounts(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    for amount in (0, -1, True, "9900", SQLITE_MAX_INTEGER + 1):
        _expect_error(
            "invalid_amount",
            engine.record_conversion,
            "INVALID001",
            "u_dave",
            amount,
        )

    _test_equal(
        engine.report_overview()["total_orders"],
        0,
        "非法金额不能产生订单",
    )

    _expect_error(
        "invalid_time",
        engine.record_conversion,
        "TIME001",
        "u_dave",
        9900,
        "",
        "2025-02-30 12:00:00",
    )

    _expect_error(
        "invalid_ip",
        engine.record_conversion,
        "IP_INVALID001",
        "u_dave",
        9900,
        "",
        None,
        "not-an-ip",
    )

    _test_equal(
        engine.report_overview()["total_orders"],
        0,
        "非法输入必须回滚",
    )


def _test_multi_commission_payout(engine: AffiliateEngine) -> None:
    _make_test_chain(engine)

    for index in range(3):
        order_ref = f"MULTI{index}"
        engine.record_conversion(order_ref, "u_dave", 5000)
        engine.release_commissions(order_ref)

    _test_equal(
        engine.get_balance("carol")["available"],
        4500,
        "三笔佣金累计可用余额",
    )

    first = engine.request_payout("carol", 2500)
    second = engine.request_payout("carol", 1500)

    first_details = engine.get_payout(first["id"])

    _test_equal(
        sum(
            item["allocated_cents"]
            for item in first_details["allocations"]
        ),
        2500,
        "跨佣金资金分配总额",
    )

    engine.reject_payout(first["id"], "取消第一笔提现")

    details = engine.get_balance_details("carol")

    _test_equal(details["available"], 3000, "仅释放第一笔提现")
    _test_equal(details["frozen"], 1500, "第二笔提现继续冻结")

    engine.approve_payout(second["id"])
    engine.mark_payout_paid(second["id"], "MULTI_PAYMENT_001")

    _test_equal(
        engine.get_balance("carol"),
        {
            "pending": 0,
            "available": 3000,
            "paid": 1500,
            "total": 4500,
        },
        "跨佣金部分提现资金守恒",
    )


def run_selftest() -> int:
    """
    使用独立临时数据库执行每个场景。

    不接触 --db 指定的生产数据库，不依赖网络或外部服务。
    """
    tests: list[tuple[str, Callable[[AffiliateEngine], None]]] = [
        ("创建三级链路 alice→bob→carol→dave", _test_create_chain),
        ("dave 下单 9900 分", _test_conversion),
        ("三级佣金分别为 2970、990、495 分", _test_commission_levels),
        ("合计佣金 4455 分，费率 45%", _test_commission_total),
        ("订单幂等重放不重复发佣金", _test_idempotency),
        ("禁止自荐，自购只给真实上级返佣", _test_self_referral),
        ("防环：拒绝 alice 挂接到 dave", _test_cycle),
        ("重复绑定拒绝且保留原推荐人", _test_duplicate_binding),
        ("整数精度与正负半分舍入", _test_integer_precision),
        ("超额费率启动校验", _test_excessive_rates),
        ("退款余额归零，已支付佣金禁止撤销", _test_void),
        ("提现最低额、余额、审核、拒绝与部分支付", _test_payout),
        ("三级树结构、人数和佣金统计", _test_tree),
        ("多线程多连接订单幂等安全", _test_concurrent_conversion),
        ("同 IP 24 小时超过 20 个买家仅标记不阻断", _test_suspicious_ip),
        ("停用分销员不发佣金且不越级", _test_inactive),
        ("推荐树最大深度及最多三级返佣", _test_tree_depth),
        ("无推荐人订单不发佣金且不追溯返佣", _test_unreferred),
        ("小额订单独立舍入后的 50% 硬上限", _test_rounding_cap),
        ("退款处理未审核提现与已审核提现", _test_pending_refund),
        ("并发提现不能透支可用余额", _test_concurrent_payout),
        ("注册继承推荐关系及子树层级同步", _test_referral_inheritance),
        ("审计日志与全局、个人资金报表", _test_audit_and_reports),
        ("非法金额、时间、IP 与事务回滚", _test_invalid_amounts),
        ("跨多笔佣金提现与冻结分配守恒", _test_multi_commission_payout),
    ]

    passed = 0
    failed = 0

    with tempfile.TemporaryDirectory(
        prefix="ebook_affiliate_selftest_"
    ) as temp_dir:
        for index, (name, test) in enumerate(tests, start=1):
            db_path = os.path.join(temp_dir, f"case_{index:03d}.db")

            try:
                with AffiliateEngine(db_path) as engine:
                    test(engine)

                passed += 1
                print(f"[PASS] {index:02d}. {name}")

            except Exception as exc:
                failed += 1
                print(
                    f"[FAIL] {index:02d}. {name} "
                    f"| {type(exc).__name__}: {exc}"
                )

    print("-" * 72)
    print(
        f"总数：{len(tests)}，"
        f"PASS：{passed}，"
        f"FAIL：{failed}"
    )

    return 0 if failed == 0 else 1


# ============================================================================
# CLI
# ============================================================================

def parse_rates_argument(value: str) -> dict[int, int]:
    """
    支持：
        --rates 3000,1000,500
        --rates '{"1":3000,"2":1000,"3":500}'
    """
    value = value.strip()

    if not value:
        raise AffiliateError(
            "invalid_rate",
            "费率配置不能为空",
        )

    if value.startswith("{"):
        def reject_non_integer_number(token: str) -> Any:
            raise ValueError(f"不允许非整数数值：{token}")

        try:
            raw = json.loads(
                value,
                parse_float=reject_non_integer_number,
                parse_constant=reject_non_integer_number,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            raise AffiliateError(
                "invalid_rate",
                "费率 JSON 格式错误，费率必须为整数",
            ) from exc

        if not isinstance(raw, dict):
            raise AffiliateError(
                "invalid_rate",
                "费率必须是 JSON 对象",
            )

        rates: dict[int, int] = {}

        for key, rate in raw.items():
            if key not in {"1", "2", "3"}:
                raise AffiliateError(
                    "invalid_rate",
                    "费率层级必须为 1、2、3",
                )

            rates[int(key)] = rate

        return validate_rates(rates)

    parts = [part.strip() for part in value.split(",")]

    if len(parts) != MAX_LEVELS:
        raise AffiliateError(
            "invalid_rate",
            "费率必须包含三个逗号分隔的整数，例如 3000,1000,500",
        )

    try:
        rates = {
            index: int(part)
            for index, part in enumerate(parts, start=1)
        }
    except ValueError as exc:
        raise AffiliateError(
            "invalid_rate",
            "费率必须是整数基点",
        ) from exc

    return validate_rates(rates)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ebook_affiliate.py",
        description="电子书三级分销、佣金与结算台账",
    )

    parser.add_argument(
        "--db",
        default="aff.db",
        help="SQLite 数据库路径，默认 aff.db",
    )
    parser.add_argument(
        "--rates",
        default=None,
        help="三级佣金基点，例如 3000,1000,500",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="使用临时库运行全部自测",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        title="命令",
    )

    subparsers.add_parser(
        "init",
        help="初始化数据库并验证配置",
    )

    subparsers.add_parser(
        "selftest",
        help="运行内置自测",
    )

    create = subparsers.add_parser(
        "create",
        help="创建分销员",
    )
    create.add_argument("--code", required=True)
    create.add_argument("--name", default="")
    create.add_argument("--user-id", "--user", dest="user_id", default="")
    create.add_argument("--parent", default=None)

    get = subparsers.add_parser(
        "get",
        help="查询分销员",
    )
    get.add_argument("--code", required=True)

    active = subparsers.add_parser(
        "active",
        help="启用或停用分销员",
    )
    active.add_argument("--code", required=True)
    active.add_argument(
        "--value",
        required=True,
        choices=["0", "1", "true", "false"],
    )

    set_parent = subparsers.add_parser(
        "set-parent",
        help="首次设置分销员上级",
    )
    set_parent.add_argument("--code", required=True)
    set_parent.add_argument("--parent", required=True)

    affiliates = subparsers.add_parser(
        "list",
        help="列出分销员",
    )
    affiliates.add_argument("--limit", type=int, default=100)

    bind = subparsers.add_parser(
        "bind",
        help="绑定买家推荐关系",
    )
    bind.add_argument("--buyer", required=True)
    bind.add_argument("--ref", required=True)
    bind.add_argument(
        "--source",
        choices=sorted(VALID_REFERRAL_SOURCES),
        default="link",
    )

    referrer = subparsers.add_parser(
        "referrer",
        help="查询买家的推荐人",
    )
    referrer.add_argument("--buyer", required=True)

    convert = subparsers.add_parser(
        "convert",
        help="记录订单并计算佣金",
    )
    convert.add_argument("--order", required=True)
    convert.add_argument("--buyer", required=True)
    convert.add_argument(
        "--amount",
        type=int,
        required=True,
        help="订单金额，单位为分",
    )
    convert.add_argument("--product", default="")
    convert.add_argument("--occurred-at", default=None)
    convert.add_argument("--ip", default=None)

    order = subparsers.add_parser(
        "order",
        help="查询订单及其当前佣金状态",
    )
    order.add_argument("--order", required=True)

    void = subparsers.add_parser(
        "void",
        help="退款并撤销订单佣金",
    )
    void.add_argument("--order", required=True)
    void.add_argument("--reason", required=True)

    release = subparsers.add_parser(
        "release",
        help="释放订单待结算佣金，使其可提现",
    )
    release.add_argument("--order", required=True)

    commissions = subparsers.add_parser(
        "commissions",
        help="查询佣金明细",
    )
    commissions.add_argument("--code", default=None)
    commissions.add_argument(
        "--status",
        choices=["pending", "available", "paid", "void"],
        default=None,
    )
    commissions.add_argument("--limit", type=int, default=100)

    balance = subparsers.add_parser(
        "balance",
        help="查询分销员余额",
    )
    balance.add_argument("--code", required=True)
    balance.add_argument(
        "--details",
        action="store_true",
        help="分别显示未释放、冻结、可用和已支付金额",
    )

    payout = subparsers.add_parser(
        "payout",
        help="申请提现",
    )
    payout.add_argument("--code", required=True)
    payout.add_argument(
        "--amount",
        type=int,
        required=True,
        help="提现金额，单位为分",
    )
    payout.add_argument("--note", default="")
    payout.add_argument("--request-id", required=True)
    payout.add_argument("--destination-ref", required=True)

    approve = subparsers.add_parser(
        "approve",
        help="审核通过提现申请",
    )
    approve.add_argument("--id", "--payout-id", dest="payout_id", required=True)

    reject = subparsers.add_parser(
        "reject",
        help="拒绝提现并解除冻结",
    )
    reject.add_argument("--id", "--payout-id", dest="payout_id", required=True)
    reject.add_argument("--reason", required=True)

    pay = subparsers.add_parser(
        "pay",
        help="登记外部支付渠道已确认的打款结果",
    )
    pay.add_argument("--id", "--payout-id", dest="payout_id", required=True)
    pay.add_argument(
        "--payment-ref",
        required=True,
        help="支付渠道唯一流水号",
    )

    payout_get = subparsers.add_parser(
        "payout-get",
        help="查询提现及资金分配明细",
    )
    payout_get.add_argument(
        "--id",
        "--payout-id",
        dest="payout_id",
        required=True,
    )

    payouts = subparsers.add_parser(
        "payouts",
        help="列出提现申请",
    )
    payouts.add_argument("--code", default=None)
    payouts.add_argument(
        "--status",
        choices=["requested", "approved", "paid", "rejected"],
        default=None,
    )
    payouts.add_argument("--limit", type=int, default=100)

    report = subparsers.add_parser(
        "report",
        help="查询单个分销员报表",
    )
    report.add_argument("--code", required=True)

    tree = subparsers.add_parser(
        "tree",
        help="查询三级分销树",
    )
    tree.add_argument("--code", required=True)
    tree.add_argument("--depth", type=int, default=MAX_LEVELS)

    subparsers.add_parser(
        "overview",
        help="查询全局报表及 Top10",
    )

    audit = subparsers.add_parser(
        "audit",
        help="查询审计日志",
    )
    audit.add_argument("--entity", default=None)
    audit.add_argument("--entity-id", default=None)
    audit.add_argument("--limit", type=int, default=100)

    return parser


def execute_command(
    engine: AffiliateEngine,
    args: argparse.Namespace,
) -> Any:
    command = args.command

    if command == "init":
        return engine.init()

    if command == "create":
        return engine.create_affiliate(
            args.code,
            args.name,
            user_id=args.user_id,
            parent_code=args.parent,
        )

    if command == "get":
        result = engine.get_affiliate(args.code)

        if result is None:
            raise AffiliateError(
                "affiliate_not_found",
                "分销员不存在",
            )

        return result

    if command == "active":
        return engine.set_active(
            args.code,
            args.value in {"1", "true"},
        )

    if command == "set-parent":
        return engine.set_parent(args.code, args.parent)

    if command == "list":
        return engine.list_affiliates(args.limit)

    if command == "bind":
        ok, reason, affiliate = engine.bind_referral(
            args.buyer,
            args.ref,
            args.source,
        )

        if not ok:
            descriptions = {
                "already_referred": "买家已经绑定推荐人",
                "invalid_code": "推广码不存在或已停用",
                "self_referral": "禁止自己推荐自己",
                "cycle": "推荐关系形成环",
                "tree_too_deep": "推荐关系超过最大深度",
            }

            raise AffiliateError(
                reason,
                descriptions.get(reason, "绑定失败"),
                {"affiliate": affiliate},
            )

        return {
            "ok": True,
            "reason": reason,
            "affiliate": affiliate,
        }

    if command == "referrer":
        return {
            "buyer_id": args.buyer,
            "affiliate": engine.get_referrer(args.buyer),
        }

    if command == "convert":
        return engine.record_conversion(
            order_ref=args.order,
            buyer_id=args.buyer,
            amount_cents=args.amount,
            product_id=args.product,
            occurred_at=args.occurred_at,
            ip=args.ip,
        )

    if command == "order":
        return engine.get_conversion(args.order)

    if command == "void":
        return engine.void_conversion(args.order, args.reason)

    if command == "release":
        return engine.release_commissions(args.order)

    if command == "commissions":
        return engine.list_commissions(
            affiliate_code=args.code,
            status=args.status,
            limit=args.limit,
        )

    if command == "balance":
        if args.details:
            return engine.get_balance_details(args.code)
        return engine.get_balance(args.code)

    if command == "payout":
        return engine.request_payout(
            args.code,
            args.amount,
            args.note,
            request_id=args.request_id, destination_ref=args.destination_ref,
        )

    if command == "approve":
        return engine.approve_payout(args.payout_id)

    if command == "reject":
        return engine.reject_payout(
            args.payout_id,
            args.reason,
        )

    if command == "pay":
        return engine.mark_payout_paid(
            args.payout_id,
            args.payment_ref,
        )

    if command == "payout-get":
        return engine.get_payout(args.payout_id)

    if command == "payouts":
        return engine.list_payouts(
            affiliate_code=args.code,
            status=args.status,
            limit=args.limit,
        )

    if command == "report":
        return engine.report_affiliate(args.code)

    if command == "tree":
        return engine.report_tree(
            args.code,
            depth=args.depth,
        )

    if command == "overview":
        return engine.report_overview()

    if command == "audit":
        return engine.list_audit_log(
            entity=args.entity,
            entity_id=args.entity_id,
            limit=args.limit,
        )

    raise AffiliateError(
        "unknown_command",
        "未知命令",
    )


def print_json(
    value: Any,
    *,
    file: Any = None,
) -> None:
    if file is None:
        file = sys.stdout

    print(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ),
        file=file,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.selftest or args.command == "selftest":
        if args.selftest and args.command not in (None, "selftest"):
            parser.error("--selftest 不能与其他业务命令同时使用")

        return run_selftest()

    if args.command is None:
        parser.print_help()
        return 2

    try:
        rates = (
            parse_rates_argument(args.rates)
            if args.rates is not None
            else None
        )

        with AffiliateEngine(
            db_path=args.db,
            rates_bps=rates,
        ) as engine:
            result = execute_command(engine, args)

        print_json(result)
        return 0

    except AffiliateError as exc:
        print_json(exc.to_dict(), file=sys.stderr)
        return 1

    except sqlite3.Error as exc:
        error = AffiliateEngine._database_error(exc)
        print_json(error.to_dict(), file=sys.stderr)
        return 1

    except OSError as exc:
        print_json(
            {
                "error": "io_error",
                "message": str(exc),
            },
            file=sys.stderr,
        )
        return 1

    except KeyboardInterrupt:
        print_json(
            {
                "error": "interrupted",
                "message": "操作已取消",
            },
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    sys.exit(main())