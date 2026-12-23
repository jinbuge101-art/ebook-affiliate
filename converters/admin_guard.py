"""Single-admin write controls. The browser retains only its CSRF value in memory."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import urlparse

import admin_security as sec
import ebook_orders
import pay_qr
import order_events

COOKIE = "__Host-admin"
TTL = 120
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
FUNDS = re.compile(
    r"/api/(?:payouts/[^/]+/(approve|pay|reject)|orders/[^/]+/(refund|clawback)"
    r"|orders/manual|payqr/(confirm|reject|save|delete)|settings)"
)


class Denied(Exception):
    def __init__(self, message="请求已拒绝", status=403):
        super().__init__(message)
        self.status = status


class BadOTP(Denied):
    pass


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS admin_otp (
        id INTEGER PRIMARY KEY CHECK(id=1), last_step INTEGER NOT NULL)""")
    conn.execute("INSERT OR IGNORE INTO admin_otp VALUES(1,-1)")
    conn.execute("""CREATE TABLE IF NOT EXISTS admin_tickets (
        digest TEXT PRIMARY KEY, session_digest TEXT NOT NULL,
        intent_digest TEXT NOT NULL, expires INTEGER NOT NULL)""")


def cookie(token, ttl):
    return f"{COOKIE}={token}; Path=/; Max-Age={ttl}; Secure; HttpOnly; SameSite=Strict"


def read_cookie(headers):
    vals = [s.strip()[len(COOKIE)+1:] for s in headers.get("Cookie", "").split(";")
            if s.strip().startswith(COOKIE + "=")]
    return vals[0] if len(vals) == 1 and TOKEN.fullmatch(vals[0]) else ""


def origin(port):
    url = os.getenv("ADMIN_ORIGIN") or f"https://127.0.0.1:{port}"
    parsed = urlparse(url)
    if (not parsed.hostname or parsed.username is not None or
            url != f"https://{parsed.netloc}" or not parsed.port and ":" in parsed.netloc):
        raise ValueError("ADMIN_ORIGIN 须为固定的 HTTPS 来源，不含路径")
    return url


def check_transport(handler, proxies):
    import ssl
    h = handler.headers
    expected = handler.admin_origin
    if (len(h.get_all("Host", [])) != 1 or h.get("Host") != urlparse(expected).netloc
            or len(h.get_all("Cookie", [])) > 1):
        raise Denied()
    if not isinstance(handler.connection, ssl.SSLSocket):
        if handler.client_address[0] not in proxies or h.get_all("X-Forwarded-Proto") != ["https"]:
            raise Denied()


def check_write(handler, session):
    h = handler.headers
    if (not session or h.get_all("Origin") != [handler.admin_origin]
            or len(set(k.lower() for k in h)) != len(h)
            or h.get_content_type() != "application/json"
            or "Transfer-Encoding" in h or not h.get("Content-Length", "").isascii()
            or not h.get("Content-Length", "").isdecimal()):
        raise Denied()
    supplied = h.get("X-CSRF-Token", "")
    if not TOKEN.fullmatch(supplied) or not hmac.compare_digest(session["csrf"], supplied):
        raise Denied()


def _fernet():
    # cryptography is already required for TLS. Never ship the key with DB backups.
    from cryptography.fernet import Fernet
    path = os.environ.get("ADMIN_TOTP_KEY_FILE")
    if not path:
        raise Denied("请配置独立的 ADMIN_TOTP_KEY_FILE")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as key:
        info = os.fstat(key.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != 32:
            raise Denied("TOTP 密钥必须为长度 32 字节的普通文件")
        if os.name == "posix" and (info.st_uid != os.getuid()
                                   or stat.S_IMODE(info.st_mode) != 0o600):
            raise Denied("TOTP 密钥必须由服务账户持有，权限 0600，长度 32 字节")
        return Fernet(base64.urlsafe_b64encode(key.read()))


def enroll(db):
    """Local-only provisioning. Never print the seed to stdout, log or report."""
    import getpass
    if db.get_2fa():
        raise Denied("已有绑定记录，请停机核身后再重绑")
    cipher = _fernet()
    secret = sec.generate_totp_secret()
    with open("/dev/tty", "w", encoding="utf-8") as tty:
        print("请手工录入验证器，切勿截屏或保存终端输出", secret, file=tty, flush=True)
        code = getpass.getpass("当前动态验证码 ", stream=tty)
    now = int(time.time())
    if not re.fullmatch("[0-9]{6}", code) or not sec.verify_totp(secret, code, now, 0):
        raise Denied("绑定失败")
    conn = db._conn()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""INSERT INTO admin_2fa (id, secret, enabled, created_at, confirmed_at)
                        VALUES (1,?,1,datetime('now'),datetime('now'))""",
                     ("v2:" + cipher.encrypt(secret.encode()).decode(),))
        conn.execute("UPDATE admin_otp SET last_step=? WHERE id=1", (now // sec.TOTP_STEP,))
        conn.execute("""INSERT INTO audit_log(action,actor,details,created_at)
                        VALUES ('enroll_2fa','admin','{}',datetime('now'))""")


def consume_otp(conn, code, now):
    row = conn.execute("SELECT secret FROM admin_2fa WHERE id=1 AND enabled=1").fetchone()
    if not row or not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise BadOTP("请使用当前时间步未使用的动态验证码")
    secret = row[0]
    if secret.startswith("v2:"):
        try:
            secret = _fernet().decrypt(secret[3:].encode()).decode()
        except Exception:
            raise Denied("无法加载动态验证码密钥") from None
    step = now // sec.TOTP_STEP
    if (not sec.verify_totp(secret, code, now, window=0)
            or conn.execute("UPDATE admin_otp SET last_step=? WHERE id=1 AND last_step<?",
                            (step, step)).rowcount != 1):
        raise BadOTP("验证码错误或已使用，请等待下一时间步")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


@contextmanager
def _transaction(handler):
    # Fixed schema names only. No nested transactions, no remote calls under lock.
    engine = handler.aff_engine
    with engine._lock:
        conn = engine._conn
        conn.execute("ATTACH DATABASE ? AS admin_guard", (handler.admin_db.db_path,))
        try:
            conn.execute("ATTACH DATABASE ? AS book_orders", (handler.orders_db_path,))
            try:
                with engine._transaction(write=True):
                    yield conn
            finally:
                conn.execute("DETACH DATABASE book_orders")
        finally:
            conn.execute("DETACH DATABASE admin_guard")


def _row(conn, sql, args):
    row = conn.execute(sql, args).fetchone()
    if not row:
        raise Denied("找不到操作对象", 409)
    return dict(row)


def _snapshot(engine, conn, path, body, mask):
    """Bind every submitted field and reload sensitive rows inside the write lock."""
    action = path.rsplit("/", 1)[1]
    preview = {"操作": path}
    if path.startswith("/api/payouts/"):
        target = path.split("/")[3]
        state = engine.get_payout.__wrapped__(engine, target)
        state["transfer"] = _row(conn, """SELECT r.destination_ref, d.channel, d.status
                FROM payouts p LEFT JOIN payout_requests r ON r.payout_id=p.id
                LEFT JOIN payout_dispatch d ON d.payout_id=p.id WHERE p.id=?""", (target,))
        preview["目的地"] = state["transfer"]["destination_ref"]
        preview.update(收款人=state["affiliate_id"], 金额分=state["amount_cents"],
                       状态=state["status"])
        if action == "pay":
            preview["实付流水"] = body.get("payment_ref", "")
    elif path == "/api/settings":
        state = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM admin_guard.settings")}
        preview.update(原值=mask({k: state.get(k, {}).get("value", "") for k in body}),
                       新值=mask(body))
    elif path == "/api/orders/manual":
        key = body.get("book_key")
        item = ebook_orders.load_books(os.environ.get("EBOOK_BOOKS_FILE", "")).get(key)
        if not item or getattr(item, "edition", None):
            raise Denied("手工补单仅限已配置的旧版离线书")
        state = vars(item)
        preview.update(书目=key, 买家=body.get("buyer_id"), 金额分=body.get("amount_cents"),
                       推荐人=body.get("ref_code"))
    elif path in ("/api/payqr/save", "/api/payqr/delete"):
        state = [dict(r) for r in conn.execute("SELECT * FROM book_orders.pay_qr WHERE kind=?",
                                               (body.get("kind"),))]
        preview.update(渠道=body.get("kind"), 收款人=body.get("account_name", ""),
                       收款链接=body.get("pay_url", ""), 图片摘要=_digest(body.get("image_b64", ""))[:12])
    else:
        ref = body.get("order_ref") if path.startswith("/api/payqr/") else path.split("/")[3]
        order = _row(conn, "SELECT * FROM book_orders.orders WHERE order_ref=?", (ref,))
        state = {"order": order}
        preview.update(订单=ref, 金额分=order["amount_cents"], 币种=order["currency"],
                       买家=order["buyer_id"], 状态=order["status"])
        if path.startswith("/api/payqr/"):
            claim = _row(conn, "SELECT * FROM book_orders.pay_confirm WHERE order_ref=?", (ref,))
            if claim["confirmed_at"] or claim["rejected_at"]:
                raise Denied("报单状态已变化", 409)
            state["claim"] = claim
            preview["报单金额分"] = claim["amount_cents"]
        else:
            if conn.execute("""SELECT 1 FROM book_orders.sqlite_master
                               WHERE type='table' AND name='online_orders'""").fetchone():
                if conn.execute("SELECT 1 FROM book_orders.online_orders WHERE order_ref=?", (ref,)).fetchone():
                    state["online"] = True
            state["commissions"] = [dict(r) for r in conn.execute(
                """SELECT c.* FROM commissions c JOIN conversions v ON v.id=c.conversion_id
                   WHERE v.order_ref=? ORDER BY c.id""", (ref,))]
    return preview, _digest([path, body, state])


def funds(handler, path, body, mask, apply):
    ticket = handler.headers.get("X-Confirm-Ticket")
    session = _digest(handler._read_token())
    with _transaction(handler) as conn:
        if not handler._check_auth():
            raise Denied()
        preview, digest = _snapshot(handler.aff_engine, conn, path, body, mask)
        now = int(time.time())
        if ticket is None:
            ticket = secrets.token_urlsafe(32)
            conn.execute("DELETE FROM admin_tickets WHERE expires<=?", (now,))
            conn.execute("INSERT INTO admin_tickets VALUES(?,?,?,?)",
                         (_digest(ticket), session, digest, now + TTL))
            return 428, {"code": "CONFIRM_REQUIRED", "preview": preview,
                         "ticket": ticket, "expires_in": TTL}
        if not TOKEN.fullmatch(ticket) or conn.execute(
            """DELETE FROM admin_tickets WHERE digest=? AND session_digest=?
               AND intent_digest=? AND expires>?""", (_digest(ticket), session, digest, now)
        ).rowcount != 1:
            raise Denied("票据无效、已过期或操作对象已变化", 409)
        consume_otp(conn, handler.headers.get("X-Confirm-OTP"), now)
        result = apply(conn, path, body)
        conn.execute("""INSERT INTO admin_guard.audit_log(action,details,actor,created_at)
                        VALUES (?,?,?,?)""",
                     ("confirm_" + path.rsplit("/", 1)[1],
                      json.dumps({"target_digest": _digest(path), "cents": preview.get("金额分")}),
                      "admin", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        return 200, result


def execute_order(engine, conn, path, body):
    """Run only within funds(). A manual entry is for legacy offline products only."""
    action = path.rsplit("/", 1)[1]
    ref = body.get("order_ref")
    secret = os.environ.get("EBOOK_ACT_SECRET", "")
    if action == "manual":
        buyer = str(body.get("buyer_id") or "").strip()
        key = body["book_key"]
        amount = body.get("amount_cents")
        code = str(body.get("ref_code") or "").strip()
        if not buyer or type(amount) is not int or not 0 < amount <= 10 ** 13:
            raise Denied("请核对买家和补单金额", 400)
        if not secret.strip() or secret == "__UNSET__":
            raise Denied("激活密钥未配置")
        ref = "ORD" + datetime.now().strftime("%Y%m%d") + secrets.token_hex(4).upper()
        paid_at = body.get("occurred_at") or ebook_orders.now_text()
        activation = ebook_orders.make_activation(buyer, key, secret)
        conn.execute("""INSERT INTO book_orders.orders
            (id,order_ref,buyer_id,book_key,amount_cents,ref_code,activation,status,paid_at,created_at)
            VALUES (?,?,?,?,?,?,?,'paid',?,?)""",
            (secrets.token_hex(16), ref, buyer, key, amount, code, activation, paid_at, paid_at))
        result = {"ok": True, "order_ref": ref, "activation": activation, "amount_cents": amount}
    elif action in ("refund", "clawback"):
        ref = path.split("/")[3]
        order = _row(conn, "SELECT * FROM book_orders.orders WHERE order_ref=?", (ref,))
        if order["status"] not in ("paid", "released"):
            raise Denied("仅可对已付订单登记全额退款", 409)
        refund_key = "admin:" + ref
        online_order = bool(
            conn.execute("""SELECT 1 FROM book_orders.sqlite_master
                            WHERE type='table' AND name='online_orders'""").fetchone()
            and conn.execute("SELECT 1 FROM book_orders.online_orders WHERE order_ref=?",
                             (ref,)).fetchone())
        if online_order:
            try:
                # 本体已在同一事务里改单(status=refunded) + 废码
                # (activation_v2.revoke_order) + 退款事件入队(done=0)。
                refund_key = order_events.manual_refund(
                    conn, ref, order["amount_cents"], reason="admin:" + ref)
            except order_events.Rejected:
                raise Denied("非人工确认的在线订单须走验签退款回调") from None
        refund = engine.apply_refund.__wrapped__(engine, ref, refund_key,
                                                order["amount_cents"], order["currency"])
        if refund["status"] != "void":
            raise Denied("须人工核对退款", 409)
        if online_order:
            # 退款已在同一事务里落到分销引擎，收据可以立即完结；
            # 只有走 outbox 的路径才留 done=0 交给 drain 兜底。
            order_events.complete(conn, refund_key)
        if not online_order:
            # 只有旧版支付通道订单才走这里；在线单的改单已在
            # manual_refund 内完成，不能再拿旧时间戳覆盖。
            conn.execute("""UPDATE book_orders.orders SET status='refunded',refunded_at=?
                            WHERE order_ref=?""", (ebook_orders.now_text(), ref))
        return {"ok": True, "order_ref": ref, "status": "refunded"}
    elif action == "reject":
        conn.execute("""UPDATE book_orders.pay_confirm SET rejected_at=?, reject_reason=?, reviewer='admin'
                        WHERE order_ref=?""", (pay_qr.now_text(), str(body.get("reason", ""))[:200], ref))
        return {"ok": True, "rejected": {"order_ref": ref}}
    elif action == "confirm":
        order = _row(conn, "SELECT * FROM book_orders.orders WHERE order_ref=?", (ref,))
        amount = order["amount_cents"]
        if (order["status"] not in (pay_qr.STATUS_UNPAID, pay_qr.STATUS_PENDING)
                or type(body.get("amount_cents", amount)) is not int
                or body.get("amount_cents", amount) != amount):
            raise Denied("报单状态或金额有误", 409)
        claim = _row(conn, "SELECT * FROM book_orders.pay_confirm WHERE order_ref=?", (ref,))
        if amount != claim["amount_cents"] or amount <= 0:
            raise Denied("报单金额与订单不符", 409)
        rec = pay_qr.fulfill_order("", ref, amount_cents=amount, act_secret=secret, conn=conn)
        if not rec.get("delivered"):
            raise Denied("交付失败", 409)
        buyer, key, code = order["buyer_id"], order["book_key"], order["ref_code"]
        paid_at = rec["confirmed_at"]
        result = {"ok": True, "confirmed": rec}
    elif action == "save":
        image = base64.b64decode(body.get("image_b64", "").split(",")[-1], validate=True)
        url = body.get("pay_url", "")
        if url and (urlparse(url).scheme != "https" or not urlparse(url).hostname):
            raise Denied("收款链接必须使用 HTTPS", 400)
        saved = pay_qr.save_qr("", body["kind"], image, body.get("label", ""), url,
                               body.get("account_name", ""), bool(body.get("enabled", True)), conn=conn)
        return {"ok": True, "saved": saved}
    elif action == "delete":
        deleted = conn.execute("DELETE FROM book_orders.pay_qr WHERE kind=?", (body["kind"],)).rowcount
        return {"ok": True, "deleted": bool(deleted)}
    else:
        raise Denied()
    if code:
        engine.bind_referral.__wrapped__(engine, buyer, code, source="manual")
    commission = engine.record_conversion.__wrapped__(engine, ref, buyer, amount, key, paid_at)
    rows = commission.get("commissions", [])
    result["commission"] = {"total_cents": sum(r["amount_cents"] for r in rows), "levels": len(rows)}
    return result
