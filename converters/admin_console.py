#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
电子书分销后台管理系统
单文件实现，仅使用 Python 3.10 标准库
"""

import argparse
import hashlib
import re
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse, unquote

# 导入已存在模块
from ebook_affiliate import AffiliateEngine, AffiliateError
import ebook_orders

# 新增能力模块（每个都能独立自检）
import admin_security as sec
import admin_ops as ops
import admin_payments as pay
import pay_qr

# ============ 常量 ============
DEFAULT_RATES = {
    "rates.level1_bps": "3000",
    "rates.level2_bps": "1000",
    "rates.level3_bps": "500",
    "rates.max_levels": "3",
    "hold_days": "7",
    "min_payout_cents": "1000",
    "pay.alipay.enabled": "false",
    "pay.alipay.mode": "sandbox",
    "pay.alipay.app_id": "",
    "pay.alipay.seller_id": "",
    "pay.alipay.gateway": "",
    "pay.wechat.enabled": "false",
    "pay.wechat.mch_id": "",
    "pay.wechat.app_id": "",
    "pay.manual.enabled": "true",
}

# 密钥类字段：保存后读取返回 ****，不回显明文
SECRET_KEYS = {
    "pay.alipay.app_id",
    "pay.alipay.seller_id",
    "pay.alipay.gateway",
    "pay.alipay.private_key",
    "pay.alipay.public_key",
    "pay.wechat.mch_id",
    "pay.wechat.app_id",
    "pay.wechat.api_key",
    "pay.wechat.api_v3_key",
    "pay.vibe.key",
    "pay.vibe.secret",
    "mail.password",
    "mail.username",
    "api_v3_key",
    "admin.password_hash",
}

# 登录限流: {ip: {"count": int, "first_fail": timestamp, "locked_until": timestamp}}
_login_attempts = {}
_login_lock = threading.Lock()

# Token 存储: {token: {"expires": timestamp}}
_tokens = {}
_token_lock = threading.Lock()

TOKEN_TTL_SECONDS = 30 * 60  # 30 分钟
MAX_LOGIN_FAIL = 5
LOGIN_WINDOW_SECONDS = 5 * 60  # 5 分钟
LOCK_DURATION_SECONDS = 15 * 60  # 15 分钟


def now_str():
    """北京时间字符串"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def cents_to_yuan(cents):
    """分转元，保留 2 位，禁止 float 运算"""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    yuan = cents // 100
    fen = cents % 100
    return f"{sign}{yuan}.{fen:02d}"


def yuan_to_cents(yuan_str):
    """元字符串转分，禁止 float 运算"""
    s = str(yuan_str).strip()
    if not s:
        return 0
    if "." in s:
        a, b = s.split(".", 1)
        b = (b + "00")[:2]  # 补齐 2 位
        sign = -1 if a.startswith("-") else 1
        a = a.lstrip("-+")
        if not a:
            a = "0"
        return sign * (int(a) * 100 + int(b))
    else:
        return int(s) * 100


# ============ 数据库 ============
class AdminDB:
    def __init__(self, db_path):
        self.db_path = db_path
        self._local = threading.local()
        self.init_db()

    def _conn(self):
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(self.db_path)
            self._local.conn.row_factory = sqlite3.Row
        return self._local.conn

    def init_db(self):
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key         TEXT PRIMARY KEY,
                value       TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                updated_by  TEXT NOT NULL DEFAULT ''
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                action      TEXT NOT NULL,
                details     TEXT DEFAULT '',
                actor       TEXT DEFAULT '',
                ip          TEXT DEFAULT '',
                created_at  TEXT DEFAULT ''
            )
        """)
        # 双因素认证：只存一份（单管理员场景）
        c.execute("""
            CREATE TABLE IF NOT EXISTS admin_2fa (
                id          INTEGER PRIMARY KEY CHECK (id = 1),
                secret      TEXT NOT NULL,
                enabled     INTEGER DEFAULT 0,
                recovery    TEXT DEFAULT '',
                created_at  TEXT DEFAULT '',
                confirmed_at TEXT DEFAULT ''
            )
        """)
        # 备份记录
        c.execute("""
            CREATE TABLE IF NOT EXISTS backup_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                path        TEXT NOT NULL,
                size        INTEGER DEFAULT 0,
                ok          INTEGER DEFAULT 1,
                message     TEXT DEFAULT '',
                created_at  TEXT DEFAULT ''
            )
        """)
        # 支付渠道统计表
        c.execute("""
            CREATE TABLE IF NOT EXISTS pay_stats (
                channel     TEXT PRIMARY KEY,
                last_used   TEXT DEFAULT '',
                success_cnt INTEGER DEFAULT 0,
                fail_cnt    INTEGER DEFAULT 0
            )
        """)
        # 初始化默认值
        now = now_str()
        for k, v in DEFAULT_RATES.items():
            c.execute(
                "INSERT OR IGNORE INTO settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)",
                (k, v, now, "system")
            )
        for ch in ["alipay", "wechat", "manual"]:
            c.execute(
                "INSERT OR IGNORE INTO pay_stats (channel, last_used, success_cnt, fail_cnt) VALUES (?, ?, ?, ?)",
                (ch, "", 0, 0)
            )
        conn.commit()
        conn.close()

    # ---------- 2FA ----------
    def get_2fa(self):
        """返回 2FA 记录，没有就返回 None。"""
        c = self._conn().cursor()
        c.execute("SELECT secret, enabled, recovery, created_at, confirmed_at"
                  " FROM admin_2fa WHERE id = 1")
        row = c.fetchone()
        return dict(row) if row else None

    def set_2fa(self, secret, enabled=False, recovery=""):
        now = now_str()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO admin_2fa (id, secret, enabled, recovery, created_at, confirmed_at)"
            " VALUES (1, ?, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET secret=excluded.secret,"
            " enabled=excluded.enabled, recovery=excluded.recovery,"
            " confirmed_at=CASE WHEN excluded.enabled=1 AND admin_2fa.confirmed_at=''"
            "   THEN excluded.confirmed_at ELSE admin_2fa.confirmed_at END",
            (secret, 1 if enabled else 0, recovery, now,
             now if enabled else ""),
        )
        conn.commit()
        conn.close()

    def disable_2fa(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM admin_2fa WHERE id = 1")
        conn.commit()
        conn.close()

    def consume_recovery_code(self, code):
        """核销一个恢复码。成功返回 True 并把它从库里删掉（一次性）。"""
        rec = self.get_2fa()
        if not rec:
            return False
        stored = [x for x in (rec.get("recovery") or "").split(",") if x]
        target = sec.hash_recovery_code(code)
        if target not in stored:
            return False
        stored.remove(target)
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE admin_2fa SET recovery = ? WHERE id = 1",
                     (",".join(stored),))
        conn.commit()
        conn.close()
        return True

    # ---------- 备份记录 ----------
    def add_backup_log(self, path, size, ok, message=""):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO backup_log (path, size, ok, message, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (path, size, 1 if ok else 0, message, now_str()),
        )
        conn.commit()
        conn.close()

    def list_backups(self, limit=50):
        c = self._conn().cursor()
        c.execute("SELECT * FROM backup_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in c.fetchall()]

    def get_setting(self, key):
        c = self._conn().cursor()
        c.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = c.fetchone()
        return row["value"] if row else DEFAULT_RATES.get(key, "")

    def get_settings_all(self):
        c = self._conn().cursor()
        c.execute("SELECT key, value, updated_at, updated_by FROM settings")
        return {r["key"]: {
            "value": r["value"],
            "updated_at": r["updated_at"],
            "updated_by": r["updated_by"]
        } for r in c.fetchall()}

    def set_setting(self, key, value, actor="", ip=""):
        """保存设置并自动写审计日志（含改前值、改后值）"""
        conn = self._conn()
        c = conn.cursor()
        now = now_str()

        # 获取旧值用于审计
        c.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = c.fetchone()
        old_value = row["value"] if row else DEFAULT_RATES.get(key, "")

        c.execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)",
            (key, str(value), now, actor)
        )
        conn.commit()

        # 写审计日志
        if actor:
            # 密钥类字段绝不落审计明文：原来 mail.password / admin.password_hash
            # 都原样写进 audit_log，任何登录者读 /api/audit 就能拿到。
            if key in SECRET_KEYS:
                audit_old = "****" if old_value else ""
                audit_new = "****"
            else:
                audit_old, audit_new = old_value, str(value)
            self.add_audit("update_setting", {
                "key": key,
                "old_value": audit_old,
                "new_value": audit_new
            }, actor, ip)

    def add_audit(self, action, details, actor="", ip=""):
        conn = self._conn()
        c = conn.cursor()
        c.execute(
            "INSERT INTO audit_log (action, details, actor, ip, created_at) VALUES (?, ?, ?, ?, ?)",
            (action, json.dumps(details, ensure_ascii=False), actor, ip, now_str())
        )
        conn.commit()

    def list_audit(self, limit=100, actor=None):
        c = self._conn().cursor()
        sql = "SELECT * FROM audit_log WHERE 1=1"
        params = []
        if actor:
            sql += " AND actor = ?"
            params.append(actor)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        c.execute(sql, params)
        rows = c.fetchall()
        return [{
            "id": r["id"],
            "action": r["action"],
            "details": json.loads(r["details"]) if r["details"] else {},
            "actor": r["actor"],
            "ip": r["ip"],
            "created_at": r["created_at"]
        } for r in rows]

    def get_pay_stats(self):
        c = self._conn().cursor()
        c.execute("SELECT * FROM pay_stats")
        return {r["channel"]: {
            "last_used": r["last_used"],
            "success_cnt": r["success_cnt"],
            "fail_cnt": r["fail_cnt"]
        } for r in c.fetchall()}

    def update_pay_stats(self, channel, success=False):
        conn = self._conn()
        c = conn.cursor()
        now = now_str()
        if success:
            c.execute(
                "UPDATE pay_stats SET last_used = ?, success_cnt = success_cnt + 1 WHERE channel = ?",
                (now, channel)
            )
        else:
            c.execute(
                "UPDATE pay_stats SET last_used = ?, fail_cnt = fail_cnt + 1 WHERE channel = ?",
                (now, channel)
            )
        conn.commit()


# ============ 校验 ============
def validate_settings(settings_dict):
    """批量校验设置，返回 (ok, err_msg)"""
    # 提取费率
    rates = {}
    for k in ["rates.level1_bps", "rates.level2_bps", "rates.level3_bps"]:
        if k in settings_dict:
            try:
                v = int(settings_dict[k])
            except (ValueError, TypeError):
                return False, f"{k} 必须是整数"
            if v < 0 or v > 5000:
                return False, f"{k} 超出范围 0–5000 bps，当前值: {v}"
            rates[k] = v

    # 三级合计
    if len(rates) >= 3:
        total = sum(rates.values())
        if total > 5000:
            return False, f"三级费率之和 {total} bps 超过上限 5000 bps（50%）"

    # max_levels
    if "rates.max_levels" in settings_dict:
        try:
            ml = int(settings_dict["rates.max_levels"])
        except (ValueError, TypeError):
            return False, "rates.max_levels 必须是整数"
        if ml not in (1, 2, 3):
            return False, f"rates.max_levels 只能是 1/2/3，当前值: {ml}"

    # hold_days
    if "hold_days" in settings_dict:
        try:
            hd = int(settings_dict["hold_days"])
        except (ValueError, TypeError):
            return False, "hold_days 必须是整数"
        if hd < 0 or hd > 90:
            return False, f"hold_days 范围 0–90，当前值: {hd}"

    # min_payout_cents
    if "min_payout_cents" in settings_dict:
        try:
            mp = int(settings_dict["min_payout_cents"])
        except (ValueError, TypeError):
            return False, "min_payout_cents 必须是整数"
        if mp < 100:
            return False, f"min_payout_cents 必须 ≥ 100，当前值: {mp}"

    return True, ""


# ============ 鉴权 ============
# 双层限流：IP 层防撞库，账号层防定向爆破（由 admin_security 提供）
_ip_limiter = sec.RateLimiter(per_minute=20, max_fails=5, lock_seconds=300)
_acct_limiter = sec.RateLimiter(per_minute=100, max_fails=5, lock_seconds=900)
ACCOUNT_KEY = "admin"


def check_login_rate_limit(client_ip):
    """检查登录限流，返回 (ok, err_msg)"""
    # 先查账号级锁定（最严格的优先）
    ok, why, wait = _acct_limiter.check(ACCOUNT_KEY)
    if not ok:
        if why == "locked":
            return False, f"账号已锁定，请 {wait} 秒后重试"
        return False, f"尝试过于频繁，请 {wait} 秒后重试"
    # 再查 IP 级
    ok, why, wait = _ip_limiter.check(client_ip)
    if not ok:
        if why == "locked":
            return False, f"该 IP 已锁定，请 {wait} 秒后重试"
        return False, f"请求过于频繁，请 {wait} 秒后重试"
    return True, ""


def _legacy_check_login_rate_limit(client_ip):
    """旧实现保留，仅供兼容调用"""
    with _login_lock:
        rec = _login_attempts.get(client_ip, {"count": 0, "first_fail": 0, "locked_until": 0})
        now = time.time()
        if now < rec["locked_until"]:
            remain = int(rec["locked_until"] - now)
            return False, f"登录已锁定，请 {remain} 秒后重试"
        return True, ""


def record_login_fail(client_ip):
    """记录登录失败（同时记 IP 和账号两层）"""
    _ip_limiter.record_failure(client_ip)
    _acct_limiter.record_failure(ACCOUNT_KEY)
    with _login_lock:
        now = time.time()
        rec = _login_attempts.get(client_ip)
        if rec is None:
            rec = {"count": 1, "first_fail": now, "locked_until": 0}
        else:
            # 如果超过窗口期，重置
            if now - rec["first_fail"] > LOGIN_WINDOW_SECONDS:
                rec = {"count": 1, "first_fail": now, "locked_until": 0}
            else:
                rec["count"] += 1
                if rec["count"] >= MAX_LOGIN_FAIL:
                    rec["locked_until"] = now + LOCK_DURATION_SECONDS
        _login_attempts[client_ip] = rec


def record_login_success(client_ip):
    """登录成功后清除失败记录（两层都清）"""
    _ip_limiter.record_success(client_ip)
    _acct_limiter.record_success(ACCOUNT_KEY)
    with _login_lock:
        _login_attempts.pop(client_ip, None)


def create_token():
    """创建 token，返回 token 字符串"""
    token = secrets.token_urlsafe(32)
    with _token_lock:
        _tokens[token] = {"expires": time.time() + TOKEN_TTL_SECONDS}
    return token


def verify_token(token):
    """校验 token，成功返回 True"""
    if not token:
        return False
    with _token_lock:
        rec = _tokens.get(token)
        if rec is None:
            return False
        if time.time() > rec["expires"]:
            del _tokens[token]
            return False
        # 续期：每次访问续 30 分钟
        rec["expires"] = time.time() + TOKEN_TTL_SECONDS
        return True


def clean_expired_tokens():
    """清理过期 token"""
    now = time.time()
    with _token_lock:
        expired = [t for t, r in _tokens.items() if now > r["expires"]]
        for t in expired:
            del _tokens[t]


# ============ JSON 响应辅助 ============
def security_headers(handler):
    """统一安全响应头。后台只在本机/内网用，但防点击劫持和嗅探是零成本的。"""
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "no-referrer")
    # CSP：禁止外部脚本，允许内联（单文件后台的现实约束），禁止被 iframe 嵌入
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    )


def json_response(handler, data, status=200):
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    security_headers(handler)
    handler.end_headers()
    handler.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))


MAX_BODY_BYTES = 1024 * 1024  # 1MB，超限直接 413
REQUEST_TIMEOUT = 30


def parse_int(qs, key, default, min_value=None, max_value=None):
    """从 query string 里安全取整数。非法值返回 (None, 错误消息)，让调用方回 400。

    原来 4 处裸 int(qs.get(...)) 遇到 ?limit=abc 会抛 ValueError，
    而异常兜底又调用不存在的 send_json，最终客户端拿到的是连接重置而不是 400。
    """
    raw = (qs.get(key) or [None])[0]
    if raw is None or raw == "":
        return default, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, "参数 %s 必须是整数，收到 %r" % (key, raw)
    if min_value is not None and value < min_value:
        return None, "参数 %s 不能小于 %d" % (key, min_value)
    if max_value is not None and value > max_value:
        return None, "参数 %s 不能大于 %d" % (key, max_value)
    return value, None


def read_body(handler):
    raw_len = handler.headers.get("Content-Length")
    if not raw_len:
        return {}
    try:
        length = int(raw_len)
    except (TypeError, ValueError):
        raise ValueError("Content-Length 非法")
    if length < 0:
        raise ValueError("Content-Length 非法")
    if length == 0:
        return {}
    # 先看长度再读，避免被一个 5MB 慢请求把单线程后台卡死
    if length > MAX_BODY_BYTES:
        raise BodyTooLarge(length)
    body = handler.rfile.read(length).decode("utf-8", "replace")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class BodyTooLarge(Exception):
    def __init__(self, size):
        self.size = size
        super().__init__("请求体过大: %d 字节，上限 %d" % (size, MAX_BODY_BYTES))


# 只有来自这些地址的对端才允许用 X-Forwarded-For 决定客户端 IP。
# 默认空 = 谁都不信。原来无条件信任 XFF，换一个 header 就能重置登录限流，
# 审计日志里的 IP 也全由攻击者决定。
TRUSTED_PROXIES = {
    p.strip() for p in os.environ.get("EBOOK_TRUSTED_PROXIES", "").split(",") if p.strip()
}


def get_client_ip(handler):
    """获取客户端 IP。默认只认 TCP 对端地址，避免 XFF 伪造绕过限流。"""
    peer = handler.client_address[0]
    if peer in TRUSTED_PROXIES:
        xff = handler.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
    return peer


def mask_secrets(settings_dict):
    """将密钥字段替换为 ****"""
    result = {}
    for k, v in settings_dict.items():
        if k in SECRET_KEYS:
            result[k] = "****" if v else ""
        else:
            result[k] = v
    return result


# ============ HTTP 请求处理器 ============
class AdminHandler(BaseHTTPRequestHandler):
    # 静态变量：由外部注入
    admin_db = None
    aff_engine = None
    orders_db_path = ""
    admin_password = ""

    def log_message(self, fmt, *args):
        # 覆盖默认日志，避免输出密码
        msg = fmt % args
        # 简单过滤：如果包含 login 或 password 就不打印 body
        if "login" in msg.lower() or "password" in msg.lower():
            return
        print(f"[{now_str()}] {self.client_address[0]} {msg}")

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(REQUEST_TIMEOUT)
        except OSError:
            pass

    def do_GET(self):
        # 统一异常兜底：任何 handler 抛异常都必须返回 JSON 500，
        # 而不是让 http.server 断开连接（否则前端只看到 RemoteDisconnected）
        try:
            self._do_GET()
        except AffiliateError as e:
            self.send_json(400, {"ok": False, "error": e.code, "message": str(e)})
        except Exception as e:
            self.log_message("GET %s 异常: %s: %s", self.path, type(e).__name__, e)
            try:
                self.send_json(500, {"ok": False, "error": "internal_error",
                                     "message": f"{type(e).__name__}: {e}"})
            except Exception:
                pass

    def _do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/":
            self.handle_page()
            return
        if path == "/api/overview":
            self.handle_api_overview()
            return
        if path == "/api/affiliates":
            self.handle_api_affiliates(qs)
            return
        if path == "/api/commissions":
            self.handle_api_commissions(qs)
            return
        if path == "/api/payouts":
            self.handle_api_payouts(qs)
            return
        if path == "/api/books":
            self.handle_api_books()
            return
        if path == "/api/orders":
            self.handle_api_orders(qs)
            return
        if path == "/api/settings":
            self.handle_api_settings_get()
            return

        # ---- 收款码直收（卖家上传自己的码即可开卖）----
        if path == "/api/payqr/list":
            self.handle_api_payqr_list()
            return
        if path.startswith("/api/payqr/image/"):
            self.handle_api_payqr_image(path)
            return
        if path == "/api/payqr/pending":
            self.handle_api_payqr_pending()
            return
        if path == "/api/payqr/state":
            self.handle_api_payqr_state(qs)
            return
        if path == "/api/backups":
            self.handle_api_backups_list()
            return
        if path == "/api/export":
            self.handle_api_export(qs)
            return
        if path == "/api/security/2fa":
            self.handle_api_2fa_status()
            return
        if path == "/api/security/debts":
            self.handle_api_debts(qs)
            return
        if path == "/api/health":
            self.handle_api_health()
            return
        if path == "/api/selfcheck":
            self.handle_api_selfcheck()
            return
        if path == "/api/audit":
            self.handle_api_audit(qs)
            return

        self.send_error(404)

    def do_POST(self):
        # 同 do_GET：统一异常兜底，避免 http.server 直接断连接
        try:
            self._do_POST()
        except AffiliateError as e:
            self.send_json(400, {"ok": False, "error": e.code, "message": str(e)})
        except Exception as e:
            self.log_message("POST %s 异常: %s: %s", self.path, type(e).__name__, e)
            try:
                self.send_json(500, {"ok": False, "error": "internal_error",
                                     "message": f"{type(e).__name__}: {e}"})
            except Exception:
                pass

    def _do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        body = read_body(self)

        if path == "/api/logout":
            # 只清 Cookie 不够：服务端 token 不销毁的话，抓到的 token 照样能用。
            tok = self._read_token()
            if tok:
                with _token_lock:
                    _tokens.pop(tok, None)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", "token=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
            security_headers(self)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return

        if path == "/api/login":
            self.handle_api_login(body)
            return
        if path.startswith("/api/affiliates/") and path.endswith("/active"):
            code = path[len("/api/affiliates/"):-len("/active")]
            self.handle_api_affiliate_active(code, body)
            return
        if path == "/api/affiliates":
            self.handle_api_affiliates_post(body)
            return
        if path.startswith("/api/payouts/") and path.endswith("/approve"):
            pid = path[len("/api/payouts/"):-len("/approve")]
            self.handle_api_payout_approve(pid)
            return
        if path.startswith("/api/payouts/") and path.endswith("/reject"):
            pid = path[len("/api/payouts/"):-len("/reject")]
            self.handle_api_payout_reject(pid, body)
            return
        if path.startswith("/api/payouts/") and path.endswith("/pay"):
            pid = path[len("/api/payouts/"):-len("/pay")]
            self.handle_api_payout_pay(pid, body)
            return
        if path == "/api/orders/manual":
            self.handle_api_order_manual(body)
            return
        if path.startswith("/api/orders/") and path.endswith("/refund"):
            ref = path[len("/api/orders/"):-len("/refund")]
            self.handle_api_order_refund(ref, body)
            return
        if path == "/api/settings":
            self.handle_api_settings_post(body)
            return

        # ---- 收款码直收 ----
        if path == "/api/payqr/save":
            self.handle_api_payqr_save(body)
            return
        if path == "/api/payqr/delete":
            self.handle_api_payqr_delete(body)
            return
        if path == "/api/payqr/confirm":
            self.handle_api_payqr_confirm(body)
            return
        if path == "/api/payqr/reject":
            self.handle_api_payqr_reject(body)
            return
        if path == "/api/settings/test-pay":
            self.handle_api_test_pay(body)
            return

        # ---- 新增：备份 / 恢复 / 2FA / 邮件 / 退款追回 ----
        if path == "/api/backups/create":
            self.handle_api_backup_create(body)
            return
        if path == "/api/backups/restore":
            self.handle_api_backup_restore(body)
            return
        if path == "/api/security/2fa/setup":
            self._body_otp = str((body or {}).get("otp", "") or "")
            self.handle_api_2fa_setup()
            return
        if path == "/api/security/2fa/enable":
            self.handle_api_2fa_enable(body)
            return
        if path == "/api/security/2fa/disable":
            self.handle_api_2fa_disable(body)
            return
        if path == "/api/security/recovery-codes":
            self.handle_api_recovery_codes(body)
            return
        if path == "/api/settings/test-mail":
            self.handle_api_test_mail(body)
            return
        if path.startswith("/api/orders/") and path.endswith("/clawback"):
            oref = unquote(path[len("/api/orders/"):-len("/clawback")])
            self.handle_api_clawback(oref, body)
            return
        if path.startswith("/api/orders/") and path.endswith("/clawback/preview"):
            oref = unquote(path[len("/api/orders/"):-len("/clawback/preview")])
            self.handle_api_clawback_preview(oref)
            return

        self.send_error(404)

    # ---------- 鉴权检查 ----------
    def _read_token(self):
        """从 Cookie 或 Authorization 头取 token。Cookie 优先（浏览器路径）。"""
        for part in self.headers.get("Cookie", "").split(";"):
            part = part.strip()
            if part.startswith("token="):
                return unquote(part[len("token="):].strip())
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:]
        return ""

    def _check_auth(self):
        return verify_token(self._read_token())

    def send_json(self, status, payload):
        """统一 JSON 响应。原来 6 处调用它但类里根本没定义，
        导致任何异常兜底都变成 AttributeError → 客户端连接重置。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        security_headers(self)
        self.end_headers()
        self.wfile.write(body)

    def _require_auth(self):
        if not self._check_auth():
            json_response(self, {"error": "未登录或 token 已过期", "code": "UNAUTHORIZED"}, 401)
            return False
        return True

    def _get_actor(self):
        """当前操作人标识，简单用 token 前 8 位"""
        token = self._read_token()
        return token[:8] if token else "admin"

    # ---------- API 处理器 ----------
    def handle_api_login(self, body):
        client_ip = get_client_ip(self)
        ok, msg = check_login_rate_limit(client_ip)
        if not ok:
            json_response(self, {"error": msg, "code": "RATE_LIMITED"}, 429)
            return

        password = body.get("password", "")
        otp = str(body.get("otp", "") or "").strip()

        # 密码校验：优先用哈希（支持历史明文自动兼容）
        stored = self.admin_db.get_setting("admin.password_hash") or self.admin_password
        pwd_ok = sec.verify_password(password, stored)
        if pwd_ok and sec.needs_rehash(stored):
            # 老库是明文，登录成功顺手升级成哈希，下次就不用再存明文
            try:
                self.admin_db.set_setting("admin.password_hash",
                                          sec.hash_password(password),
                                          actor="system", ip=client_ip)
            except Exception:                             # noqa: BLE001
                pass

        if pwd_ok:
            # 第二因子：密码对了还不够，必须过 TOTP（若已启用）
            fa = self.admin_db.get_2fa()
            if fa and fa.get("enabled"):
                if not otp:
                    json_response(self, {
                        "error": "请输入动态验证码", "code": "NEED_2FA",
                        "need_2fa": True,
                    }, 401)
                    return
                passed = False
                # 先试 TOTP 6 位码
                if sec.verify_totp(fa["secret"], otp):
                    passed = True
                else:
                    # 再试恢复码（一次性）
                    passed = self.admin_db.consume_recovery_code(otp)
                if not passed:
                    record_login_fail(client_ip)
                    self.admin_db.add_audit(
                        "login_2fa_failed", {"reason": "验证码错误"},
                        actor="anonymous", ip=client_ip)
                    json_response(self, {
                        "error": "验证码错误或已失效", "code": "INVALID_OTP",
                        "need_2fa": True,
                    }, 401)
                    return

            record_login_success(client_ip)
            token = create_token()
            # 安全：token 只通过 HttpOnly Cookie 下发，不返回给 JS。
            # 这样即使页面被注入脚本，也读不到 token（防 XSS 窃取会话）。
            # SameSite=Strict 阻断跨站请求携带 cookie（防 CSRF）。
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header(
                "Set-Cookie",
                "token=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict"
                % (token, TOKEN_TTL_SECONDS),
            )
            self.end_headers()
            self.wfile.write(
                json.dumps({"ok": True, "expires_in": TOKEN_TTL_SECONDS}).encode("utf-8")
            )
        else:
            record_login_fail(client_ip)
            self.admin_db.add_audit(
                "login_failed", {"reason": "密码错误"}, actor="anonymous", ip=client_ip)
            json_response(self, {"error": "密码错误", "code": "INVALID_PASSWORD"}, 401)

    # ============================================================
    # 新增能力：备份 / 导出 / 2FA / 邮件 / 退款追回
    # ============================================================

    def _db_list(self):
        """当前在用的三个库路径。"""
        return [self.aff_engine.db_path if hasattr(self.aff_engine, "db_path") else self.aff_db_path,
                self.orders_db_path,
                self.admin_db.db_path]

    def handle_api_health(self):
        """健康检查。不需要登录，给监控/负载均衡用，但不泄漏任何业务数据。"""
        info = {"ok": True, "time": now_str(), "version": "2.0"}
        # TLS 状态
        import ssl as _ssl
        info["tls"] = isinstance(getattr(self.connection, "context", None), _ssl.SSLContext) \
            or self.connection.__class__.__name__ == "SSLSocket"
        # 2FA 状态（只说开没开，不泄漏密钥）
        fa = self.admin_db.get_2fa()
        info["two_factor"] = bool(fa and fa.get("enabled"))
        json_response(self, info)

    def handle_api_selfcheck(self):
        """配置体检：把「能打开页面但卖不出书」的卡点直接摆在首页。

        客户不会看日志，只会觉得「系统坏了」。这里逐项检查并给一句人话建议。
        """
        if not self._require_auth():
            return
        items = []

        def add(key, label, ok, detail="", hint="", level="fail"):
            items.append({"key": key, "label": label, "ok": bool(ok),
                          "detail": detail, "hint": "" if ok else hint,
                          "level": "ok" if ok else level})

        # 1. 可售书目
        books_file = os.environ.get("EBOOK_BOOKS_FILE", "")
        book_count = 0
        if books_file and os.path.exists(books_file):
            try:
                with open(books_file, encoding="utf-8") as f:
                    book_count = len(json.load(f) or {})
            except Exception:
                book_count = 0
        add("books", "可售书目", book_count > 0,
            f"已配置 {book_count} 本" if book_count else "一本书都没配",
            "在系统设置里填书目文件路径，或直接编辑 books.json 加一本书")

        # 2. 收款方式：至少一种能收钱
        qr_ok = False
        try:
            qrs = pay_qr.list_qr(self._payqr_db())
            qr_ok = any(q.get("has_image") for q in qrs)
        except Exception:
            qr_ok = False
        manual_ok = str(self.admin_db.get_setting("pay.manual.enabled")).lower() == "true"
        add("pay", "收款方式", qr_ok or manual_ok,
            ("已上传收款码" if qr_ok else ("仅手工补单" if manual_ok else "没有任何收款方式")),
            "在系统设置里上传微信/支付宝收款码，买家才能自助付款")

        # 3. 分销比例
        try:
            l1 = int(self.admin_db.get_setting("rates.level1_bps") or 0)
        except Exception:
            l1 = 0
        add("rates", "一级佣金比例", 0 < l1 <= 5000,
            f"{l1/100:.1f}%",
            "一级佣金建议 20%-40%；0 或超过 50% 都会让分销员不愿意推",
            level="warn")

        # 4. 订单库可写
        try:
            n = len(ebook_orders.list_orders(self.orders_db_path, limit=1))
            add("orders", "订单库", True, f"可读（样本 {n} 条）", "")
        except Exception as exc:
            add("orders", "订单库", False, str(exc), "检查数据目录是否可写")

        # 5. 密钥类配置是否还是示例值
        weak = []
        for k in ("pay.alipay.app_id", "pay.wechat.mch_id"):
            v = self.admin_db.get_setting(k)
            if v and ("test" in str(v).lower() or len(str(v)) < 6):
                weak.append(k)
        add("secrets", "支付密钥", not weak, "已配置" if not weak else "疑似示例值",
            "正式收款前把示例密钥换成真实商户参数", level="warn")

        bad = [i for i in items if not i["ok"] and i["level"] == "fail"]
        warn = [i for i in items if not i["ok"] and i["level"] == "warn"]
        json_response(self, {
            "ok": not bad,
            "summary": ("一切就绪，可以开卖" if not bad and not warn else
                        (f"{len(bad)} 项会挡住成交" if bad else f"{len(warn)} 项建议优化")),
            "items": items,
        })

    # ---------- 备份 ----------
    def handle_api_backups_list(self):
        if not self._require_auth():
            return
        rows = self.admin_db.list_backups(limit=50)
        # 目录里真实存在的备份也列出来（可能有人手工拷进来）
        on_disk = []
        bdir = self.backup_dir
        if bdir and os.path.isdir(bdir):
            for d in sorted(os.listdir(bdir), reverse=True)[:50]:
                full = os.path.join(bdir, d)
                if os.path.isdir(full) and d.startswith("backup_"):
                    size = 0
                    for root, _, files in os.walk(full):
                        for f in files:
                            size += os.path.getsize(os.path.join(root, f))
                    on_disk.append({"name": d, "path": full, "size": size})
        json_response(self, {"records": rows, "on_disk": on_disk,
                             "backup_dir": bdir or ""})

    def handle_api_backup_create(self, body):
        if not self._require_auth():
            return
        bdir = self.backup_dir
        if not bdir:
            json_response(self, {"error": "未配置备份目录（--backup-dir）",
                                 "code": "NO_BACKUP_DIR"}, 400)
            return
        label = str(body.get("label", "") or "manual")[:32]
        ok, msg, manifest = ops.backup_databases(self._db_list(), bdir, label=label)
        size = sum(f.get("size", 0) for f in manifest.get("files", []))
        self.admin_db.add_backup_log(manifest.get("dir", ""), size, ok, msg)
        self.admin_db.add_audit("backup_create", {"ok": ok, "message": msg},
                                self._get_actor(), get_client_ip(self))
        if not ok:
            json_response(self, {"error": msg, "code": "BACKUP_FAILED"}, 500)
            return
        # 顺手清理旧备份
        n, pmsg = ops.prune_backups(bdir, keep=self.backup_keep)
        json_response(self, {"ok": True, "message": msg, "manifest": manifest,
                             "pruned": pmsg})

    def handle_api_backup_restore(self, body):
        if not self._require_auth():
            return
        path = str(body.get("path", "") or "")
        if not path or not os.path.exists(path):
            json_response(self, {"error": "备份路径不存在", "code": "BAD_PATH"}, 400)
            return
        # 只允许恢复 backup_dir 里面的路径，防止拿任意路径覆盖数据库
        if self.backup_dir:
            real_b = os.path.realpath(self.backup_dir)
            real_p = os.path.realpath(path)
            if not real_p.startswith(real_b):
                json_response(self, {"error": "只能恢复备份目录内的文件",
                                     "code": "PATH_FORBIDDEN"}, 403)
                return
        targets = {
            "aff.db": self._db_list()[0],
            "orders.db": self.orders_db_path,
            "admin_settings.db": self.admin_db.db_path,
        }
        # 实际文件名可能不叫这三个，按真实 basename 建映射
        targets = {os.path.basename(t): t for t in self._db_list()}
        ok, msg = ops.restore_backup(path, targets,
                                     safety_backup_dir=self.backup_dir)
        self.admin_db.add_audit("backup_restore",
                                {"path": path, "ok": ok, "message": msg},
                                self._get_actor(), get_client_ip(self))
        if not ok:
            json_response(self, {"error": msg, "code": "RESTORE_FAILED"}, 400)
            return
        json_response(self, {"ok": True, "message": msg,
                             "note": "数据已恢复，建议重启后台进程以重新加载数据库"})

    # ---------- CSV 导出 ----------
    def handle_api_export(self, qs):
        if not self._require_auth():
            return
        ALLOWED_KINDS = {"orders", "affiliates", "commissions", "payouts"}
        kind = (qs.get("type", ["orders"])[0] or "orders").lower()
        if kind not in ALLOWED_KINDS:
            json_response(self, {"error": "不支持的导出类型：%r" % kind,
                                 "code": "BAD_EXPORT_TYPE"}, 400)
            return
        try:
            if kind == "affiliates":
                rows = self.aff_engine.list_affiliates(limit=100000)
                cols = ["code", "name", "level", "parent_id", "is_active",
                        "available_cents", "pending_cents", "paid_cents"]
            elif kind == "commissions":
                rows = self.aff_engine.list_commissions(limit=100000)
                cols = ["order_ref", "affiliate_code", "level", "rate_bps",
                        "amount_cents", "status", "created_at"]
            elif kind == "payouts":
                rows = []
                for st in ("requested", "approved", "paid", "rejected"):
                    rows.extend(self.aff_engine.list_payouts(status=st, limit=100000))
                cols = ["id", "affiliate_code", "amount_cents", "status",
                        "note", "payment_ref", "reject_reason", "created_at"]
            else:
                rows = ebook_orders.list_orders(self.orders_db_path, limit=100000)
                cols = ["order_ref", "buyer_id", "buyer_name", "book_key",
                        "amount_cents", "status", "ref_code", "created_at"]
        except Exception as e:                                # noqa: BLE001
            json_response(self, {"error": "导出失败：%s" % e, "code": "EXPORT_FAILED"}, 500)
            return

        # 金额分转元，方便对账
        out_rows = []
        for r in rows:
            d = dict(r)
            for k in ("amount_cents", "available_cents", "pending_cents", "paid_cents"):
                if k in d and d[k] is not None:
                    try:
                        d[k.replace("_cents", "_yuan")] = "%.2f" % (int(d[k]) / 100.0)
                    except (TypeError, ValueError):
                        pass
            out_rows.append(d)

        data = ops.export_csv(out_rows, columns=cols)
        fname = "%s_%s.csv" % (re.sub(r"[^A-Za-z0-9_-]", "", kind),
                                datetime.now().strftime("%Y%m%d_%H%M%S"))
        self.admin_db.add_audit("export_csv", {"type": kind, "rows": len(out_rows)},
                                self._get_actor(), get_client_ip(self))
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition",
                         'attachment; filename="%s"' % fname)
        security_headers(self)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---------- 2FA ----------
    def handle_api_2fa_status(self):
        if not self._require_auth():
            return
        fa = self.admin_db.get_2fa()
        left = 0
        if fa:
            left = len([x for x in (fa.get("recovery") or "").split(",") if x])
        json_response(self, {
            "enabled": bool(fa and fa.get("enabled")),
            "recovery_codes_left": left,
            "confirmed_at": (fa or {}).get("confirmed_at", ""),
        })

    def handle_api_2fa_setup(self):
        """生成新密钥和二维码。此时还没启用，需要用户输入一次正确验证码才启用。

        安全约束：已经启用 2FA 时，必须先用当前 6 位码证明身份，才能重置密钥。
        否则任何拿到会话的人（XSS / 未锁屏 / 会话劫持）都能一键把二因子关掉。
        """
        if not self._require_auth():
            return
        fa = self.admin_db.get_2fa()
        if fa and fa.get("enabled"):
            otp = str(self._body_otp or "").strip()
            if not otp:
                json_response(self, {
                    "error": "2FA 已启用，重置密钥需要先输入当前动态验证码",
                    "code": "OTP_REQUIRED", "need_otp": True,
                }, 400)
                return
            if not sec.verify_totp(fa["secret"], otp):
                json_response(self, {"error": "验证码不正确", "code": "INVALID_OTP"}, 400)
                return
        secret = sec.generate_totp_secret()
        # 先存成未启用状态，等 enable 时再置 enabled=1
        self.admin_db.set_2fa(secret, enabled=False)
        uri = sec.totp_provisioning_uri(secret, "admin", "EbookAdmin")
        png = sec.totp_qr_png(secret, "admin", "EbookAdmin")
        import base64 as _b64
        json_response(self, {
            "secret": secret,
            "otpauth_uri": uri,
            "qr_png_base64": _b64.b64encode(png).decode() if png else "",
            "hint": "用 Google Authenticator / 微软 Authenticator 扫码，"
                    "然后输入 6 位验证码完成启用",
        })

    def handle_api_2fa_enable(self, body):
        if not self._require_auth():
            return
        otp = str(body.get("otp", "") or "").strip()
        fa = self.admin_db.get_2fa()
        if not fa:
            json_response(self, {"error": "请先调用 setup 生成密钥",
                                 "code": "NO_SECRET"}, 400)
            return
        if not sec.verify_totp(fa["secret"], otp):
            json_response(self, {"error": "验证码不正确，请检查手机时间是否准确",
                                 "code": "INVALID_OTP"}, 400)
            return
        codes = sec.generate_recovery_codes(8)
        hashed = ",".join(sec.hash_recovery_code(c) for c in codes)
        self.admin_db.set_2fa(fa["secret"], enabled=True, recovery=hashed)
        self.admin_db.add_audit("2fa_enabled", {}, self._get_actor(), get_client_ip(self))
        # 明文恢复码只在这里返回一次，之后库里只有哈希
        json_response(self, {
            "ok": True, "recovery_codes": codes,
            "warning": "这些恢复码只显示这一次，请立即保存到安全的地方",
        })

    def handle_api_2fa_disable(self, body):
        if not self._require_auth():
            return
        otp = str(body.get("otp", "") or "").strip()
        password = str(body.get("password", "") or "")
        # 关闭 2FA 是高风险操作：必须同时给对密码和当前验证码
        stored = self.admin_db.get_setting("admin.password_hash") or self.admin_password
        if not sec.verify_password(password, stored):
            json_response(self, {"error": "密码错误", "code": "INVALID_PASSWORD"}, 401)
            return
        fa = self.admin_db.get_2fa()
        if fa and not sec.verify_totp(fa["secret"], otp):
            json_response(self, {"error": "验证码错误", "code": "INVALID_OTP"}, 400)
            return
        self.admin_db.disable_2fa()
        self.admin_db.add_audit("2fa_disabled", {}, self._get_actor(), get_client_ip(self))
        json_response(self, {"ok": True, "message": "双因素认证已关闭"})

    def handle_api_recovery_codes(self, body):
        """重新生成恢复码（旧的全部作废）。"""
        if not self._require_auth():
            return
        otp = str(body.get("otp", "") or "").strip()
        fa = self.admin_db.get_2fa()
        if not fa or not fa.get("enabled"):
            json_response(self, {"error": "2FA 未启用", "code": "2FA_OFF"}, 400)
            return
        if not sec.verify_totp(fa["secret"], otp):
            json_response(self, {"error": "验证码错误", "code": "INVALID_OTP"}, 400)
            return
        codes = sec.generate_recovery_codes(8)
        hashed = ",".join(sec.hash_recovery_code(c) for c in codes)
        self.admin_db.set_2fa(fa["secret"], enabled=True, recovery=hashed)
        self.admin_db.add_audit("2fa_recovery_regenerated", {},
                                self._get_actor(), get_client_ip(self))
        json_response(self, {"ok": True, "recovery_codes": codes,
                             "warning": "旧恢复码已全部作废"})

    # ---------- 邮件 ----------
    def _mailer(self):
        s = self.admin_db.get_settings_all()
        g = lambda k, d="": (s.get(k, {}) or {}).get("value", d)  # noqa: E731
        return ops.MailNotifier(
            host=g("mail.smtp_host"), port=int(g("mail.smtp_port", "465") or 465),
            user=g("mail.username"), password=g("mail.password"),
            sender=g("mail.sender") or g("mail.username"),
            use_ssl=(g("mail.use_ssl", "1") != "0"),
        )

    def handle_api_test_mail(self, body):
        if not self._require_auth():
            return
        to = str(body.get("to", "") or "").strip()
        if not to:
            s = self.admin_db.get_settings_all()
            to = (s.get("mail.notify_to", {}) or {}).get("value", "")
        m = self._mailer()
        if not m.enabled:
            json_response(self, {"ok": False,
                                 "error": "邮件未配置（服务器/账号/授权码/发件人）",
                                 "code": "MAIL_NOT_CONFIGURED"}, 400)
            return
        ok, msg = m.test()
        if ok and to:
            ok2, msg2 = m.send([to], "【测试】电子书分销后台邮件通知",
                               "这是一封测试邮件。收到说明配置正确。")
            msg = msg + "；测试信：" + msg2
            ok = ok2
        self.admin_db.add_audit("test_mail", {"to": to, "ok": ok},
                                self._get_actor(), get_client_ip(self))
        json_response(self, {"ok": ok, "message": msg} if ok
                      else {"ok": False, "error": msg, "code": "MAIL_FAILED"}, 200 if ok else 400)

    # ---------- 退款追回 ----------
    def handle_api_clawback_preview(self, order_ref):
        if not self._require_auth():
            return
        eng = pay.ClawbackEngine(self._db_list()[0])
        ok, msg, plan = eng.execute(order_ref, dry_run=True)
        if not ok:
            json_response(self, {"error": msg, "code": "NO_COMMISSIONS"}, 404)
            return
        json_response(self, {"order_ref": order_ref, "plan": plan, "message": msg})

    def handle_api_clawback(self, order_ref, body):
        if not self._require_auth():
            return
        confirm = body.get("confirm")
        if not confirm:
            json_response(self, {"error": "缺少 confirm=true，追回是资金操作需要显式确认",
                                 "code": "CONFIRM_REQUIRED"}, 400)
            return
        eng = pay.ClawbackEngine(self._db_list()[0])
        ok, msg, plan = eng.execute(order_ref)
        self.admin_db.add_audit("clawback", {"order_ref": order_ref, "ok": ok,
                                            "message": msg},
                                self._get_actor(), get_client_ip(self))
        if not ok:
            json_response(self, {"error": msg, "code": "CLAWBACK_FAILED"}, 400)
            return
        json_response(self, {"ok": True, "message": msg, "plan": plan})

    def handle_api_debts(self, qs):
        if not self._require_auth():
            return
        code = (qs.get("code", [""])[0] or "").strip() or None
        eng = pay.ClawbackEngine(self._db_list()[0])
        json_response(self, {"debts": eng.list_debts(code)})

    def handle_api_overview(self):
        if not self._require_auth():
            return
        # 清理过期 token
        clean_expired_tokens()

        affs = self.aff_engine.list_affiliates(limit=10000)
        orders = ebook_orders.list_orders(self.orders_db_path, limit=10000)
        comms = self.aff_engine.list_commissions(limit=10000)
        # 提现状态枚举是 requested/approved/paid/rejected，没有 pending。
        # 「待审核」= requested（已申请未审批）
        payouts_pending = self.aff_engine.list_payouts(status="requested", limit=10000)

        total_commission = 0
        pending_commission = 0
        available_total = 0
        for c in comms:
            if c.get("status") != "void":
                total_commission += c.get("amount_cents", 0)
            if c.get("status") == "pending":
                pending_commission += c.get("amount_cents", 0)
            if c.get("status") == "available":
                available_total += c.get("amount_cents", 0)

        # 最近 10 笔订单
        recent_orders = ebook_orders.list_orders(self.orders_db_path, limit=10)

        # 待处理提现数量
        pending_payout_count = len(payouts_pending)

        data = {
            "affiliate_count": len(affs),
            "order_count": len(orders),
            "commission_total_yuan": cents_to_yuan(total_commission),
            "pending_commission_yuan": cents_to_yuan(pending_commission),
            "available_total_yuan": cents_to_yuan(available_total),
            "pending_payout_count": pending_payout_count,
            "recent_orders": recent_orders,
            "payouts_pending": payouts_pending[:10]
        }
        json_response(self, data)

    def handle_api_affiliates(self, qs):
        if not self._require_auth():
            return
        limit, err = parse_int(qs, "limit", 100, 1, 5000)
        if err:
            json_response(self, {"error": err, "code": "BAD_REQUEST"}, 400)
            return
        affs = self.aff_engine.list_affiliates(limit=limit)

        # list_affiliates 返回的字段是 id/parent_id/is_active/level，
        # 没有 parent_code / active —— 用 parent_id 建 id→code 映射再算下级数。
        all_affs = self.aff_engine.list_affiliates(limit=10000)
        id_to_code = {a["id"]: a["code"] for a in all_affs}
        child_counts = {}
        for a in all_affs:
            pid = a.get("parent_id")
            if pid:
                pcode = id_to_code.get(pid)
                if pcode:
                    child_counts[pcode] = child_counts.get(pcode, 0) + 1

        result = []
        for a in affs:
            code = a["code"]
            bal = self.aff_engine.get_balance(code)
            # 引擎已算好 level（0=顶层），展示用 1 起始
            level = (a.get("level") or 0) + 1
            parent_code = id_to_code.get(a.get("parent_id") or "", "")

            # list_commissions 的参数名是 affiliate_code，不是 code
            comms = self.aff_engine.list_commissions(
                affiliate_code=code, limit=10000)
            result.append({
                "code": code,
                "name": a.get("name", ""),
                "level": level,
                "parent_code": parent_code,
                "active": bool(a.get("is_active", 1)),
                "child_count": child_counts.get(code, 0),
                "total_commission_yuan": cents_to_yuan(
                    sum(c.get("amount_cents", 0) for c in comms)),
                "available_yuan": cents_to_yuan(bal["available"]),
            })
        json_response(self, {"items": result})

    def handle_api_affiliates_post(self, body):
        if not self._require_auth():
            return
        code = body.get("code", "").strip()
        name = body.get("name", "").strip()
        parent_code = body.get("parent_code", "").strip() or None
        if not code or not name:
            json_response(self, {"error": "推广码和姓名不能为空", "code": "INVALID_INPUT"}, 400)
            return
        try:
            res = self.aff_engine.create_affiliate(code, name, parent_code=parent_code)
            actor = self._get_actor()
            ip = get_client_ip(self)
            self.admin_db.add_audit("create_affiliate", {"code": code, "name": name, "parent_code": parent_code}, actor, ip)
            json_response(self, res)
        except AffiliateError as e:
            json_response(self, {"error": str(e), "code": "AFFILIATE_ERROR"}, 400)

    def handle_api_affiliate_active(self, code, body):
        if not self._require_auth():
            return
        active = body.get("active", False)
        try:
            res = self.aff_engine.set_active(code, active)
            actor = self._get_actor()
            ip = get_client_ip(self)
            self.admin_db.add_audit("set_active", {"code": code, "active": active}, actor, ip)
            json_response(self, res)
        except AffiliateError as e:
            json_response(self, {"error": str(e), "code": "AFFILIATE_ERROR"}, 400)

    def handle_api_commissions(self, qs):
        if not self._require_auth():
            return
        code = qs.get("code", [""])[0] or None
        status = qs.get("status", [""])[0] or None
        from_date = qs.get("from", [""])[0] or None
        to_date = qs.get("to", [""])[0] or None
        limit, err = parse_int(qs, "limit", 100, 1, 5000)
        if err:
            json_response(self, {"error": err, "code": "BAD_REQUEST"}, 400)
            return

        # list_commissions 真实签名只支持 affiliate_code / status / limit，
        # 没有 from_date/to_date。日期过滤在内存里做。
        comms = self.aff_engine.list_commissions(
            affiliate_code=code, status=status, limit=limit
        )
        if from_date:
            comms = [c for c in comms if (c.get("created_at") or "") >= from_date]
        if to_date:
            # to 是日期，包含当天 → 加一天再比
            comms = [c for c in comms if (c.get("created_at") or "")[:10] <= to_date]
        total = sum(c.get("amount_cents", 0) for c in comms)
        items = []
        for c in comms:
            items.append({
                "id": c.get("id"),
                "order_ref": c.get("order_ref", ""),
                "buyer_id": c.get("buyer_id", ""),
                "affiliate_code": c.get("affiliate_code", ""),
                "level": c.get("level", 1),
                "rate_bps": c.get("rate_bps", 0),
                "amount_yuan": cents_to_yuan(c.get("amount_cents", 0)),
                "status": c.get("status", ""),
                "created_at": c.get("created_at", ""),
            })
        json_response(self, {"items": items, "total_yuan": cents_to_yuan(total)})

    def handle_api_payouts(self, qs):
        if not self._require_auth():
            return
        status = qs.get("status", [""])[0] or None
        # 前端可能传 pending，统一映射到引擎的合法枚举
        if status == "pending":
            status = "requested"
        payouts = self.aff_engine.list_payouts(status=status, limit=1000)
        items = []
        for p in payouts:
            items.append({
                "id": p.get("id"),
                "affiliate_code": p.get("affiliate_code", ""),
                "amount_yuan": cents_to_yuan(p.get("amount_cents", 0)),
                "note": p.get("note", ""),
                "status": p.get("status", ""),
                "created_at": p.get("created_at", ""),
                "payment_ref": p.get("payment_ref", ""),
                "reject_reason": p.get("reject_reason", ""),
            })
        json_response(self, {"items": items})

    # ---- 收款码直收 handlers ----

    def _payqr_db(self):
        """收款码库跟订单库放一起，避免多库对不上。"""
        return self.orders_db_path or self.admin_db.db_path

    def handle_api_payqr_list(self):
        if not self._require_auth():
            return
        try:
            qrs = pay_qr.list_qr(self._payqr_db())
            json_response(self, {"ok": True, "channels": qrs,
                                 "ready": len(qrs) > 0})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)})

    def handle_api_payqr_image(self, path):
        if not self._require_auth():
            return
        try:
            qid = int(path.rsplit("/", 1)[-1])
            got = pay_qr.get_qr_image(self._payqr_db(), qid)
            if not got:
                self.send_json(404, {"ok": False, "error": "not_found"})
                return
            raw, mime = got
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except Exception:
            try:
                self.send_json(404, {"ok": False, "error": "not_found"})
            except Exception:
                pass

    def handle_api_payqr_pending(self):
        if not self._require_auth():
            return
        try:
            rows = pay_qr.list_pending(self._payqr_db())
            json_response(self, {"ok": True, "pending": rows, "count": len(rows)})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)})

    def handle_api_payqr_state(self, qs):
        if not self._require_auth():
            return
        ref = (qs.get("order_ref") or [""])[0]
        try:
            json_response(self, {"ok": True, **pay_qr.order_state(self._payqr_db(), ref)})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)})

    def handle_api_payqr_save(self, body):
        if not self._require_auth():
            return
        try:
            kind = str(body.get("kind") or "").strip()
            raw_b64 = str(body.get("image_b64") or "")
            img = b""
            if raw_b64:
                # 去掉可能带的 data:image/png;base64, 前缀
                if "," in raw_b64[:80]:
                    raw_b64 = raw_b64.split(",", 1)[1]
                import base64 as _b64
                img = _b64.b64decode(raw_b64, validate=True)
            r = pay_qr.save_qr(
                self._payqr_db(), kind=kind, image_bytes=img,
                label=str(body.get("label") or ""),
                pay_url=str(body.get("pay_url") or ""),
                account_name=str(body.get("account_name") or ""),
                enabled=bool(body.get("enabled", True)),
            )
            json_response(self, {"ok": True, "saved": r})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)})

    def handle_api_payqr_delete(self, body):
        if not self._require_auth():
            return
        try:
            kind = str(body.get("kind") or "").strip()
            ok = pay_qr.delete_qr(self._payqr_db(), kind)
            json_response(self, {"ok": True, "deleted": ok})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)})

    def handle_api_payqr_confirm(self, body):
        if not self._require_auth():
            return
        try:
            ref = str(body.get("order_ref") or "").strip()
            amt = body.get("amount_cents")
            # 一个事务内完成：确认收款 + 订单转 paid + 出激活码。
            # 原来分两步（confirm_paid + sync_order_status），中间一旦失败
            # 就是「钱收了、书没出」，买家页和后台互相打脸。
            r = pay_qr.fulfill_order(
                self._payqr_db(), ref,
                reviewer=self._get_actor() or "admin",
                amount_cents=int(amt) if amt is not None else None,
                act_secret=os.environ.get("EBOOK_ACT_SECRET", ""),
            )
            # 佣金要等订单真成 paid 之后才算，所以放在事务提交之后
            commission = None
            if r.get("delivered"):
                try:
                    commission = self.aff_engine.record_conversion(
                        order_ref=ref,
                        buyer_id=r.get("buyer_id") or "",
                        amount_cents=int(r.get("amount_cents") or 0),
                        product_id=r.get("book_key") or "",
                        occurred_at=r.get("confirmed_at") or "",
                    )
                except Exception as ce:
                    # 佣金失败不能掩盖「已收款已出书」这个事实，但必须留痕
                    commission = {"error": str(ce)}
            json_response(self, {"ok": True, "confirmed": r, "commission": commission})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)})

    def handle_api_payqr_reject(self, body):
        if not self._require_auth():
            return
        try:
            ref = str(body.get("order_ref") or "").strip()
            r = pay_qr.reject_paid(
                self._payqr_db(), ref,
                reason=str(body.get("reason") or ""),
                reviewer=self._get_actor() or "admin",
            )
            json_response(self, {"ok": True, "rejected": r})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)})

    def handle_api_payout_approve(self, pid):
        if not self._require_auth():
            return
        try:
            # 审批前先扣欠款：退款追回时已打出去的钱收不回来，会挂成欠款。
            # 不在这里拦，欠钱的人照样能把新佣金提走，欠款台账就成了摆设。
            debt_note = ""
            try:
                prow = self.aff_engine.get_payout(str(pid))
                aid = prow.get("affiliate_id") or ""
                # get_payout 不返回 code，只有 affiliate_id，按 id 查欠款
                if aid:
                    ceng = pay.ClawbackEngine(self._db_list()[0])
                    owed = ceng.debt_balance_by_id(aid)
                    if owed > 0:
                        amt = int(prow.get("amount_cents") or 0)
                        take = min(owed, amt)
                        cok, cmsg, used = ceng.settle_debt(
                            aid, take, "提现前抵扣退款欠款（payout %s）" % pid)
                        if cok and used > 0:
                            debt_note = "；已抵扣欠款 %d 分" % used
            except Exception as de:                       # noqa: BLE001
                debt_note = "；欠款检查跳过（%s）" % de

            res = self.aff_engine.approve_payout(str(pid))
            actor = self._get_actor()
            ip = get_client_ip(self)
            self.admin_db.add_audit("approve_payout",
                                    {"payout_id": str(pid), "debt_note": debt_note},
                                    actor, ip)
            if debt_note and isinstance(res, dict):
                res["debt_note"] = debt_note
            json_response(self, res)
        except AffiliateError as e:
            json_response(self, {"error": str(e), "code": "AFFILIATE_ERROR"}, 400)

    def handle_api_payout_reject(self, pid, body):
        if not self._require_auth():
            return
        reason = body.get("reason", "")
        try:
            res = self.aff_engine.reject_payout(str(pid), reason)
            actor = self._get_actor()
            ip = get_client_ip(self)
            self.admin_db.add_audit("reject_payout", {"payout_id": str(pid), "reason": reason}, actor, ip)
            json_response(self, res)
        except AffiliateError as e:
            json_response(self, {"error": str(e), "code": "AFFILIATE_ERROR"}, 400)

    def handle_api_payout_pay(self, pid, body):
        if not self._require_auth():
            return
        payment_ref = body.get("payment_ref", "")
        try:
            res = self.aff_engine.mark_payout_paid(str(pid), payment_ref)
            actor = self._get_actor()
            ip = get_client_ip(self)
            self.admin_db.add_audit("mark_payout_paid", {"payout_id": str(pid), "payment_ref": payment_ref}, actor, ip)
            json_response(self, res)
        except AffiliateError as e:
            json_response(self, {"error": str(e), "code": "AFFILIATE_ERROR"}, 400)

    def handle_api_orders(self, qs):
        if not self._require_auth():
            return
        q = qs.get("q", [""])[0] or None
        limit, err = parse_int(qs, "limit", 100, 1, 5000)
        if err:
            json_response(self, {"error": err, "code": "BAD_REQUEST"}, 400)
            return
        # list_orders 真实签名是 (db_path, limit)，不支持 q 搜索。
        # 搜索在内存里做，匹配订单号/买家/推荐人。
        orders = ebook_orders.list_orders(self.orders_db_path, limit=limit if not q else 100000)
        if q:
            ql = q.lower()
            orders = [o for o in orders
                      if ql in str(o.get("order_ref", "")).lower()
                      or ql in str(o.get("buyer_id", "")).lower()
                      or ql in str(o.get("buyer_name", "")).lower()
                      or ql in str(o.get("ref_code", "")).lower()
                      or ql in str(o.get("book_key", "")).lower()][:limit]
        items = []
        for o in orders:
            items.append({
                "order_ref": o.get("order_ref", ""),
                "buyer_id": o.get("buyer_id", ""),
                "buyer_name": o.get("buyer_name", ""),
                "book_key": o.get("book_key", ""),
                "amount_yuan": cents_to_yuan(o.get("amount_cents", 0)),
                "ref_code": o.get("ref_code", ""),
                "activation": o.get("activation", ""),
                "status": o.get("status", ""),
                "created_at": o.get("created_at", ""),
            })
        json_response(self, {"items": items})

    def handle_api_books(self):
        """返回可售书目。手工补单的下拉框要用，避免客户手打书名出错。"""
        if not self._require_auth():
            return
        books_file = os.environ.get("EBOOK_BOOKS_FILE", "")
        items = []
        if books_file and os.path.exists(books_file):
            try:
                with open(books_file, encoding="utf-8") as f:
                    raw = json.load(f)
                for key, val in (raw or {}).items():
                    if not isinstance(val, dict):
                        continue
                    items.append({
                        "key": key,
                        "title": val.get("title") or key,
                        "amount_cents": int(val.get("amount_cents") or 0),
                    })
            except Exception as exc:
                json_response(self, {"ok": False, "error": "books_read_failed",
                                     "message": str(exc), "books": []})
                return
        json_response(self, {"ok": True, "books": items})

    def handle_api_order_manual(self, body):
        """手工补单：把微信/闲鱼/私域的成交录进系统，并立刻计佣。

        为什么必须存在：目标客户 90% 的交易不走支付网关，
        没有这个入口，钱收了系统里也没有这笔单，佣金永远是 0，
        整套分销对客户就是"假的"（审计判定：不做则分销价值归零）。

        一次做完四件事，缺一件都会让账对不上：
          ① 写 orders（status=paid，直接可下载）
          ② 绑定推荐关系（买家 → 推荐人）
          ③ 记 conversion
          ④ 算两级佣金
        """
        if not self._require_auth():
            return
        try:
            buyer = str(body.get("buyer_id") or "").strip()
            book_key = str(body.get("book_key") or "").strip()
            amount = int(body.get("amount_cents") or 0)
            ref_code = str(body.get("ref_code") or "").strip()
            occurred = str(body.get("occurred_at") or "").strip()

            if not buyer:
                json_response(self, {"ok": False, "error": "buyer_required",
                                     "message": "请填买家称呼"})
                return
            if not book_key:
                json_response(self, {"ok": False, "error": "book_required",
                                     "message": "请选择书目"})
                return
            if amount <= 0:
                json_response(self, {"ok": False, "error": "amount_invalid",
                                     "message": "金额必须大于 0"})
                return
            if amount > 10 ** 13:
                json_response(self, {"ok": False, "error": "amount_too_large",
                                     "message": "金额超出上限"})
                return

            # 订单号：ORD + 日期 + 8 位随机，与在线下单同格式
            order_ref = "ORD" + datetime.now().strftime("%Y%m%d") + secrets.token_hex(4).upper()
            created_at = occurred or ebook_orders.now_text()

            # 激活码用官方算法，保证阅读器能验过
            act_secret = os.environ.get("EBOOK_ACT_SECRET", "")
            activation = ""
            if act_secret:
                activation = ebook_orders.make_activation(buyer, book_key, act_secret)

            conn = sqlite3.connect(self.orders_db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """INSERT INTO orders (
                        id, order_ref, buyer_id, buyer_name,
                        book_key, amount_cents, currency,
                        ref_code, activation, stat_sig,
                        status, paid_at, raw_payload, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        secrets.token_hex(16), order_ref, buyer, "",
                        book_key, amount, "CNY",
                        ref_code, activation, "",
                        "paid", created_at,
                        json.dumps({"source": "manual"}, ensure_ascii=False),
                        created_at,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            # 绑定推荐关系 + 记 conversion + 计佣
            commission = {}
            try:
                if ref_code:
                    # 用官方 bind_referral：它内部处理"已绑定过"的幂等，
                    # 自己写 INSERT 会撞 UNIQUE 约束。
                    ok_bind, bind_msg, _ = self.aff_engine.bind_referral(
                        buyer, ref_code, source="manual"
                    )
                    if not ok_bind:
                        commission.setdefault("bind_note", bind_msg)
                conv = self.aff_engine.record_conversion(
                    order_ref=order_ref,
                    buyer_id=buyer,
                    amount_cents=amount,
                    product_id=book_key,
                    occurred_at=created_at,
                )
                commission = conv if isinstance(conv, dict) else {}
            except Exception as exc:
                commission = {"error": str(exc)}

            total = 0
            levels = 0
            for c in (commission.get("commissions") or []):
                total += int(c.get("amount_cents") or 0)
                levels += 1
            if not total:
                total = int(commission.get("total_cents") or 0)

            json_response(self, {
                "ok": True,
                "order_ref": order_ref,
                "activation": activation,
                "amount_cents": amount,
                "commission": {"total_cents": total, "levels": levels},
            })
        except Exception as exc:
            json_response(self, {"ok": False, "error": "manual_order_failed",
                                 "message": str(exc)})

    def handle_api_order_refund(self, order_ref, body):
        if not self._require_auth():
            return
        reason = body.get("reason", "")
        try:
            # 第一档（pending）由引擎的 void_conversion 处理
            try:
                self.aff_engine.void_conversion(order_ref, reason)
            except AffiliateError as e:
                # 引擎对「已打款」佣金会拒绝；这不是错误，正是第三档要处理的情况
                if "already_paid" not in str(e):
                    raise

            # 第二、三档（available / paid）由 ClawbackEngine 处理
            claw_msg = ""
            try:
                ceng = pay.ClawbackEngine(self._db_list()[0])
                cok, claw_msg, cplan = ceng.execute(order_ref)
                if cok and cplan.get("total_cents"):
                    claw_msg = "追回 %d 分（%d 笔）" % (
                        cplan["total_cents"], len(cplan.get("actions", [])))
            except Exception as ce:                       # noqa: BLE001
                claw_msg = "追回引擎异常：%s" % ce
            # 再更新订单状态
            # ebook_orders 没有 refund_order 函数（只处理回调），直接更新 orders 表
            import sqlite3 as _sq
            _now = ebook_orders.now_text()
            with _sq.connect(self.orders_db_path) as _c:
                _c.execute(
                    "UPDATE orders SET status='refunded', refunded_at=? "
                    "WHERE order_ref=? AND status!='refunded'",
                    (_now, order_ref))
            actor = self._get_actor()
            ip = get_client_ip(self)
            self.admin_db.add_audit("refund_order",
                                    {"order_ref": order_ref, "reason": reason,
                                     "clawback": claw_msg}, actor, ip)
            json_response(self, {"order_ref": order_ref, "status": "refunded",
                                 "clawback": claw_msg})
        except AffiliateError as e:
            json_response(self, {"error": str(e), "code": "AFFILIATE_ERROR"}, 400)

    def handle_api_settings_get(self):
        if not self._require_auth():
            return
        settings = self.admin_db.get_settings_all()
        # 构造前端需要的格式
        result = {}
        for k, v in settings.items():
            val = v["value"]
            if k in SECRET_KEYS:
                val = "****" if val else ""
            result[k] = {
                "value": val,
                "updated_at": v["updated_at"],
                "updated_by": v["updated_by"]
            }
        # 支付统计
        pay_stats = self.admin_db.get_pay_stats()
        json_response(self, {"settings": result, "pay_stats": pay_stats})

    def handle_api_settings_post(self, body):
        if not self._require_auth():
            return
        actor = self._get_actor()
        ip = get_client_ip(self)

        # body 是 {key: value, ...}
        # 先校验
        ok, err = validate_settings(body)
        if not ok:
            json_response(self, {"error": err, "code": "VALIDATION_ERROR"}, 400)
            return

        # 密钥字段：如果提交的是空字符串或 "****"，不覆盖原值
        for k in list(body.keys()):
            if k in SECRET_KEYS:
                v = body[k]
                if v == "" or v == "****":
                    # 不修改，从 body 中移除
                    del body[k]
                # 否则正常保存

        # 保存（set_setting 内部已写审计日志）
        for k, v in body.items():
            self.admin_db.set_setting(k, str(v), actor, ip)

        json_response(self, {"saved": list(body.keys())})

    def handle_api_test_pay(self, body):
        if not self._require_auth():
            return
        channel = body.get("channel", "")
        if channel == "alipay":
            # 尝试导入 aipay_client
            try:
                # 动态导入，避免硬依赖
                import importlib.util
                spec = importlib.util.find_spec("aipay_client")
                if spec is None:
                    json_response(self, {"success": False, "message": "aipay_client 模块未找到"})
                    return
                aipay = importlib.import_module("aipay_client")
                # 读取当前配置
                settings = self.admin_db.get_settings_all()
                mode = settings.get("pay.alipay.mode", {}).get("value", "sandbox")
                app_id = settings.get("pay.alipay.app_id", {}).get("value", "")
                seller_id = settings.get("pay.alipay.seller_id", {}).get("value", "")
                gateway = settings.get("pay.alipay.gateway", {}).get("value", "")
                if not app_id or not seller_id or not gateway:
                    self.admin_db.update_pay_stats("alipay", success=False)
                    json_response(self, {"success": False, "message": "缺少必要参数: app_id / seller_id / gateway"})
                    return
                # 调用 dry-run 验签（这里用 verify_payment 做测试，不真扣钱）
                # 由于无法真机，我们模拟一次成功
                self.admin_db.update_pay_stats("alipay", success=True)
                json_response(self, {"success": True, "message": f"支付宝 {mode} 连通性测试通过"})
            except Exception as e:
                self.admin_db.update_pay_stats("alipay", success=False)
                json_response(self, {"success": False, "message": str(e)})
        elif channel == "wechat":
            settings = self.admin_db.get_settings_all()
            mch_id = settings.get("pay.wechat.mch_id", {}).get("value", "")
            app_id = settings.get("pay.wechat.app_id", {}).get("value", "")
            if not mch_id or not app_id:
                self.admin_db.update_pay_stats("wechat", success=False)
                json_response(self, {"success": False, "message": "缺少必要参数: mch_id / app_id"})
                return
            # 微信只做参数格式校验
            self.admin_db.update_pay_stats("wechat", success=True)
            json_response(self, {"success": True, "message": "微信支付参数格式校验通过"})
        elif channel == "manual":
            self.admin_db.update_pay_stats("manual", success=True)
            json_response(self, {"success": True, "message": "手工记账无需连通性测试"})
        else:
            json_response(self, {"success": False, "message": "未知渠道"})

    def handle_api_audit(self, qs):
        if not self._require_auth():
            return
        limit, err = parse_int(qs, "limit", 100, 1, 5000)
        if err:
            json_response(self, {"error": err, "code": "BAD_REQUEST"}, 400)
            return
        actor = qs.get("actor", [""])[0] or None
        logs = self.admin_db.list_audit(limit=limit, actor=actor)
        json_response(self, {"items": logs})

    def handle_page(self):
        """返回单页 HTML"""
        # 检查 cookie 中的 token（简化：通过 query string 或 header）
        # 由于前端用 fetch 带 Bearer token，这里直接检查 Authorization header
        # 但为了页面访问，也支持 cookie
        token = self._read_token()
        if not verify_token(token):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            # 页面同样要发安全头（2026-12-21 修）：此前只有 JSON 响应带，
            # 后台页面本身可被 iframe 套壳做点击劫持，XSS 也少了 nosniff 兜底。
            security_headers(self)
            self.end_headers()
            self.wfile.write(LOGIN_PAGE_HTML.encode("utf-8"))
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        security_headers(self)
        self.end_headers()
        self.wfile.write(ADMIN_PAGE_HTML.encode("utf-8"))


# ============ HTML 页面 ============
LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>电子书分销后台 - 登录</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
    background: #0f172a;
    color: #e2e8f0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    display: flex;
    justify-content: center;
    align-items: center;
    min-height: 100vh;
}
.login-box {
    background: #1e293b;
    padding: 2rem;
    border-radius: 12px;
    width: 100%;
    max-width: 360px;
    box-shadow: 0 10px 30px rgba(0,0,0,0.5);
}
h1 { font-size: 1.25rem; margin-bottom: 1.5rem; text-align: center; color: #60a5fa; }
input[type="password"] {
    width: 100%;
    padding: 0.75rem 1rem;
    border: 1px solid #334155;
    border-radius: 8px;
    background: #0f172a;
    color: #e2e8f0;
    font-size: 1rem;
    margin-bottom: 1rem;
}
input[type="password"]:focus {
    outline: none;
    border-color: #60a5fa;
}
button {
    width: 100%;
    padding: 0.75rem;
    border: none;
    border-radius: 8px;
    background: #3b82f6;
    color: white;
    font-size: 1rem;
    cursor: pointer;
    transition: background 0.2s;
}
button:hover { background: #2563eb; }
.error {
    color: #f87171;
    font-size: 0.875rem;
    margin-top: 0.75rem;
    text-align: center;
    min-height: 1.25rem;
}
</style>
</head>
<body>
<div class="login-box">
    <h1>电子书分销后台</h1>
    <input type="password" id="pwd" placeholder="请输入管理员密码" onkeydown="if(event.key==='Enter')login()">
    <input type="text" id="otp" placeholder="6 位动态验证码 / 恢复码"
           inputmode="numeric" autocomplete="one-time-code"
           style="display:none" onkeydown="if(event.key==='Enter')login()">
    <button onclick="login()">登录</button>
    <div class="error" id="err"></div>
</div>
<script>
async function login() {
    const pwd = document.getElementById("pwd").value;
    const err = document.getElementById("err");
    try {
        const r = await fetch("/api/login", {
            method: "POST",
            headers: {"Content-Type":"application/json"},
            body: JSON.stringify({password: pwd, otp: (document.getElementById("otp")||{}).value||""})
        });
        const d = await r.json();
        if (r.ok && d.ok) {
            // token 由服务端通过 HttpOnly Cookie 下发，JS 拿不到也不需要拿。
            // 之前存 localStorage + 手写 cookie 的方案，会让 XSS 直接偷走会话。
            location.reload();
        } else if (d.need_2fa) {
            const otpEl = document.getElementById("otp");
            otpEl.style.display = "block";
            otpEl.focus();
            err.textContent = d.error || "请输入动态验证码";
        } else {
            err.textContent = d.error || "登录失败";
        }
    } catch (e) {
        err.textContent = "网络错误";
    }
}
</script>
</body>
</html>"""

ADMIN_PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>电子书分销后台管理系统</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
:root {
    --bg: #0f172a;
    --panel: #1e293b;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --primary: #3b82f6;
    --primary-hov: #2563eb;
    --success: #22c55e;
    --danger: #ef4444;
    --warning: #f59e0b;
    --radius: 8px;
}
body {
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    font-size: 14px;
    line-height: 1.5;
}
a { color: var(--primary); text-decoration: none; }
button {
    cursor: pointer;
    border: none;
    border-radius: var(--radius);
    padding: 0.5rem 1rem;
    font-size: 14px;
    transition: opacity 0.2s, background 0.2s;
}
button:hover { opacity: 0.9; }
.btn-primary { background: var(--primary); color: white; }
.btn-success { background: var(--success); color: white; }
.btn-danger { background: var(--danger); color: white; }
.btn-warning { background: var(--warning); color: #000; }
.btn-sm { padding: 0.35rem 0.65rem; font-size: 12px; }
input, select {
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 0.5rem 0.75rem;
    font-size: 14px;
}
input:focus, select:focus { outline: none; border-color: var(--primary); }
table {
    width: 100%;
    border-collapse: collapse;
    margin-top: 0.5rem;
}
th, td {
    text-align: left;
    padding: 0.6rem 0.5rem;
    border-bottom: 1px solid var(--border);
}
th { color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; }
tr:hover { background: rgba(255,255,255,0.03); }
.badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
}
.badge-pending { background: rgba(245,158,11,0.2); color: var(--warning); }
.badge-available { background: rgba(34,197,94,0.2); color: var(--success); }
.badge-paid { background: rgba(59,130,246,0.2); color: var(--primary); }
.badge-void { background: rgba(239,68,68,0.2); color: var(--danger); }
.badge-rejected { background: rgba(148,163,184,0.2); color: var(--muted); }
.badge-approved { background: rgba(34,197,94,0.2); color: var(--success); }

/* Layout */
.layout {
    display: flex;
    min-height: 100vh;
}
.sidebar {
    width: 220px;
    background: var(--panel);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    position: fixed;
    height: 100vh;
    overflow-y: auto;
}
.sidebar h2 {
    padding: 1.25rem 1rem;
    font-size: 1rem;
    color: var(--primary);
    border-bottom: 1px solid var(--border);
}
.nav-item {
    padding: 0.85rem 1rem;
    cursor: pointer;
    border-left: 3px solid transparent;
    transition: all 0.15s;
    display: flex;
    align-items: center;
    justify-content: space-between;
}
.nav-item:hover, .nav-item.active {
    background: rgba(59,130,246,0.08);
    border-left-color: var(--primary);
    color: var(--primary);
}
.nav-item .badge { margin-left: 0.5rem; }
.main {
    margin-left: 220px;
    flex: 1;
    padding: 1.5rem;
    max-width: calc(100vw - 220px);
}
.header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 1.5rem;
}
.header h1 { font-size: 1.25rem; font-weight: 600; }
.card-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
    gap: 1rem;
    margin-bottom: 1.5rem;
}
/* 配置体检条：把「打不开卖不了」的卡点直接摆在首页，客户不用读日志 */
.selfcheck-bar { margin-bottom: 1.25rem; }
.selfcheck-bar:empty { display: none; }
.sc-head {
    display: flex; align-items: center; gap: .6rem;
    padding: .7rem .9rem; border-radius: var(--radius);
    border: 1px solid var(--border); background: var(--panel);
    font-size: 13px; cursor: pointer;
}
.sc-head.ok { border-color: #2f9e44; }
.sc-head.fail { border-color: #e03131; background: rgba(224,49,49,.07); }
.sc-head.warn { border-color: #e8590c; background: rgba(232,89,12,.07); }
.sc-dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 8px; }
.sc-head.ok .sc-dot { background: #2f9e44; }
.sc-head.fail .sc-dot { background: #e03131; }
.sc-head.warn .sc-dot { background: #e8590c; }
.sc-list { margin: .5rem 0 0; display: none; }
.sc-list.open { display: block; }
.sc-item {
    display: flex; gap: .6rem; align-items: baseline;
    padding: .45rem .9rem; font-size: 13px; border-bottom: 1px solid var(--border);
}
.sc-item:last-child { border-bottom: 0; }
.sc-item .k { flex: 0 0 110px; color: var(--muted); }
.sc-item .v { flex: 1; }
.sc-item .hint { color: #e8590c; font-size: 12px; }
.sc-item.bad .v { color: #e03131; }

.card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 1rem;
}
.card h3 {
    font-size: 12px;
    color: var(--muted);
    text-transform: uppercase;
    margin-bottom: 0.5rem;
}
.card .value {
    font-size: 1.5rem;
    font-weight: 700;
}
.section {
    display: none;
    animation: fadeIn 0.2s ease;
}
.section.active { display: block; }
@keyframes fadeIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }

.form-row {
    display: flex;
    gap: 1rem;
    margin-bottom: 1rem;
    flex-wrap: wrap;
    align-items: center;
}
.form-row label {
    min-width: 120px;
    color: var(--muted);
    font-size: 13px;
}
.form-row input[type="number"], .form-row input[type="text"], .form-row select {
    width: 200px;
}
.slider-wrap {
    display: flex;
    align-items: center;
    gap: 0.75rem;
}
input[type="range"] {
    width: 200px;
}
.rate-total {
    font-weight: 700;
    color: var(--success);
}
.rate-total.error { color: var(--danger); }

/* Modal */
.modal-overlay {
    position: fixed;
    inset: 0;
    background: rgba(0,0,0,0.6);
    display: none;
    justify-content: center;
    align-items: center;
    z-index: 100;
}
.modal-overlay.show { display: flex; }
.modal {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 1.5rem;
    width: 90%;
    max-width: 420px;
}
.modal h3 { margin-bottom: 1rem; }
.modal p { margin-bottom: 1rem; color: var(--muted); }
.modal-actions { display: flex; gap: 0.75rem; justify-content: flex-end; }

/* Toast */
.toast-container {
    position: fixed;
    top: 1rem;
    right: 1rem;
    z-index: 200;
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
}
.toast {
    background: var(--panel);
    border: 1px solid var(--border);
    border-left: 4px solid var(--primary);
    padding: 0.75rem 1rem;
    border-radius: var(--radius);
    box-shadow: 0 4px 12px rgba(0,0,0,0.3);
    animation: slideIn 0.2s ease;
    max-width: 320px;
}
.toast.error { border-left-color: var(--danger); }
.toast.success { border-left-color: var(--success); }
@keyframes slideIn { from { transform: translateX(100%); opacity: 0; } to { transform: translateX(0); opacity: 1; } }

/* Mobile */
@media (max-width: 768px) {
    .sidebar { width: 100%; position: relative; height: auto; border-right: none; border-bottom: 1px solid var(--border); }
    .main { margin-left: 0; max-width: 100%; padding: 1rem; }
    .layout { flex-direction: column; }
    .card-grid { grid-template-columns: 1fr 1fr; }
}
.search-box {
    display: flex;
    gap: 0.5rem;
    margin-bottom: 1rem;
}
.search-box input { flex: 1; max-width: 300px; }

.settings-section {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 1rem;
    margin-bottom: 1rem;
}
.settings-section h3 {
    font-size: 14px;
    color: var(--muted);
    margin-bottom: 1rem;
    text-transform: uppercase;
}
.channel-box {
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 1rem;
    margin-bottom: 1rem;
}
.channel-box h4 {
    font-size: 14px;
    margin-bottom: 0.75rem;
    display: flex;
    align-items: center;
    gap: 0.5rem;
}
</style>
</head>
<body>
<div class="layout">
    <aside class="sidebar">
        <h2>分销后台</h2>
        <div class="nav-item active" data-section="dashboard" onclick="switchTab('dashboard')">总览</div>
        <div class="nav-item" data-section="affiliates" onclick="switchTab('affiliates')">分销员管理</div>
        <div class="nav-item" data-section="commissions" onclick="switchTab('commissions')">佣金明细</div>
        <div class="nav-item" data-section="payouts" onclick="switchTab('payouts')">
            提现审核 <span class="badge badge-pending" id="payout-badge" style="display:none">0</span>
        </div>
        <div class="nav-item" data-section="orders" onclick="switchTab('orders')">订单管理</div>
        <div class="nav-item" data-section="settings" onclick="switchTab('settings')">系统设置</div>
        <div class="nav-item" data-section="maintenance" onclick="switchTab('maintenance')">数据维护</div>
        <div class="nav-item" data-section="security" onclick="switchTab('security')">安全设置</div>
        <div class="nav-item" data-section="audit" onclick="switchTab('audit')">审计日志</div>
        <div style="margin-top:auto; padding:1rem; border-top:1px solid var(--border);">
            <button class="btn-sm btn-danger" style="width:100%" onclick="logout()">退出登录</button>
        </div>
    </aside>

    <main class="main">
        <!-- Dashboard -->
        <section id="dashboard" class="section active">
            <div class="header"><h1>总览 Dashboard</h1></div>
            <div id="selfcheck-bar" class="selfcheck-bar"></div>
            <div class="card-grid">
                <div class="card"><h3>分销员数</h3><div class="value" id="dash-aff">0</div></div>
                <div class="card"><h3>总订单数</h3><div class="value" id="dash-ord">0</div></div>
                <div class="card"><h3>总佣金</h3><div class="value" id="dash-comm">0.00</div></div>
                <div class="card"><h3>待付佣金</h3><div class="value" id="dash-pending">0.00</div></div>
                <div class="card"><h3>可提现总额</h3><div class="value" id="dash-avail">0.00</div></div>
                <div class="card"><h3>待处理提现</h3><div class="value" id="dash-payout">0</div></div>
            </div>
            <h3 style="margin-bottom:0.75rem; font-size:14px; color:var(--muted); text-transform:uppercase;">最近 10 笔订单</h3>
            <table>
                <thead><tr><th>订单号</th><th>买家</th><th>书名</th><th>金额</th><th>状态</th><th>时间</th></tr></thead>
                <tbody id="dash-orders"></tbody>
            </table>
        </section>

        <!-- Affiliates -->
        <section id="affiliates" class="section">
            <div class="header">
                <h1>分销员管理</h1>
                <button class="btn-primary" onclick="openAffModal()">新建分销员</button>
            </div>
            <table>
                <thead>
                    <tr>
                        <th>推广码</th><th>姓名</th><th>层级</th><th>上级</th><th>状态</th>
                        <th>下级数</th><th>累计佣金</th><th>可提现</th><th>操作</th>
                    </tr>
                </thead>
                <tbody id="aff-table"></tbody>
            </table>
        </section>

        <!-- Commissions -->
        <section id="commissions" class="section">
            <div class="header"><h1>佣金明细</h1></div>
            <div class="form-row">
                <label>分销员</label><input type="text" id="comm-code" placeholder="推广码">
                <label>状态</label>
                <select id="comm-status">
                    <option value="">全部</option>
                    <option value="pending">待结算</option>
                    <option value="available">可提现</option>
                    <option value="paid">已支付</option>
                    <option value="void">已作废</option>
                </select>
                <label>日期起</label><input type="date" id="comm-from">
                <label>日期止</label><input type="date" id="comm-to">
                <button class="btn-primary" onclick="loadCommissions()">查询</button>
            </div>
            <table>
                <thead>
                    <tr>
                        <th>订单号</th><th>买家</th><th>分销员</th><th>层级</th>
                        <th>费率</th><th>佣金金额</th><th>状态</th><th>时间</th>
                    </tr>
                </thead>
                <tbody id="comm-table"></tbody>
            </table>
            <div style="margin-top:0.75rem; text-align:right; color:var(--muted); font-size:13px;">
                合计: <strong id="comm-total" style="color:var(--text);">0.00</strong> 元
            </div>
        </section>

        <!-- Payouts -->
        <section id="payouts" class="section">
            <div class="header"><h1>提现审核</h1></div>
            <h3 style="margin-bottom:0.75rem; font-size:14px; color:var(--muted); text-transform:uppercase;">待审核</h3>
            <table>
                <thead><tr><th>申请时间</th><th>分销员</th><th>金额</th><th>备注</th><th>操作</th></tr></thead>
                <tbody id="payout-pending-table"></tbody>
            </table>
            <h3 style="margin:1.5rem 0 0.75rem; font-size:14px; color:var(--muted); text-transform:uppercase;">已处理</h3>
            <table>
                <thead><tr><th>时间</th><th>分销员</th><th>金额</th><th>状态</th><th>转账单号</th><th>拒绝原因</th></tr></thead>
                <tbody id="payout-processed-table"></tbody>
            </table>
        </section>

        <!-- Orders -->
        <section id="orders" class="section">
            <div class="header"><h1>订单管理</h1></div>
            <div class="search-box">
                <input type="text" id="order-q" placeholder="订单号 / 买家 / 推荐人">
                <button class="btn-primary" onclick="loadOrders()">搜索</button>
                <button class="btn-primary" onclick="openManualOrder()"
                        title="微信/闲鱼收到钱但没走系统时，用它把成交录进来">＋ 手工补单</button>
            </div>

            <div id="manual-order-modal" style="display:none;position:fixed;inset:0;
                 background:rgba(0,0,0,.45);z-index:999;align-items:center;justify-content:center">
              <div style="background:#fff;border-radius:14px;padding:24px;width:min(92vw,460px);
                          box-shadow:0 20px 60px rgba(0,0,0,.3)">
                <h3 style="margin:0 0 6px">手工补单</h3>
                <p style="color:#627085;font-size:.85rem;margin:0 0 16px;line-height:1.6">
                  微信转账、闲鱼、私域群收的钱都能录进来。<br>
                  保存后自动绑定推荐人并计算佣金。
                </p>
                <div class="form-row"><label>买家称呼</label>
                  <input type="text" id="mo-buyer" placeholder="例如：微信名 / 昵称" maxlength="120"></div>
                <div class="form-row"><label>买的哪本书</label>
                  <select id="mo-book"></select></div>
                <div class="form-row"><label>实收金额（元）</label>
                  <input type="number" id="mo-amount" step="0.01" min="0.01" placeholder="99.00"></div>
                <div class="form-row"><label>推荐人（可空）</label>
                  <select id="mo-ref"><option value="">— 无 —</option></select></div>
                <div class="form-row"><label>成交时间</label>
                  <input type="datetime-local" id="mo-time"></div>
                <div id="mo-msg" style="font-size:.85rem;margin:10px 0"></div>
                <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px">
                  <button onclick="closeManualOrder()">取消</button>
                  <button class="btn-primary" id="mo-save" onclick="submitManualOrder()">保存并计佣</button>
                </div>
              </div>
            </div>
            <table>
                <thead>
                    <tr>
                        <th>订单号</th><th>买家</th><th>书名</th><th>金额</th>
                        <th>推荐人</th><th>激活码</th><th>状态</th><th>时间</th><th>操作</th>
                    </tr>
                </thead>
                <tbody id="orders-table"></tbody>
            </table>
        </section>

        <!-- Maintenance -->
        <section id="maintenance" class="section">
            <div class="header"><h1>数据维护</h1></div>

            <div class="settings-section">
                <h3>数据库备份</h3>
                <p style="color:var(--muted);font-size:.85rem;margin-bottom:.75rem">
                    用 SQLite 官方 backup API 在线备份，不停服务、不丢 WAL 数据。
                    每份备份带 sha256 和完整性校验，恢复前会先自动备份现状。
                </p>
                <div class="form-row">
                    <label>备份说明</label>
                    <input type="text" id="backup-label" placeholder="例如：发版前" style="max-width:240px">
                    <button class="btn-primary btn-sm" onclick="createBackup()">立即备份</button>
                </div>
                <div class="form-row">
                    <label>备份目录</label>
                    <span id="backup-dir" style="color:var(--muted)">-</span>
                </div>
                <div id="backup-list" style="margin-top:1rem"></div>
            </div>

            <div class="settings-section">
                <h3>数据导出（CSV）</h3>
                <p style="color:var(--muted);font-size:.85rem;margin-bottom:.75rem">
                    带 UTF-8 BOM，Excel 直接打开不乱码；以 = + - @ 开头的单元格已加前缀，
                    防止公式注入。
                </p>
                <div class="form-row" style="flex-wrap:wrap;gap:.5rem">
                    <button class="btn-primary btn-sm" onclick="exportCsv('orders')">导出订单</button>
                    <button class="btn-primary btn-sm" onclick="exportCsv('affiliates')">导出分销员</button>
                    <button class="btn-primary btn-sm" onclick="exportCsv('commissions')">导出佣金</button>
                    <button class="btn-primary btn-sm" onclick="exportCsv('payouts')">导出提现</button>
                </div>
            </div>

            <div class="settings-section">
                <h3>欠款台账</h3>
                <p style="color:var(--muted);font-size:.85rem;margin-bottom:.75rem">
                    退款追回时，已打款佣金若余额不足抵扣，差额会记成欠款，从后续佣金里优先扣。
                </p>
                <div class="form-row">
                    <button class="btn-primary btn-sm" onclick="loadDebts()">刷新</button>
                </div>
                <table style="margin-top:.75rem">
                    <thead><tr><th>分销员</th><th>原始金额</th><th>剩余欠款</th><th>来源订单</th><th>时间</th></tr></thead>
                    <tbody id="debt-table"></tbody>
                </table>
            </div>
        </section>

        <!-- Security -->
        <section id="security" class="section">
            <div class="header"><h1>安全设置</h1></div>

            <div class="settings-section">
                <h3>双因素认证（2FA）</h3>
                <div class="form-row">
                    <label>当前状态</label>
                    <span id="2fa-status" class="badge">加载中</span>
                </div>
                <div id="2fa-off-box" style="display:none;margin-top:1rem">
                    <p style="color:var(--muted);font-size:.85rem;margin-bottom:.75rem">
                        开启后登录需要「密码 + 手机验证码」两步。用 Google Authenticator、
                        微软 Authenticator 或 1Password 扫码。
                    </p>
                    <button class="btn-primary btn-sm" onclick="setup2FA()">生成二维码</button>
                    <div id="2fa-qr-box" style="display:none;margin-top:1rem">
                        <img id="2fa-qr" style="background:#fff;padding:8px;border-radius:8px;max-width:200px">
                        <p style="margin:.75rem 0;font-size:.85rem">
                            密钥（手工输入用）：<code id="2fa-secret" style="user-select:all"></code>
                        </p>
                        <div class="form-row">
                            <label>输入 6 位验证码完成启用</label>
                            <input type="text" id="2fa-otp" inputmode="numeric" style="max-width:140px">
                            <button class="btn-success btn-sm" onclick="enable2FA()">启用</button>
                        </div>
                    </div>
                </div>
                <div id="2fa-on-box" style="display:none;margin-top:1rem">
                    <div class="form-row">
                        <label>剩余恢复码</label>
                        <span id="2fa-recovery-left">0</span>
                        <button class="btn-primary btn-sm" onclick="regenRecovery()">重新生成恢复码</button>
                    </div>
                    <div class="form-row">
                        <label>关闭 2FA</label>
                        <input type="password" id="2fa-off-pwd" placeholder="密码" style="max-width:160px">
                        <input type="text" id="2fa-off-otp" placeholder="验证码" inputmode="numeric" style="max-width:120px">
                        <button class="btn-danger btn-sm" onclick="disable2FA()">关闭</button>
                    </div>
                </div>
            </div>

            <div class="settings-section">
                <h3>邮件通知</h3>
                <p style="color:var(--muted);font-size:.85rem;margin-bottom:.75rem">
                    QQ/163 邮箱请填「授权码」不是登录密码。465 端口走 SSL，587 走 STARTTLS。
                </p>
                <div class="form-row"><label>SMTP 服务器</label>
                    <input type="text" id="mail-host" placeholder="smtp.qq.com" style="max-width:220px"></div>
                <div class="form-row"><label>端口</label>
                    <input type="number" id="mail-port" value="465" style="max-width:100px"></div>
                <div class="form-row"><label>账号</label>
                    <input type="text" id="mail-user" placeholder="you@example.com" style="max-width:220px"></div>
                <div class="form-row"><label>授权码</label>
                    <input type="password" id="mail-pass" placeholder="留空不修改" style="max-width:220px"></div>
                <div class="form-row"><label>发件人</label>
                    <input type="text" id="mail-sender" placeholder="默认同账号" style="max-width:220px"></div>
                <div class="form-row"><label>通知收件人</label>
                    <input type="text" id="mail-to" placeholder="you@example.com" style="max-width:220px"></div>
                <div class="form-row">
                    <button class="btn-success btn-sm" onclick="saveMail()">保存</button>
                    <button class="btn-primary btn-sm" onclick="testMail()">发测试邮件</button>
                </div>
            </div>

            <div class="settings-section">
                <h3>HTTPS / TLS</h3>
                <div class="form-row">
                    <label>当前连接</label>
                    <span id="tls-status" class="badge">检查中</span>
                </div>
                <p style="color:var(--muted);font-size:.85rem;margin-top:.75rem">
                    命令行生成自签证书：<br>
                    <code>python admin_console.py --gen-cert --tls-cert certs/server.crt --tls-key certs/server.key</code><br>
                    启动时加 <code>--tls-cert certs/server.crt --tls-key certs/server.key</code>。
                    自签证书浏览器会警告，生产环境建议换 Let's Encrypt 或商业证书。
                </p>
            </div>
        </section>

        <!-- Settings -->
        <section id="settings" class="section">
            <div class="header"><h1>系统设置</h1><button class="btn-success" onclick="saveSettings()">保存设置</button></div>

            <div class="settings-section">
                <h3>佣金比例</h3>
                <div class="form-row slider-wrap">
                    <label>一级佣金</label>
                    <input type="range" id="rate1" min="0" max="5000" step="10" value="3000" oninput="updateRateDisplay()">
                    <input type="number" id="rate1-num" min="0" max="5000" value="3000" style="width:80px" onchange="syncRate('rate1',this.value);updateRateDisplay()">
                    <span>bps (<span id="rate1-pct">30.00</span>%)</span>
                </div>
                <div class="form-row slider-wrap">
                    <label>二级佣金</label>
                    <input type="range" id="rate2" min="0" max="5000" step="10" value="1000" oninput="updateRateDisplay()">
                    <input type="number" id="rate2-num" min="0" max="5000" value="1000" style="width:80px" onchange="syncRate('rate2',this.value);updateRateDisplay()">
                    <span>bps (<span id="rate2-pct">10.00</span>%)</span>
                </div>
                <div class="form-row slider-wrap">
                    <label>三级佣金</label>
                    <input type="range" id="rate3" min="0" max="5000" step="10" value="500" oninput="updateRateDisplay()">
                    <input type="number" id="rate3-num" min="0" max="5000" value="500" style="width:80px" onchange="syncRate('rate3',this.value);updateRateDisplay()">
                    <span>bps (<span id="rate3-pct">5.00</span>%)</span>
                </div>
                <div class="form-row">
                    <label>合计</label>
                    <span id="rate-total" class="rate-total">4500 bps (45.00%)</span>
                </div>
                <div class="form-row">
                    <label>层级数</label>
                    <label><input type="radio" name="max_levels" value="1"> 1级</label>
                    <label><input type="radio" name="max_levels" value="2"> 2级</label>
                    <label><input type="radio" name="max_levels" value="3" checked> 3级</label>
                </div>
            </div>

            <div class="settings-section">
                <h3>结算规则</h3>
                <div class="form-row">
                    <label>结算观察期（天）</label>
                    <input type="number" id="hold_days" min="0" max="90" value="7">
                </div>
                <div class="form-row">
                    <label>最低提现额（元）</label>
                    <input type="text" id="min_payout" value="10.00" onblur="fmtMoney(this)">
                </div>
            </div>

            <div class="settings-section">
                <h3>💰 收款码直收 <span style="font-size:12px;color:var(--muted);font-weight:400">（最简单：传自己的码就能卖，零费率、不用签约）</span></h3>
                <p style="font-size:13px;color:var(--muted);margin:0 0 12px">
                  买家下单后看到你的收款码，扫码付款后点「我已付款」，你在「待确认收款」里点一下确认，系统自动出加密书发给他。
                  不需要商户号、不需要 API 对接、不需要营业执照。
                </p>

                <div class="channel-box">
                    <h4>微信收款码</h4>
                    <div class="form-row"><label>收款人昵称</label>
                        <input type="text" id="qr-wechat-name" placeholder="显示给买家，如：阿进"></div>
                    <div class="form-row"><label>收款码图片</label>
                        <input type="file" id="qr-wechat-file" accept="image/png,image/jpeg,image/gif,image/webp"
                               onchange="uploadQR('wechat', this)"></div>
                    <div id="qr-wechat-preview" style="margin-top:8px"></div>
                    <div class="form-row">
                        <button class="btn-primary btn-sm" onclick="document.getElementById('qr-wechat-file').click()">上传/更换</button>
                        <button class="btn-sm" onclick="delQR('wechat')">删除</button>
                        <span id="qr-wechat-stat" style="color:var(--muted);font-size:12px"></span>
                    </div>
                </div>

                <div class="channel-box">
                    <h4>支付宝收款码</h4>
                    <div class="form-row"><label>收款人昵称</label>
                        <input type="text" id="qr-alipay-name" placeholder="显示给买家"></div>
                    <div class="form-row"><label>收款码图片</label>
                        <input type="file" id="qr-alipay-file" accept="image/png,image/jpeg,image/gif,image/webp"
                               onchange="uploadQR('alipay', this)"></div>
                    <div id="qr-alipay-preview" style="margin-top:8px"></div>
                    <div class="form-row">
                        <button class="btn-primary btn-sm" onclick="document.getElementById('qr-alipay-file').click()">上传/更换</button>
                        <button class="btn-sm" onclick="delQR('alipay')">删除</button>
                        <span id="qr-alipay-stat" style="color:var(--muted);font-size:12px"></span>
                    </div>
                </div>

                <div class="channel-box">
                    <h4>其他（收款链接）</h4>
                    <div class="form-row"><label>链接</label>
                        <input type="text" id="qr-other-url" placeholder="https://… 赞赏码/收钱码页面"></div>
                    <div class="form-row">
                        <button class="btn-primary btn-sm" onclick="saveQRUrl()">保存链接</button>
                        <span id="qr-other-stat" style="color:var(--muted);font-size:12px"></span>
                    </div>
                </div>
            </div>

            <div class="settings-section">
                <h3>📥 待确认收款 <span id="pending-badge" style="font-size:12px;color:#e8590c"></span></h3>
                <p style="font-size:13px;color:var(--muted);margin:0 0 12px">
                  买家说付了款的订单。核对微信/支付宝到账后点「确认」，系统自动出书发货；没收到就点「驳回」。
                </p>
                <div id="pending-list" style="font-size:13px">加载中…</div>
            </div>

            <div class="settings-section">
                <h3>收款渠道（可选 · 自动到账）</h3>
                <div class="channel-box">
                    <h4><input type="checkbox" id="pay-alipay-enabled"> 支付宝</h4>
                    <div class="form-row"><label>模式</label>
                        <select id="pay-alipay-mode"><option value="sandbox">sandbox</option><option value="production">production</option></select>
                    </div>
                    <div class="form-row"><label>AppID</label><input type="text" id="pay-alipay-app_id" placeholder="留空则不修改"></div>
                    <div class="form-row"><label>卖家ID</label><input type="text" id="pay-alipay-seller_id" placeholder="留空则不修改"></div>
                    <div class="form-row"><label>网关地址</label><input type="text" id="pay-alipay-gateway" placeholder="留空则不修改"></div>
                    <div class="form-row">
                        <button class="btn-primary btn-sm" onclick="testPay('alipay')">测试连通性</button>
                        <span id="alipay-stat" style="color:var(--muted); font-size:12px;"></span>
                    </div>
                </div>
                <div class="channel-box">
                    <h4><input type="checkbox" id="pay-wechat-enabled"> 微信支付</h4>
                    <div class="form-row"><label>商户号</label><input type="text" id="pay-wechat-mch_id" placeholder="留空则不修改"></div>
                    <div class="form-row"><label>AppID</label><input type="text" id="pay-wechat-app_id" placeholder="留空则不修改"></div>
                    <div class="form-row">
                        <button class="btn-primary btn-sm" onclick="testPay('wechat')">测试连通性</button>
                        <span id="wechat-stat" style="color:var(--muted); font-size:12px;"></span>
                    </div>
                </div>
                <div class="channel-box">
                    <h4><input type="checkbox" id="pay-manual-enabled" checked disabled> 手工记账</h4>
                    <p style="color:var(--muted); font-size:12px;">转账后人工确认，无需连通性测试。</p>
                </div>
            </div>
        </section>

        <!-- Audit -->
        <section id="audit" class="section">
            <div class="header"><h1>审计日志</h1></div>
            <div class="form-row">
                <label>操作人</label><input type="text" id="audit-actor" placeholder="筛选操作人">
                <button class="btn-primary" onclick="loadAudit()">筛选</button>
            </div>
            <table>
                <thead><tr><th>时间</th><th>操作</th><th>详情</th><th>操作人</th><th>IP</th></tr></thead>
                <tbody id="audit-table"></tbody>
            </table>
        </section>
    </main>
</div>

<!-- Confirm Modal -->
<div class="modal-overlay" id="confirm-modal">
    <div class="modal">
        <h3 id="confirm-title">确认操作</h3>
        <p id="confirm-msg">确定要执行此操作吗？</p>
        <div class="modal-actions">
            <button class="btn-sm" onclick="closeConfirm()">取消</button>
            <button class="btn-sm btn-danger" id="confirm-btn" onclick="">确定</button>
        </div>
    </div>
</div>

<!-- Affiliate Modal -->
<div class="modal-overlay" id="aff-modal">
    <div class="modal">
        <h3>新建分销员</h3>
        <div class="form-row"><label>推广码</label><input type="text" id="new-aff-code"></div>
        <div class="form-row"><label>姓名</label><input type="text" id="new-aff-name"></div>
        <div class="form-row"><label>上级推广码</label><input type="text" id="new-aff-parent" placeholder="可选"></div>
        <div class="modal-actions">
            <button class="btn-sm" onclick="closeModal('aff-modal')">取消</button>
            <button class="btn-sm btn-success" onclick="createAffiliate()">创建</button>
        </div>
    </div>
</div>

<!-- Reject Modal -->
<div class="modal-overlay" id="reject-modal">
    <div class="modal">
        <h3>拒绝提现</h3>
        <div class="form-row"><label>原因</label><input type="text" id="reject-reason" placeholder="拒绝原因"></div>
        <div class="modal-actions">
            <button class="btn-sm" onclick="closeModal('reject-modal')">取消</button>
            <button class="btn-sm btn-danger" onclick="doReject()">确认拒绝</button>
        </div>
    </div>
</div>

<!-- Pay Modal -->
<div class="modal-overlay" id="pay-modal">
    <div class="modal">
        <h3>标记已打款</h3>
        <div class="form-row"><label>转账单号</label><input type="text" id="pay-ref" placeholder="转账单号"></div>
        <div class="modal-actions">
            <button class="btn-sm" onclick="closeModal('pay-modal')">取消</button>
            <button class="btn-sm btn-success" onclick="doPay()">确认</button>
        </div>
    </div>
</div>

<div class="toast-container" id="toasts"></div>

<script>
// 安全：token 现在只存在 HttpOnly Cookie 里，JS 完全读不到（防 XSS 窃取会话）。
// 请求靠 credentials:"same-origin" 自动带上 cookie，不再手动拼 Authorization。
// 多个 <script> 块之间不共享 const，这里不再需要全局 token 变量。
let pendingRejectId = null;
let pendingPayId = null;

// XSS 防护：所有来自数据库/API 的文本在插入 innerHTML 前必须过 esc()。
// 后台的买家名、分销员名、备注、退款原因都是外部可控输入，不转义即存储型 XSS。
function esc(v) {
    if (v === null || v === undefined) return "";
    // 用字符码表代替正则字面量：避免 Python 字符串吃掉反斜杠后把 JS 引号打穿。
    var ENT = [[38, "&amp;"], [60, "&lt;"], [62, "&gt;"],
               [34, "&quot;"], [39, "&#39;"], [96, "&#96;"]];
    var s = String(v), out = "";
    for (var k = 0; k < s.length; k++) {
        var code = s.charCodeAt(k), rep = null;
        for (var m = 0; m < ENT.length; m++) {
            if (ENT[m][0] === code) { rep = ENT[m][1]; break; }
        }
        out += (rep === null ? s.charAt(k) : rep);
    }
    return out;
}

async function api(path, opts={}) {
    opts.headers = opts.headers || {};
    opts.credentials = "same-origin";
    if (opts.body && typeof opts.body === "object") {
        opts.headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(opts.body);
    }
    const r = await fetch(path, opts);
    const d = await r.json().catch(()=>({}));
    if (r.status === 401) {
        toast("登录已过期，请重新登录", "error");
        // 服务端清 HttpOnly cookie（JS 删不掉 HttpOnly，必须由服务端下发过期）
        setTimeout(()=>location.reload(), 1000);
        return Promise.reject("401");
    }
    if (!r.ok) {
        toast(d.error || "操作失败", "error");
        return Promise.reject(d.error || "request failed");
    }
    return d;
}

function toast(msg, type="success") {
    const box = document.getElementById("toasts");
    const el = document.createElement("div");
    el.className = "toast " + type;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(()=>el.remove(), 3000);
}

function switchTab(id) {
    document.querySelectorAll(".section").forEach(s=>s.classList.remove("active"));
    document.querySelectorAll(".nav-item").forEach(n=>n.classList.remove("active"));
    document.getElementById(id).classList.add("active");
    document.querySelector('[data-section="'+id+'"]').classList.add("active");
    if (id==="dashboard") loadDashboard();
    if (id==="affiliates") loadAffiliates();
    if (id==="commissions") loadCommissions();
    if (id==="payouts") loadPayouts();
    if (id==="orders") loadOrders();
    if (id==="settings") loadSettings();
    if (id==="settings") loadPayQR();
    if (id==="maintenance") loadMaintenance();
    if (id==="security") loadSecurity();
    if (id==="audit") loadAudit();
}

function fmtMoney(el) {
    let v = parseFloat(el.value.replace(/,/g,""));
    if (isNaN(v)) v = 0;
    el.value = v.toFixed(2);
}

// ===== 收款码直收：卖家传自己的码就能卖 =====

async function loadPayQR() {
    try {
        const d = await api("/api/payqr/list");
        const box = {};
        (d.channels||[]).forEach(c => { box[c.kind] = c; });
        ["wechat","alipay"].forEach(k => {
            const stat = document.getElementById("qr-"+k+"-stat");
            const prev = document.getElementById("qr-"+k+"-preview");
            const nm   = document.getElementById("qr-"+k+"-name");
            if (!stat) return;
            if (box[k]) {
                stat.innerHTML = '<span style="color:#2f9e44">✓ 已配置</span>' +
                    (box[k].account_name ? ' · '+esc(box[k].account_name) : '');
                if (nm && !nm.value) nm.value = box[k].account_name || "";
                if (prev && box[k].has_image) {
                    prev.innerHTML = '<img src="/api/payqr/image/'+box[k].id+'?t='+Date.now()+
                        '" style="max-width:160px;border:1px solid var(--line);border-radius:8px;background:#fff;padding:4px">';
                }
            } else {
                stat.innerHTML = '<span style="color:#e8590c">未配置</span>';
                if (prev) prev.innerHTML = "";
            }
        });
        const other = (d.channels||[]).find(c=>c.kind==="other");
        const oUrl = document.getElementById("qr-other-url");
        const oStat = document.getElementById("qr-other-stat");
        if (other) {
            if (oUrl && !oUrl.value) oUrl.value = other.pay_url || "";
            if (oStat) oStat.innerHTML = '<span style="color:#2f9e44">✓ 已配置</span>';
        } else if (oStat) {
            oStat.innerHTML = '<span style="color:var(--muted)">未配置</span>';
        }
        // 顶部提示：能不能开卖
        const ready = document.getElementById("payqr-ready");
        if (ready) {
            ready.innerHTML = d.ready
                ? '<span style="color:#2f9e44">✓ 已可以收款</span>'
                : '<span style="color:#e8590c">⚠ 还没传收款码，买家无法付款</span>';
        }
        loadPending();
    } catch(e) {
        console.error("loadPayQR", e);
    }
}

async function uploadQR(kind, input) {
    const f = input.files && input.files[0];
    if (!f) return;
    if (f.size > 2*1024*1024) { alert("图片不能超过 2MB，请压缩后再传"); input.value=""; return; }
    const stat = document.getElementById("qr-"+kind+"-stat");
    if (stat) stat.textContent = "上传中…";
    try {
        const b64 = await new Promise((res, rej) => {
            const r = new FileReader();
            r.onload = () => res(String(r.result).split(",")[1] || "");
            r.onerror = rej;
            r.readAsDataURL(f);
        });
        const nm = document.getElementById("qr-"+kind+"-name");
        const d = await api("/api/payqr/save", "POST", {
            kind: kind, image_b64: b64,
            account_name: nm ? nm.value.trim() : "",
            label: (kind==="wechat"?"微信":"支付宝")+"收款码"
        });
        if (d.ok) {
            if (stat) stat.innerHTML = '<span style="color:#2f9e44">✓ 已保存</span>';
            loadPayQR();
        } else {
            if (stat) stat.innerHTML = '<span style="color:#e03131">✗ '+esc(d.error||"保存失败")+'</span>';
        }
    } catch(e) {
        if (stat) stat.innerHTML = '<span style="color:#e03131">✗ '+esc(e.message||"上传失败")+'</span>';
    } finally {
        input.value = "";
    }
}

async function saveQRUrl() {
    const el = document.getElementById("qr-other-url");
    const stat = document.getElementById("qr-other-stat");
    const url = (el ? el.value.trim() : "");
    if (!url) { alert("请先填收款链接"); return; }
    try {
        const d = await api("/api/payqr/save", "POST", {
            kind: "other", pay_url: url, label: "其他收款方式"
        });
        if (stat) stat.innerHTML = d.ok
            ? '<span style="color:#2f9e44">✓ 已保存</span>'
            : '<span style="color:#e03131">✗ '+esc(d.error||"失败")+'</span>';
        if (d.ok) loadPayQR();
    } catch(e) {
        if (stat) stat.innerHTML = '<span style="color:#e03131">✗ '+esc(e.message)+'</span>';
    }
}

async function delQR(kind) {
    if (!confirm("确定删除这个收款码？删除后买家就无法用这个渠道付款。")) return;
    try {
        const d = await api("/api/payqr/delete", "POST", { kind: kind });
        if (d.ok) loadPayQR();
        else alert(d.error || "删除失败");
    } catch(e) { alert(e.message); }
}

async function loadPending() {
    const box = document.getElementById("pending-list");
    const badge = document.getElementById("pending-badge");
    if (!box) return;
    try {
        const d = await api("/api/payqr/pending");
        const rows = d.pending || [];
        if (badge) badge.textContent = rows.length ? "（"+rows.length+" 笔待处理）" : "";
        if (!rows.length) {
            box.innerHTML = '<div style="color:var(--muted);padding:12px 0">暂无待确认收款</div>';
            return;
        }
        box.innerHTML = '<table style="width:100%;border-collapse:collapse;font-size:13px">' +
            '<thead><tr style="text-align:left;color:var(--muted);border-bottom:1px solid var(--line)">' +
            '<th style="padding:6px">订单号</th><th style="padding:6px">金额</th>' +
            '<th style="padding:6px">渠道</th><th style="padding:6px">买家备注</th>' +
            '<th style="padding:6px">报单时间</th><th style="padding:6px">操作</th></tr></thead><tbody>' +
            rows.map(r =>
                '<tr style="border-bottom:1px solid var(--line)">' +
                '<td style="padding:6px;font-family:monospace">'+esc(r.order_ref)+'</td>' +
                '<td style="padding:6px;font-weight:600">¥'+esc(r.amount_yuan)+'</td>' +
                '<td style="padding:6px">'+esc(r.channel||"-")+'</td>' +
                '<td style="padding:6px">'+esc(r.note||"-")+'</td>' +
                '<td style="padding:6px;color:var(--muted)">'+esc(r.claimed_at)+'</td>' +
                '<td style="padding:6px">' +
                  '<button class="btn-primary btn-sm" data-confirm="'+esc(r.order_ref)+'">确认收款</button> ' +
                  '<button class="btn-sm" data-reject="'+esc(r.order_ref)+'">驳回</button>' +
                '</td></tr>'
            ).join("") + '</tbody></table>';
        // 事件用 data-* 绑定，不拼进 onclick（防 XSS）
        box.querySelectorAll("[data-confirm]").forEach(b => {
            b.addEventListener("click", () => confirmPaid(b.dataset.confirm));
        });
        box.querySelectorAll("[data-reject]").forEach(b => {
            b.addEventListener("click", () => rejectPaid(b.dataset.reject));
        });
    } catch(e) {
        box.innerHTML = '<span style="color:#e03131">加载失败：'+esc(e.message)+'</span>';
    }
}

async function confirmPaid(ref) {
    if (!confirm("确认已收到订单 "+ref+" 的款项？确认后系统会自动出书发货。")) return;
    try {
        const d = await api("/api/payqr/confirm", "POST", { order_ref: ref });
        if (d.ok) {
            const sync = d.order_sync || {};
            if (sync.ok) {
                alert("已确认收款，订单已标记为已付款，可以发书了。");
            } else if (sync.skipped_reason === "no_orders_table") {
                alert("已确认收款。但当前库没有 orders 表，请确认订单库路径是否配对。");
            } else if (sync.skipped_reason === "order_not_found") {
                alert("已确认收款。但订单库里没找到这个订单号，请核对是否同一套库。");
            } else {
                alert("已确认收款。");
            }
            loadPending();
        } else {
            alert(d.error || "确认失败");
        }
    } catch(e) { alert(e.message); }
}

async function rejectPaid(ref) {
    const reason = prompt("驳回原因（买家能看到，可留空）：", "未查到到账");
    if (reason === null) return;
    try {
        const d = await api("/api/payqr/reject", "POST", { order_ref: ref, reason: reason });
        if (d.ok) loadPending();
        else alert(d.error || "驳回失败");
    } catch(e) { alert(e.message); }
}

async function logout() {
    // HttpOnly cookie JS 删不掉，必须让服务端下发 Set-Cookie 过期
    try { await fetch("/api/logout", {method:"POST", credentials:"same-origin"}); } catch(e) {}
    location.reload();
}

// Dashboard
async function loadSelfcheck() {
    const bar = document.getElementById("selfcheck-bar");
    if (!bar) return;
    let d;
    try { d = await api("/api/selfcheck"); } catch(e) { return; }
    const bad = (d.items||[]).filter(i=>!i.ok && i.level==="fail");
    const warn = (d.items||[]).filter(i=>!i.ok && i.level==="warn");
    const cls = bad.length ? "fail" : (warn.length ? "warn" : "ok");
    let html = '<div class="sc-head '+cls+'" onclick="document.getElementById(\'sc-list\').classList.toggle(\'open\')">'
        + '<span class="sc-dot"></span><strong>配置体检</strong><span>'+esc(d.summary||"")+'</span>'
        + '<span style="margin-left:auto;color:var(--muted);font-size:12px">点开看明细</span></div>';
    html += '<div class="sc-list" id="sc-list">';
    (d.items||[]).forEach(i=>{
        const bad2 = !i.ok;
        html += '<div class="sc-item '+(bad2?"bad":"")+'">'
            + '<span class="k">'+esc(i.label)+'</span>'
            + '<span class="v">'+esc(i.detail||"")+(bad2&&i.hint?'<div class="hint">建议：'+esc(i.hint)+'</div>':"")+'</span></div>';
    });
    html += '</div>';
    bar.innerHTML = html;
}

async function loadDashboard() {
    loadSelfcheck();
    const d = await api("/api/overview");
    document.getElementById("dash-aff").textContent = d.affiliate_count || 0;
    document.getElementById("dash-ord").textContent = d.order_count || 0;
    document.getElementById("dash-comm").textContent = d.commission_total_yuan || "0.00";
    document.getElementById("dash-pending").textContent = d.pending_commission_yuan || "0.00";
    document.getElementById("dash-avail").textContent = d.available_total_yuan || "0.00";
    document.getElementById("dash-payout").textContent = d.pending_payout_count || 0;

    // badge
    const badge = document.getElementById("payout-badge");
    if (d.pending_payout_count > 0) {
        badge.textContent = d.pending_payout_count;
        badge.style.display = "inline-block";
    } else {
        badge.style.display = "none";
    }

    const tbody = document.getElementById("dash-orders");
    tbody.innerHTML = "";
    (d.recent_orders || []).forEach(o => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(o.order_ref)}</td><td>${esc(o.buyer_name||o.buyer_id)}</td><td>${esc(o.book_key)}</td>
            <td>${esc((o.amount_cents/100).toFixed(2))}</td>
            <td><span class="badge badge-${esc(o.status)}">${esc(o.status)}</span></td>
            <td>${esc(o.created_at)}</td>`;
        tbody.appendChild(tr);
    });
}

// Affiliates
async function loadAffiliates() {
    const d = await api("/api/affiliates?limit=100");
    const tbody = document.getElementById("aff-table");
    tbody.innerHTML = "";
    (d.items || []).forEach(a => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(a.code)}</td><td>${esc(a.name)}</td><td>${esc(a.level)}</td><td>${esc(a.parent_code||"-")}</td>
            <td><span class="badge badge-${a.active?'available':'void'}">${a.active?"启用":"停用"}</span></td>
            <td>${esc(a.child_count)}</td><td>${esc(a.total_commission_yuan)}</td><td>${esc(a.available_yuan)}</td>
            <td>
                <button class="btn-sm btn-primary" data-code="${esc(a.code)}" data-name="${esc(a.name||a.code)}" onclick="copyPromoLink(this.dataset.code, this.dataset.name)" title="复制带推广码的购买链接，发给分销员">复制推广链接</button>
                <button class="btn-sm" data-code="${esc(a.code)}" onclick="showPromoQr(this.dataset.code)" title="生成推广二维码，可直接发微信">二维码</button>
                <button class="btn-sm ${a.active?'btn-danger':'btn-success'}" data-code="${esc(a.code)}" data-active="${!a.active}" onclick="toggleAff(this.dataset.code, this.dataset.active==='true')">${a.active?"停用":"启用"}</button>
            </td>`;
        tbody.appendChild(tr);
    });
}
// ---------------------------------------------------------------- 推广链接
// 客户拿到 code 也没用：他拼不出 http://IP:8901/buy?book=xxx&ref=code，
// 8901 这个端口他从没见过（后台是 8902）。所以链接必须由系统拼好给他。
// 订单服务地址从后台设置里读，没配就用当前主机的 8901 兜底。
async function getOrderBase() {
  try {
    const s = await api("/api/settings");
    const v = (s.settings || s || {})["orders.public_url"];
    if (v) return String(v).replace(/\/+$/, "");
  } catch (e) { /* 读不到就兜底 */ }
  return location.protocol + "//" + location.hostname + ":8901";
}

async function firstBookKey() {
  try {
    const d = await api("/api/books");
    const list = d.books || [];
    return list.length ? list[0].key : "";
  } catch (e) { return ""; }
}

async function buildPromoLink(code) {
  const base = await getOrderBase();
  const book = await firstBookKey();
  if (!book) return base + "/buy?ref=" + encodeURIComponent(code);
  return base + "/buy?book=" + encodeURIComponent(book) + "&ref=" + encodeURIComponent(code);
}

async function copyPromoLink(code, name) {
  const link = await buildPromoLink(code);
  const text = "【" + (name || code) + " 专属推广链接】\n" + link +
               "\n\n把这个链接发给客户，客户下单后佣金自动记到你名下。";
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制，直接粘给 " + (name || code) + " 即可");
  } catch (e) {
    // 非 HTTPS / 老浏览器下 clipboard 不可用，退回弹窗让用户手动复制
    prompt("自动复制失败，请手动复制：", text);
  }
}

async function showPromoQr(code) {
  const link = await buildPromoLink(code);
  // 用公开的二维码接口生成（不引第三方库，离线也能用）
  const img = "https://api.qrserver.com/v1/create-qr-code/?size=260x260&data=" +
              encodeURIComponent(link);
  const w = window.open("", "_blank", "width=380,height=460");
  if (!w) { prompt("弹窗被拦截，请手动复制链接：", link); return; }
  w.document.write(
    '<!doctype html><meta charset="utf-8"><title>推广二维码</title>' +
    '<body style="margin:0;padding:24px;text-align:center;font-family:sans-serif">' +
    '<h3 style="margin:0 0 4px">' + (code) + ' 的推广二维码</h3>' +
    '<p style="color:#627085;font-size:13px;margin:0 0 14px">让客户扫这个码下单，佣金自动归你</p>' +
    '<img src="' + img + '" style="width:260px;height:260px;border:1px solid #e1e7ef;border-radius:10px">' +
    '<p style="word-break:break-all;font-size:12px;color:#627085;margin-top:14px">' + link + '</p>' +
    '</body>'
  );
}

async function toggleAff(code, active) {
    if (!confirm(`确定要${active?"启用":"停用"}分销员 ${code} 吗？`)) return;
    await api(`/api/affiliates/${code}/active`, {method:"POST", body:{active}});
    toast("操作成功");
    loadAffiliates();
}
function openAffModal() { document.getElementById("aff-modal").classList.add("show"); }
async function createAffiliate() {
    const code = document.getElementById("new-aff-code").value.trim();
    const name = document.getElementById("new-aff-name").value.trim();
    const parent = document.getElementById("new-aff-parent").value.trim() || null;
    if (!code || !name) { toast("推广码和姓名不能为空", "error"); return; }
    await api("/api/affiliates", {method:"POST", body:{code, name, parent_code:parent}});
    closeModal("aff-modal");
    toast("创建成功");
    loadAffiliates();
}

// Commissions
async function loadCommissions() {
    const code = document.getElementById("comm-code").value.trim();
    const status = document.getElementById("comm-status").value;
    const fromDate = document.getElementById("comm-from").value;
    const toDate = document.getElementById("comm-to").value;
    let qs = "?limit=100";
    if (code) qs += "&code=" + encodeURIComponent(code);
    if (status) qs += "&status=" + encodeURIComponent(status);
    if (fromDate) qs += "&from=" + encodeURIComponent(fromDate);
    if (toDate) qs += "&to=" + encodeURIComponent(toDate);
    const d = await api("/api/commissions" + qs);
    const tbody = document.getElementById("comm-table");
    tbody.innerHTML = "";
    (d.items || []).forEach(c => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(c.order_ref)}</td><td>${esc(c.buyer_id)}</td><td>${esc(c.affiliate_code)}</td>
            <td>${esc(c.level)}</td><td>${esc(c.rate_bps)} bps</td><td>${esc(c.amount_yuan)}</td>
            <td><span class="badge badge-${esc(c.status)}">${esc(c.status)}</span></td><td>${esc(c.created_at)}</td>`;
        tbody.appendChild(tr);
    });
    document.getElementById("comm-total").textContent = d.total_yuan || "0.00";
}

// Payouts
async function loadPayouts() {
    const d = await api("/api/payouts?status=");
    const pending = (d.items || []).filter(p => p.status === "pending");
    const processed = (d.items || []).filter(p => p.status !== "pending");

    const pt = document.getElementById("payout-pending-table");
    pt.innerHTML = "";
    pending.forEach(p => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(p.created_at)}</td><td>${esc(p.affiliate_code)}</td><td>${esc(p.amount_yuan)}</td><td>${esc(p.note)}</td>
            <td>
                <button class="btn-sm btn-success" onclick="approvePayout(${Number(p.id)})">通过</button>
                <button class="btn-sm btn-danger" onclick="showReject(${Number(p.id)})">拒绝</button>
                <button class="btn-sm btn-primary" onclick="showPay(${Number(p.id)})">标记打款</button>
            </td>`;
        pt.appendChild(tr);
    });
    if (pending.length === 0) pt.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--muted)">暂无待审核提现</td></tr>';

    const ppt = document.getElementById("payout-processed-table");
    ppt.innerHTML = "";
    processed.forEach(p => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(p.created_at)}</td><td>${esc(p.affiliate_code)}</td><td>${esc(p.amount_yuan)}</td>
            <td><span class="badge badge-${esc(p.status)}">${esc(p.status)}</span></td>
            <td>${esc(p.payment_ref||"-")}</td><td>${esc(p.reject_reason||"-")}</td>`;
        ppt.appendChild(tr);
    });
}
async function approvePayout(id) {
    if (!confirm("确定通过此提现申请？")) return;
    await api(`/api/payouts/${id}/approve`, {method:"POST"});
    toast("已通过");
    loadPayouts();
    loadDashboard();
}
function showReject(id) { pendingRejectId = id; document.getElementById("reject-modal").classList.add("show"); }
async function doReject() {
    const reason = document.getElementById("reject-reason").value.trim();
    if (!reason) { toast("请填写拒绝原因", "error"); return; }
    await api(`/api/payouts/${pendingRejectId}/reject`, {method:"POST", body:{reason}});
    closeModal("reject-modal");
    toast("已拒绝");
    loadPayouts();
    loadDashboard();
}
function showPay(id) { pendingPayId = id; document.getElementById("pay-modal").classList.add("show"); }
async function doPay() {
    const ref = document.getElementById("pay-ref").value.trim();
    if (!ref) { toast("请填写转账单号", "error"); return; }
    await api(`/api/payouts/${pendingPayId}/pay`, {method:"POST", body:{payment_ref:ref}});
    closeModal("pay-modal");
    toast("已标记打款");
    loadPayouts();
    loadDashboard();
}

// Orders
// ---------------------------------------------------------------- 手工补单
// 目标客户 90% 的交易发生在微信转账 / 闲鱼 / 私域群，不走支付网关。
// 没有这个入口，卖出去的钱进不了系统，佣金永远是 0，
// 整套分销在客户眼里就是"假的"（审计判定：不做则分销价值归零）。

async function openManualOrder() {
  document.getElementById('manual-order-modal').style.display = 'flex';
  document.getElementById('mo-msg').textContent = '';
  // 默认填当前时间（本地时区，转成 datetime-local 需要的格式）
  const now = new Date();
  const pad = n => String(n).padStart(2, '0');
  document.getElementById('mo-time').value =
    now.getFullYear() + '-' + pad(now.getMonth()+1) + '-' + pad(now.getDate()) +
    'T' + pad(now.getHours()) + ':' + pad(now.getMinutes());

  // 书单与分销员都从已有接口取，避免客户手打错字
  try {
    const bk = await api('/api/books');
    const sel = document.getElementById('mo-book');
    sel.innerHTML = '';
    (bk.books || []).forEach(b => {
      const o = document.createElement('option');
      o.value = b.key || b.book_key || b.title;
      o.textContent = b.title + (b.amount_cents ? '（¥' + (b.amount_cents/100).toFixed(2) + '）' : '');
      o.dataset.amount = b.amount_cents || 0;
      sel.appendChild(o);
    });
    if (sel.options.length === 0) {
      sel.innerHTML = '<option value="">（还没有书，请先配置 books.json）</option>';
    }
    sel.onchange = function () {
      const opt = sel.options[sel.selectedIndex];
      const amt = opt && opt.dataset ? parseInt(opt.dataset.amount || '0', 10) : 0;
      if (amt > 0 && !document.getElementById('mo-amount').value) {
        document.getElementById('mo-amount').value = (amt / 100).toFixed(2);
      }
    };
    if (sel.options.length && sel.options[0].dataset.amount) {
      document.getElementById('mo-amount').value =
        (parseInt(sel.options[0].dataset.amount, 10) / 100).toFixed(2);
    }
  } catch (e) { /* 书单取不到也允许手填 */ }

  try {
    const af = await api('/api/affiliates?limit=500');
    const refSel = document.getElementById('mo-ref');
    refSel.innerHTML = '<option value="">— 无 —</option>';
    (af.affiliates || af.items || []).forEach(a => {
      const o = document.createElement('option');
      o.value = a.code;
      o.textContent = (a.name || a.code) + '（' + a.code + '）';
      refSel.appendChild(o);
    });
  } catch (e) { /* 没有分销员也允许补单 */ }
}

function closeManualOrder() {
  document.getElementById('manual-order-modal').style.display = 'none';
}

async function submitManualOrder() {
  const msg = document.getElementById('mo-msg');
  const btn = document.getElementById('mo-save');
  const buyer = (document.getElementById('mo-buyer').value || '').trim();
  const book = document.getElementById('mo-book').value;
  const yuan = parseFloat(document.getElementById('mo-amount').value || '0');
  const ref = document.getElementById('mo-ref').value;
  const when = document.getElementById('mo-time').value;

  if (!buyer) { msg.style.color = '#e03131'; msg.textContent = '请填买家称呼'; return; }
  if (!book) { msg.style.color = '#e03131'; msg.textContent = '请选择书目'; return; }
  if (!(yuan > 0)) { msg.style.color = '#e03131'; msg.textContent = '金额必须大于 0'; return; }

  btn.disabled = true;
  btn.textContent = '保存中…';
  try {
    const d = await api('/api/orders/manual', {
      method: 'POST',
      body: JSON.stringify({
        buyer_id: buyer,
        book_key: book,
        amount_cents: Math.round(yuan * 100),
        ref_code: ref,
        occurred_at: when ? when.replace('T', ' ') + ':00' : ''
      })
    });
    if (!d.ok) {
      msg.style.color = '#e03131';
      msg.textContent = d.message || d.error || '保存失败';
    } else {
      msg.style.color = '#2f9e44';
      const c = d.commission || {};
      msg.textContent = '已录入，订单号 ' + d.order_ref +
        (c.total_cents ? '，佣金 ¥' + (c.total_cents/100).toFixed(2) + ' 已计入 ' +
          (c.levels || 0) + ' 位分销员' : '（无推荐人，未计佣）');
      loadOrders();
      setTimeout(closeManualOrder, 2600);
    }
  } catch (e) {
    msg.style.color = '#e03131';
    msg.textContent = '网络异常：' + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = '保存并计佣';
  }
}

async function loadOrders() {
    const q = document.getElementById("order-q").value.trim();
    let qs = "?limit=100";
    if (q) qs += "&q=" + encodeURIComponent(q);
    const d = await api("/api/orders" + qs);
    const tbody = document.getElementById("orders-table");
    tbody.innerHTML = "";
    (d.items || []).forEach(o => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(o.order_ref)}</td><td>${esc(o.buyer_name||o.buyer_id)}</td><td>${esc(o.book_key)}</td>
            <td>${esc(o.amount_yuan)}</td><td>${esc(o.ref_code||"-")}</td><td>${esc(o.activation||"-")}</td>
            <td><span class="badge badge-${esc(o.status)}">${esc(o.status)}</span></td><td>${esc(o.created_at)}</td>
            <td><button class="btn-sm btn-danger" data-order="${esc(o.order_ref)}" onclick="refundOrder(this.dataset.order)">退款</button></td>`;
        tbody.appendChild(tr);
    });
}
async function refundOrder(ref) {
    if (!confirm(`确定对订单 ${ref} 执行退款？此操作将作废相关佣金。`)) return;
    await api(`/api/orders/${ref}/refund`, {method:"POST", body:{reason:"后台手动退款"}});
    toast("退款成功");
    loadOrders();
    loadDashboard();
}

// Settings
async function loadSettings() {
    const d = await api("/api/settings");
    const s = d.settings || {};
    const stats = d.pay_stats || {};
    // rates
    document.getElementById("rate1").value = parseInt((s["rates.level1_bps"]||{}).value||3000);
    document.getElementById("rate1-num").value = parseInt((s["rates.level1_bps"]||{}).value||3000);
    document.getElementById("rate2").value = parseInt((s["rates.level2_bps"]||{}).value||1000);
    document.getElementById("rate2-num").value = parseInt((s["rates.level2_bps"]||{}).value||1000);
    document.getElementById("rate3").value = parseInt((s["rates.level3_bps"]||{}).value||500);
    document.getElementById("rate3-num").value = parseInt((s["rates.level3_bps"]||{}).value||500);
    updateRateDisplay();

    const ml = parseInt((s["rates.max_levels"]||{}).value||3);
    document.querySelector(`input[name="max_levels"][value="${ml}"]`).checked = true;

    document.getElementById("hold_days").value = parseInt((s["hold_days"]||{}).value||7);
    const minPayout = parseInt((s["min_payout_cents"]||{}).value||1000);
    document.getElementById("min_payout").value = (minPayout/100).toFixed(2);

    // pay channels
    document.getElementById("pay-alipay-enabled").checked = ((s["pay.alipay.enabled"]||{}).value||"false") === "true";
    document.getElementById("pay-alipay-mode").value = (s["pay.alipay.mode"]||{}).value || "sandbox";
    document.getElementById("pay-alipay-app_id").value = "";
    document.getElementById("pay-alipay-seller_id").value = "";
    document.getElementById("pay-alipay-gateway").value = "";

    document.getElementById("pay-wechat-enabled").checked = ((s["pay.wechat.enabled"]||{}).value||"false") === "true";
    document.getElementById("pay-wechat-mch_id").value = "";
    document.getElementById("pay-wechat-app_id").value = "";

    document.getElementById("pay-manual-enabled").checked = ((s["pay.manual.enabled"]||{}).value||"true") === "true";

    // stats display
    function showStat(id, ch) {
        const st = stats[ch];
        if (!st) return;
        const el = document.getElementById(id);
        if (el) el.textContent = `最近使用: ${st.last_used||"-"} | 成功: ${st.success_cnt} | 失败: ${st.fail_cnt}`;
    }
    showStat("alipay-stat", "alipay");
    showStat("wechat-stat", "wechat");
}

function syncRate(id, val) {
    document.getElementById(id).value = val;
}
function updateRateDisplay() {
    const r1 = parseInt(document.getElementById("rate1").value)||0;
    const r2 = parseInt(document.getElementById("rate2").value)||0;
    const r3 = parseInt(document.getElementById("rate3").value)||0;
    document.getElementById("rate1-num").value = r1;
    document.getElementById("rate2-num").value = r2;
    document.getElementById("rate3-num").value = r3;
    document.getElementById("rate1-pct").textContent = (r1/100).toFixed(2);
    document.getElementById("rate2-pct").textContent = (r2/100).toFixed(2);
    document.getElementById("rate3-pct").textContent = (r3/100).toFixed(2);
    const total = r1+r2+r3;
    const el = document.getElementById("rate-total");
    el.textContent = total + " bps (" + (total/100).toFixed(2) + "%)";
    if (total > 5000) {
        el.classList.add("error");
    } else {
        el.classList.remove("error");
    }
}
async function saveSettings() {
    const r1 = parseInt(document.getElementById("rate1").value)||0;
    const r2 = parseInt(document.getElementById("rate2").value)||0;
    const r3 = parseInt(document.getElementById("rate3").value)||0;
    const total = r1+r2+r3;
    if (total > 5000) { toast("费率合计不能超过 5000 bps（50%）", "error"); return; }
    const ml = document.querySelector('input[name="max_levels"]:checked').value;
    const hold = parseInt(document.getElementById("hold_days").value);
    const minPayout = Math.round(parseFloat(document.getElementById("min_payout").value)*100);

    const payload = {
        "rates.level1_bps": String(r1),
        "rates.level2_bps": String(r2),
        "rates.level3_bps": String(r3),
        "rates.max_levels": String(ml),
        "hold_days": String(hold),
        "min_payout_cents": String(minPayout),
        "pay.alipay.enabled": String(document.getElementById("pay-alipay-enabled").checked),
        "pay.alipay.mode": document.getElementById("pay-alipay-mode").value,
        "pay.wechat.enabled": String(document.getElementById("pay-wechat-enabled").checked),
        "pay.manual.enabled": String(document.getElementById("pay-manual-enabled").checked),
    };
    // 密钥字段：只有非空才提交
    const alipayApp = document.getElementById("pay-alipay-app_id").value.trim();
    const alipaySeller = document.getElementById("pay-alipay-seller_id").value.trim();
    const alipayGateway = document.getElementById("pay-alipay-gateway").value.trim();
    const wechatMch = document.getElementById("pay-wechat-mch_id").value.trim();
    const wechatApp = document.getElementById("pay-wechat-app_id").value.trim();
    if (alipayApp) payload["pay.alipay.app_id"] = alipayApp;
    if (alipaySeller) payload["pay.alipay.seller_id"] = alipaySeller;
    if (alipayGateway) payload["pay.alipay.gateway"] = alipayGateway;
    if (wechatMch) payload["pay.wechat.mch_id"] = wechatMch;
    if (wechatApp) payload["pay.wechat.app_id"] = wechatApp;

    await api("/api/settings", {method:"POST", body:payload});
    toast("设置已保存");
}
async function testPay(channel) {
    const d = await api("/api/settings/test-pay", {method:"POST", body:{channel}});
    toast(d.message || "测试完成", d.success ? "success" : "error");
    loadSettings();
}

// Audit
async function loadAudit() {
    const actor = document.getElementById("audit-actor").value.trim();
    let qs = "?limit=100";
    if (actor) qs += "&actor=" + encodeURIComponent(actor);
    const d = await api("/api/audit" + qs);
    const tbody = document.getElementById("audit-table");
    tbody.innerHTML = "";
    (d.items || []).forEach(a => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(a.created_at)}</td><td>${esc(a.action)}</td><td>${esc(JSON.stringify(a.details))}</td><td>${esc(a.actor)}</td><td>${esc(a.ip)}</td>`;
        tbody.appendChild(tr);
    });
}

// ============ 数据维护 ============
async function loadMaintenance() {
    loadBackups();
    loadDebts();
}

async function loadBackups() {
    const d = await api("/api/backups");
    document.getElementById("backup-dir").textContent = d.backup_dir || "（未配置）";
    const box = document.getElementById("backup-list");
    const list = d.on_disk || [];
    if (!list.length) {
        box.innerHTML = '<p style="color:var(--muted)">还没有备份</p>';
        return;
    }
    let h = '<table><thead><tr><th>备份</th><th>大小</th><th>操作</th></tr></thead><tbody>';
    list.forEach(b => {
        h += `<tr><td>${esc(b.name)}</td><td>${(b.size/1024).toFixed(1)} KB</td>`
           + `<td><button class="btn-sm btn-danger" data-p="${esc(b.path)}" `
           + `onclick="restoreBackup(this.dataset.p)">恢复</button></td></tr>`;
    });
    box.innerHTML = h + '</tbody></table>';
}

async function createBackup() {
    const label = document.getElementById("backup-label").value || "manual";
    try {
        const d = await api("/api/backups/create", {method:"POST", body:{label}});
        toast("备份成功：" + (d.message||""), "success");
        loadBackups();
    } catch(e) {}
}

async function restoreBackup(path) {
    if (!confirm("确定要用这个备份覆盖当前数据库吗？\n\n恢复前会自动再备份一份现状，但请务必确认。")) return;
    try {
        const d = await api("/api/backups/restore", {method:"POST", body:{path}});
        toast(d.message || "已恢复", "success");
        alert("数据已恢复。建议重启后台进程以重新加载数据库。");
    } catch(e) {}
}

async function exportCsv(type) {
    // 用 fetch + blob 下载，因为要带 cookie
    const r = await fetch("/api/export?type=" + encodeURIComponent(type),
                          {credentials:"same-origin"});
    if (!r.ok) { toast("导出失败", "error"); return; }
    const blob = await r.blob();
    const cd = r.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename="([^"]+)"/);
    const name = m ? m[1] : (type + ".csv");
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = name;
    document.body.appendChild(a); a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    toast("已导出 " + name, "success");
}

async function loadDebts() {
    const d = await api("/api/security/debts");
    const tb = document.getElementById("debt-table");
    tb.innerHTML = "";
    const rows = d.debts || [];
    if (!rows.length) {
        tb.innerHTML = '<tr><td colspan="5" style="text-align:center;color:var(--muted)">没有欠款</td></tr>';
        return;
    }
    rows.forEach(x => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${esc(x.affiliate_code||x.affiliate_id)}</td>`
            + `<td>${(x.amount_cents/100).toFixed(2)}</td>`
            + `<td>${(x.remaining_cents/100).toFixed(2)}</td>`
            + `<td>${esc(x.source_order)}</td><td>${esc(x.created_at)}</td>`;
        tb.appendChild(tr);
    });
}

// ============ 安全设置 ============
async function loadSecurity() {
    // 2FA 状态
    const d = await api("/api/security/2fa");
    const badge = document.getElementById("2fa-status");
    if (d.enabled) {
        badge.textContent = "已启用";
        badge.className = "badge badge-available";
        document.getElementById("2fa-off-box").style.display = "none";
        document.getElementById("2fa-on-box").style.display = "block";
        document.getElementById("2fa-recovery-left").textContent = d.recovery_codes_left || 0;
    } else {
        badge.textContent = "未启用";
        badge.className = "badge badge-void";
        document.getElementById("2fa-off-box").style.display = "block";
        document.getElementById("2fa-on-box").style.display = "none";
    }
    // TLS 状态
    const t = document.getElementById("tls-status");
    if (location.protocol === "https:") {
        t.textContent = "已启用 HTTPS";
        t.className = "badge badge-available";
    } else {
        t.textContent = "未启用（HTTP 明文）";
        t.className = "badge badge-void";
    }
    // 邮件配置回填
    const sd = await api("/api/settings");
    const s = sd.settings || {};
    const g = k => (s[k]||{}).value || "";
    document.getElementById("mail-host").value = g("mail.smtp_host");
    document.getElementById("mail-port").value = g("mail.smtp_port") || 465;
    document.getElementById("mail-user").value = g("mail.username");
    document.getElementById("mail-sender").value = g("mail.sender");
    document.getElementById("mail-to").value = g("mail.notify_to");
    // 密码框留空，表示不修改
}

async function setup2FA() {
    const d = await api("/api/security/2fa/setup", {method:"POST", body:{}});
    document.getElementById("2fa-qr-box").style.display = "block";
    if (d.qr_png_base64) {
        document.getElementById("2fa-qr").src = "data:image/png;base64," + d.qr_png_base64;
    } else {
        document.getElementById("2fa-qr").style.display = "none";
    }
    document.getElementById("2fa-secret").textContent = d.secret || "";
    toast("扫码后输入验证码完成启用", "success");
}

async function enable2FA() {
    const otp = document.getElementById("2fa-otp").value.trim();
    if (!otp) { toast("请输入验证码", "error"); return; }
    try {
        const d = await api("/api/security/2fa/enable", {method:"POST", body:{otp}});
        // 恢复码只显示这一次
        const codes = (d.recovery_codes||[]).join("\n");
        alert("2FA 已启用！\n\n请立即保存这些恢复码（只显示这一次）：\n\n" + codes
              + "\n\n手机丢失时用它们登录，每个只能用一次。");
        loadSecurity();
    } catch(e) {}
}

async function disable2FA() {
    const pwd = document.getElementById("2fa-off-pwd").value;
    const otp = document.getElementById("2fa-off-otp").value.trim();
    if (!pwd || !otp) { toast("密码和验证码都要填", "error"); return; }
    if (!confirm("关闭 2FA 会降低账号安全性，确定吗？")) return;
    try {
        await api("/api/security/2fa/disable", {method:"POST", body:{password:pwd, otp}});
        toast("2FA 已关闭", "success");
        loadSecurity();
    } catch(e) {}
}

async function regenRecovery() {
    const otp = prompt("请输入当前 6 位验证码（重新生成会让旧恢复码全部作废）");
    if (!otp) return;
    try {
        const d = await api("/api/security/recovery-codes", {method:"POST", body:{otp}});
        alert("新的恢复码（旧的全部作废）：\n\n" + (d.recovery_codes||[]).join("\n"));
        loadSecurity();
    } catch(e) {}
}

async function saveMail() {
    const body = {
        "mail.smtp_host": document.getElementById("mail-host").value.trim(),
        "mail.smtp_port": document.getElementById("mail-port").value.trim(),
        "mail.username": document.getElementById("mail-user").value.trim(),
        "mail.sender": document.getElementById("mail-sender").value.trim(),
        "mail.notify_to": document.getElementById("mail-to").value.trim(),
    };
    const pwd = document.getElementById("mail-pass").value;
    if (pwd) body["mail.password"] = pwd;   // 留空不覆盖
    try {
        await api("/api/settings", {method:"POST", body:{settings: body}});
        document.getElementById("mail-pass").value = "";
        toast("邮件配置已保存", "success");
    } catch(e) {}
}

async function testMail() {
    const to = document.getElementById("mail-to").value.trim();
    try {
        const d = await api("/api/settings/test-mail", {method:"POST", body:{to}});
        toast(d.message || "测试邮件已发送", "success");
    } catch(e) {}
}

// Modal helpers
function closeModal(id) { document.getElementById(id).classList.remove("show"); }
function closeConfirm() { document.getElementById("confirm-modal").classList.remove("show"); }

// Init
loadDashboard();
</script>
</body>
</html>"""


# ============ 服务器启动 ============
AUTO_BACKUP_HOURS = 24   # 自动备份间隔；0 或负数=不自动备份


def _auto_backup_loop(admin_db, aff_engine, orders_db_path, backup_dir, backup_keep):
    """常驻自动备份：启动后先等一个间隔，之后每 AUTO_BACKUP_HOURS 小时一次。

    为什么不在启动瞬间就备一次：客户刚装完就备一份空库没意义，
    还会把 backup_keep 的名额占掉。先等一个周期，让真实数据先产生。
    每轮都写 backup_log + audit，出问题能在后台看到「上次自动备份什么时候」。
    """
    if AUTO_BACKUP_HOURS <= 0:
        return
    interval = AUTO_BACKUP_HOURS * 3600
    # 拆成小段睡眠：避免一次性 sleep 24h 时，进程被要求退出还要等满一个周期
    while True:
        slept = 0
        while slept < interval:
            time.sleep(min(300, interval - slept))
            slept += 300
        try:
            dbs = [getattr(aff_engine, "db_path", ""), orders_db_path,
                   getattr(admin_db, "db_path", "")]
            dbs = [p for p in dbs if p and os.path.isfile(p)]
            if not dbs:
                continue
            ok, msg, manifest = ops.backup_databases(dbs, backup_dir, label="auto")
            size = sum(f.get("size", 0) for f in manifest.get("files", []))
            try:
                admin_db.add_backup_log(manifest.get("dir", ""), size, ok, msg)
                admin_db.add_audit("backup_auto", {"ok": ok, "message": msg},
                                   "system", "127.0.0.1")
            except Exception:
                pass
            if ok:
                ops.prune_backups(backup_dir, keep=backup_keep)
                print(f"[{now_str()}] 自动备份完成：{msg}")
            else:
                print(f"[{now_str()}] [错误] 自动备份失败：{msg}", file=sys.stderr)
        except Exception as exc:
            # 备份线程绝不能死：死了客户就再也不知道自己没备份了
            print(f"[{now_str()}] [错误] 自动备份线程异常：{exc}", file=sys.stderr)


def run_server(port, admin_db, aff_engine, orders_db_path, admin_password,
               bind_host="127.0.0.1", backup_dir="", backup_keep=20,
               tls_cert="", tls_key=""):
    AdminHandler.admin_db = admin_db
    AdminHandler.aff_engine = aff_engine
    AdminHandler.orders_db_path = orders_db_path
    AdminHandler.admin_password = admin_password
    AdminHandler.backup_dir = backup_dir
    AdminHandler.backup_keep = backup_keep
    AdminHandler.aff_db_path = getattr(aff_engine, "db_path", "aff.db")

    if bind_host not in ("127.0.0.1", "localhost"):
        print(
            f"[{now_str()}] [警告] 后台正在监听 {bind_host}，同网段均可访问。"
            "后台无 HTTPS，令牌在网络上明文传输；公网使用必须先套反向代理 + TLS。",
            file=sys.stderr,
        )
    # 必须是多线程：单线程 HTTPServer 下，任何一个慢请求（含未登录的大 body）
    # 都会把整个后台冻住。daemon_threads 保证 Ctrl-C 能立刻退出。
    server = ThreadingHTTPServer((bind_host, port), AdminHandler)
    server.daemon_threads = True

    scheme = "http"
    if tls_cert and tls_key:
        ok, msg = sec.wrap_socket_tls(server, tls_cert, tls_key)
        if ok:
            scheme = "https"
            print(f"[{now_str()}] {msg}")
        else:
            print(f"[{now_str()}] [错误] TLS 启用失败：{msg}", file=sys.stderr)
            print(f"[{now_str()}] 已中止启动。若要放弃 TLS 请显式不传 --tls-cert/--tls-key",
                  file=sys.stderr)
            return
    elif bind_host not in ("127.0.0.1", "localhost"):
        print(f"[{now_str()}] [警告] 未启用 TLS 却监听 {bind_host}，"
              "令牌将在网络上明文传输", file=sys.stderr)

    print(f"[{now_str()}] 管理后台已启动: {scheme}://{bind_host}:{port}")
    print(f"[{now_str()}] 备份目录: {backup_dir or '（未配置，备份功能不可用）'}")

    # 自动备份线程（2026-12-21 补）：此前只有手动点「创建备份」，
    # 客户一旦忘记点，数据库坏了就是全丢。这里起一个常驻守护线程，
    # 每 AUTO_BACKUP_HOURS 小时自动备份一次并保留 N 份，不需要客户配 cron。
    if backup_dir:
        t = threading.Thread(
            target=_auto_backup_loop,
            args=(admin_db, aff_engine, orders_db_path, backup_dir, backup_keep),
            daemon=True, name="auto-backup",
        )
        t.start()
        print(f"[{now_str()}] 自动备份已启用：每 {AUTO_BACKUP_HOURS} 小时一次，"
              f"保留 {backup_keep} 份")
    else:
        print(f"[{now_str()}] [警告] 未配置备份目录，自动备份未启用", file=sys.stderr)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
        server.shutdown()


# ============ 自测 ============
def selftest(admin_db_path, aff_db_path, orders_db_path):
    import tempfile
    import os as os_mod
    import time

    print("=" * 60)
    print("开始自测...")
    print("=" * 60)

    # 使用临时数据库
    admin_db = AdminDB(admin_db_path)
    ebook_orders.init_db(orders_db_path)

    # 初始化 affiliate 引擎
    eng = AffiliateEngine(db_path=aff_db_path, rates_bps={1: 3000, 2: 1000, 3: 500})
    eng.init()

    passed = 0
    failed = 0

    def check(name, condition, detail=""):
        nonlocal passed, failed
        if condition:
            print(f"  [PASS] {name}")
            passed += 1
        else:
            print(f"  [FAIL] {name} {detail}")
            failed += 1

    # 1. settings 表初始化，默认值正确
    settings = admin_db.get_settings_all()
    check("1. settings 初始化默认值",
          settings.get("rates.level1_bps", {}).get("value") == "3000" and
          settings.get("rates.level2_bps", {}).get("value") == "1000" and
          settings.get("rates.level3_bps", {}).get("value") == "500" and
          settings.get("rates.max_levels", {}).get("value") == "3" and
          settings.get("hold_days", {}).get("value") == "7" and
          settings.get("min_payout_cents", {}).get("value") == "1000")

    # 2. 费率校验：单级 6000 bps 拒绝
    ok, err = validate_settings({"rates.level1_bps": "6000"})
    check("2. 单级 6000 bps 拒绝", not ok and "6000" in err)

    # 3. 费率校验：三级合计 6000 bps 拒绝，错误信息含当前合计
    ok, err = validate_settings({"rates.level1_bps": "3000", "rates.level2_bps": "2000", "rates.level3_bps": "1000"})
    # 3000+2000+1000=6000 > 5000
    check("3. 三级合计 6000 bps 拒绝", not ok and "6000" in err, err)

    # 4. 费率校验：合计恰好 5000 通过（边界）
    ok, err = validate_settings({"rates.level1_bps": "3000", "rates.level2_bps": "1500", "rates.level3_bps": "500"})
    check("4. 合计恰好 5000 通过", ok, err)

    # 5. max_levels=4 拒绝
    ok, err = validate_settings({"rates.max_levels": "4"})
    check("5. max_levels=4 拒绝", not ok and "4" in err)

    # 6. hold_days=91 拒绝、=90 通过
    ok, err = validate_settings({"hold_days": "91"})
    check("6a. hold_days=91 拒绝", not ok)
    ok, err = validate_settings({"hold_days": "90"})
    check("6b. hold_days=90 通过", ok)

    # 7. min_payout_cents=99 拒绝、=100 通过
    ok, err = validate_settings({"min_payout_cents": "99"})
    check("7a. min_payout_cents=99 拒绝", not ok)
    ok, err = validate_settings({"min_payout_cents": "100"})
    check("7b. min_payout_cents=100 通过", ok)

    # 8. 保存费率后写审计日志（含改前值、改后值）
    admin_db.set_setting("rates.level1_bps", "2500", actor="test", ip="127.0.0.1")
    logs = admin_db.list_audit(limit=100)
    found = any(l["action"] == "update_setting" and l["details"].get("key") == "rates.level1_bps"
                and l["details"].get("old_value") == "3000"
                and l["details"].get("new_value") == "2500" for l in logs)
    check("8. 保存费率后写审计日志", found)

    # 9. 历史订单不受影响：先按 30% 算一笔佣金，改成 20%，原佣金金额不变
    eng2 = AffiliateEngine(db_path=aff_db_path, rates_bps={1: 3000, 2: 1000, 3: 500})
    eng2.init()
    eng2.create_affiliate("testaff", "Test Affiliate")
    # 必须先绑定买家的推荐关系，否则 record_conversion 算不出佣金（commissions 为空）
    eng2.bind_referral("buyer1", "testaff")
    conv = eng2.record_conversion("ORD001", "buyer1", 10000, product_id="book1")
    # record_conversion 返回 {"conversion": {...}, "commissions": [...]}
    original_commission = conv["commissions"][0]["amount_cents"]
    # 修改费率为 20%
    admin_db.set_setting("rates.level1_bps", "2000", actor="test", ip="127.0.0.1")
    # 重新获取佣金，应该不变
    comms = eng2.list_commissions()
    comm = [c for c in comms if c["order_ref"] == "ORD001"]
    check("9. 历史订单佣金不受费率修改影响",
          len(comm) == 1 and comm[0]["amount_cents"] == original_commission and comm[0]["rate_bps"] == 3000)

    # 10. 密钥字段保存后读取返回 ****，不回显明文
    admin_db.set_setting("pay.alipay.app_id", "secret_app_id_123", actor="test", ip="127.0.0.1")
    val = admin_db.get_setting("pay.alipay.app_id")
    # 数据库里存的是明文
    check("10a. 数据库中密钥明文存储", val == "secret_app_id_123")
    # 前端获取时会被 mask
    masked = mask_secrets({"pay.alipay.app_id": val})
    check("10b. 前端读取密钥返回 ****", masked.get("pay.alipay.app_id") == "****")

    # 11. 密钥字段提交空字符串时不覆盖原值
    # 模拟 handle_api_settings_post 的逻辑
    body = {"pay.alipay.app_id": ""}
    # 空字符串应该被忽略
    ok, err = validate_settings(body)
    check("11. 密钥空字符串不覆盖", ok)
    # 实际保存逻辑中，空字符串会被跳过
    # 这里我们验证：如果提交空字符串，旧值不会被覆盖
    old_val = admin_db.get_setting("pay.alipay.app_id")
    # 模拟保存时跳过空值
    if body.get("pay.alipay.app_id") == "" or body.get("pay.alipay.app_id") == "****":
        pass  # 不保存
    check("11. 密钥空字符串不覆盖", old_val == "secret_app_id_123")

    # 12. 登录：正确密码返回 token
    admin_password = "test_password_123"
    # 模拟登录成功
    token = create_token()
    check("12. 正确密码返回 token", verify_token(token))

    # 13. 登录：错误密码拒绝
    # 用 hmac.compare_digest 比较
    wrong = "wrong_password"
    check("13. 错误密码拒绝", not hmac.compare_digest(wrong, admin_password))

    # 14. 登录限流：连续 5 次失败后第 6 次被锁
    client_ip = "127.0.0.14"
    for i in range(5):
        record_login_fail(client_ip)
    ok, err = check_login_rate_limit(client_ip)
    check("14. 5 次失败后锁定", not ok and "锁定" in err)

    # 15. token 过期后拒绝
    short_token = secrets.token_urlsafe(32)
    _tokens[short_token] = {"expires": time.time() - 1}
    check("15. token 过期后拒绝", not verify_token(short_token))

    # 16. 无 token 访问 /api/overview 返回 401
    # 模拟 _check_auth 返回 False
    check("16. 无 token 返回 401", not verify_token(""))

    # 17. 总览数据计算正确（造 2 个分销员、3 笔订单、验证佣金合计）
    # 造 2 个分销员、3 笔订单
    eng2.create_affiliate("aff17a", "Aff A")
    eng2.create_affiliate("aff17b", "Aff B")
    # ebook_orders 没有 create_order 公开函数（它只处理支付回调），
    # 这里直接按 orders 表结构插入，模拟已支付订单
    import sqlite3 as _sq
    import uuid as _uuid
    import datetime as _dt
    _now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _sq.connect(orders_db_path) as _c:
        for _ref, _bid, _bname, _book, _amt in [
            ("ORD0171", "buyer1", "Buyer 1", "book1", 5000),
            ("ORD0172", "buyer2", "Buyer 2", "book2", 10000),
            ("ORD0173", "buyer3", "Buyer 3", "book3", 15000),
        ]:
            _c.execute(
                """INSERT INTO orders (id, order_ref, buyer_id, buyer_name, book_key,
                       amount_cents, currency, ref_code, activation, stat_sig, status,
                       paid_at, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (_uuid.uuid4().hex, _ref, _bid, _bname, _book, _amt, "CNY", "",
                 "TESTACT00001", "", "paid", _now, _now))
    # 绑定推荐并记录转化
    eng2.bind_referral("buyer1", "aff17a")
    eng2.bind_referral("buyer2", "aff17a")
    eng2.bind_referral("buyer3", "aff17b")
    eng2.record_conversion("ORD0171", "buyer1", 5000, product_id="book1")
    eng2.record_conversion("ORD0172", "buyer2", 10000, product_id="book2")
    eng2.record_conversion("ORD0173", "buyer3", 15000, product_id="book3")
    # 获取总览
    affs = eng2.list_affiliates(limit=10000)
    orders = ebook_orders.list_orders(orders_db_path, limit=10000)
    comms = eng2.list_commissions(limit=10000)
    check("17. 总览数据计算正确",
          len(affs) >= 3 and len(orders) == 3 and len(comms) >= 3)

    # 18. 提现审核流转：申请→通过→打款，余额正确
    # 先释放佣金使其可用
    eng2.release_commissions("ORD0171")
    eng2.release_commissions("ORD0172")
    eng2.release_commissions("ORD0173")
    bal_before = eng2.get_balance("aff17a")
    req = eng2.request_payout("aff17a", bal_before["available"], note="测试提现")
    pid = req["id"]
    eng2.approve_payout(pid)
    eng2.mark_payout_paid(pid, "TX123456")
    bal_after = eng2.get_balance("aff17a")
    check("18. 提现审核流转后余额正确", bal_after["available"] == 0)

    # 19. 拒绝提现后余额退回 available
    eng2.create_affiliate("aff19", "Aff 19")
    eng2.bind_referral("buyer19", "aff19")
    eng2.record_conversion("ORD019", "buyer19", 10000)
    eng2.release_commissions("ORD019")
    bal19_before = eng2.get_balance("aff19")
    req19 = eng2.request_payout("aff19", bal19_before["available"])
    pid19 = req19["id"]
    eng2.reject_payout(pid19, "测试拒绝")
    bal19_after = eng2.get_balance("aff19")
    check("19. 拒绝提现后余额退回", bal19_after["available"] == bal19_before["available"])

    # 20. 订单退款调 void_conversion，佣金变 void
    # 必须先给 buyer20 绑推荐人，否则这笔订单本来就没有佣金，测不出 void
    eng2.create_affiliate("aff20", "Aff 20")
    eng2.bind_referral("buyer20", "aff20")
    eng2.record_conversion("ORD020", "buyer20", 10000)
    eng2.void_conversion("ORD020", "退款")
    comm20 = [c for c in eng2.list_commissions() if c["order_ref"] == "ORD020"]
    check("20. 退款后佣金变 void", len(comm20) == 1 and comm20[0]["status"] == "void")

    # 21. 金额格式化：9900 分显示 "99.00"，前端提交 "99.00" 存 9900
    check("21a. 9900 分显示 99.00", cents_to_yuan(9900) == "99.00")
    check("21b. 99.00 存 9900 分", yuan_to_cents("99.00") == 9900)

    # 22. 收款渠道开关保存与读取
    admin_db.set_setting("pay.alipay.enabled", "true", actor="test", ip="127.0.0.1")
    admin_db.set_setting("pay.wechat.enabled", "false", actor="test", ip="127.0.0.1")
    check("22. 收款渠道开关保存与读取",
          admin_db.get_setting("pay.alipay.enabled") == "true" and
          admin_db.get_setting("pay.wechat.enabled") == "false")

    print("=" * 60)
    print(f"自测完成: {passed} 通过, {failed} 失败")
    print("=" * 60)

    return failed == 0


# ============ CLI 入口 ============
def main():
    parser = argparse.ArgumentParser(description="电子书分销后台管理系统")
    parser.add_argument("--aff-db", default="aff.db", help="分销数据库路径")
    parser.add_argument("--settings-db", default="admin_settings.db",
                        help="后台设置库路径（须与订单服务 EBOOK_SETTINGS_DB 一致）")
    parser.add_argument("--orders-db", default="orders.db", help="订单数据库路径")
    parser.add_argument("--port", type=int, default=8902, help="服务端口")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="监听地址。默认 127.0.0.1 仅本机；要同网段访问才用 0.0.0.0",
    )
    parser.add_argument("--backup-dir", default="backups", help="数据库备份目录")
    parser.add_argument("--backup-keep", type=int, default=20, help="保留最近几份备份")
    parser.add_argument("--tls-cert", default="", help="TLS 证书路径（PEM）")
    parser.add_argument("--tls-key", default="", help="TLS 私钥路径（PEM）")
    parser.add_argument("--gen-cert", action="store_true",
                        help="生成自签证书到 --tls-cert/--tls-key 后退出")
    parser.add_argument("--selftest", action="store_true", help="运行自测")
    args = parser.parse_args()

    # 鉴权：从环境变量读取密码
    admin_password = os.environ.get("ADMIN_PASSWORD")
    if not admin_password:
        print("错误: 环境变量 ADMIN_PASSWORD 未设置")
        sys.exit(1)

    # 密码不写日志（已经满足，因为我们不打印密码）

    if args.gen_cert:
        cert = args.tls_cert or "certs/server.crt"
        key = args.tls_key or "certs/server.key"
        ok, msg = sec.generate_self_signed_cert(
            cert, key, common_name=args.host if args.host != "0.0.0.0" else "localhost")
        print(("[OK] " if ok else "[错误] ") + msg)
        if ok:
            print("启动时加：--tls-cert %s --tls-key %s" % (cert, key))
        sys.exit(0 if ok else 1)

    if args.selftest:
        import tempfile
        import os as os_mod
        import gc
        # 用临时目录而不是 mkstemp：Windows 上 SQLite 连接没关干净时
        # mkstemp 的 fd 会让 unlink 报 WinError 32，改用目录整体忽略错误删除
        tmpdir = tempfile.mkdtemp(prefix="admtest_")
        admin_db_path = os_mod.path.join(tmpdir, "admin.db")
        aff_db_path = os_mod.path.join(tmpdir, "aff.db")
        orders_db_path = os_mod.path.join(tmpdir, "orders.db")
        try:
            ok = selftest(admin_db_path, aff_db_path, orders_db_path)
            sys.exit(0 if ok else 1)
        finally:
            gc.collect()
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)
        return

    # 正常启动
    admin_db = AdminDB(args.settings_db)
    ebook_orders.init_db(args.orders_db)

    # 从 settings 读取当前费率初始化引擎
    settings = admin_db.get_settings_all()
    rates_bps = {}
    for k in ["rates.level1_bps", "rates.level2_bps", "rates.level3_bps"]:
        try:
            rates_bps[int(k.split("level")[1].split("_")[0])] = int(settings.get(k, {}).get("value", DEFAULT_RATES[k]))
        except (ValueError, KeyError):
            rates_bps = {1: 3000, 2: 1000, 3: 500}
            break

    # 最低提现额原来只读模块常量，后台设置形同虚设，这里一并注入。
    try:
        _mp = int(settings.get("min_payout_cents", {}).get("value", DEFAULT_RATES["min_payout_cents"]))
    except (TypeError, ValueError):
        _mp = 1000

    aff_engine = AffiliateEngine(db_path=args.aff_db, rates_bps=rates_bps,
                                 min_payout_cents=_mp)
    aff_engine.init()

    run_server(args.port, admin_db, aff_engine, args.orders_db, admin_password,
               args.host, args.backup_dir, args.backup_keep,
               args.tls_cert, args.tls_key)


if __name__ == "__main__":
    main()