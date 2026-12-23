"""卖家收款码直收 —— 让客户上传自己的收款码就能开卖。

设计目标（用户原话）：
  「客户只要自己上传他自己的二维码，他就可以就可以了，或者说他的微信账号、
   微信收款二维码，不用那么麻烦啊，你这样太麻烦的话，客户没有办法裂变了」

所以本模块刻意**不接任何支付网关**，不做商户号、不做 API 签名、不做回调验签。
流程是：

  1. 卖家在后台「收款设置」里上传微信/支付宝收款码图片（或填收款链接）
  2. 买家下单 → 页面显示卖家收款码 + 订单号 + 应付金额
  3. 买家扫码付款，在页面填「付款备注/订单号」或直接点「我已付款」
  4. 订单进入 paid_pending_confirm（待确认）
  5. 卖家收到钱后点「确认收款」→ 订单转 paid → 自动出加密书 → 买家下载

这跟微商、知识付费圈子里的实际做法一致：**信任 + 人工确认**，零费率、零资质、
三分钟能开卖。要接支付宝当面付这类自动到账的，作为可选项并存，不强制。

核心表：
  pay_qr        —— 卖家收款码（可多套：微信 / 支付宝 / 其他）
  pay_confirm   —— 待确认队列（谁付了、付了多少、卖家确认了没）
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from urllib.parse import urlsplit
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------- 常量

STATUS_UNPAID = "unpaid"                     # 刚下单，还没付
STATUS_PENDING = "paid_pending_confirm"      # 买家说付了，等卖家确认
STATUS_PAID = "paid"                         # 卖家确认到账
STATUS_REJECTED = "pay_rejected"             # 卖家核对没收到，驳回
STATUS_CANCELLED = "cancelled"

QR_KINDS = ("wechat", "alipay", "other")

MAX_QR_BYTES = 2 * 1024 * 1024               # 单张收款码上限 2MB
ALLOWED_IMG_MAGIC = {
    b"\x89PNG\r\n\x1a\n": "png",
    b"\xff\xd8\xff": "jpg",
    b"GIF87a": "gif",
    b"GIF89a": "gif",
    b"RIFF": "webp",                          # 后面还要校验 WEBP 标记
}

# 订单号格式：只允许大写字母数字与短横线，防止拼进 SQL / 路径
ORDER_REF_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-]{5,63}$")


class PayQRError(Exception):
    pass


# ---------------------------------------------------------------- 建表

SCHEMA = """
CREATE TABLE IF NOT EXISTS pay_qr (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,              -- wechat / alipay / other
    label         TEXT NOT NULL DEFAULT '',
    image_b64     TEXT NOT NULL DEFAULT '',   -- 收款码图片（base64，不含 data: 前缀）
    image_mime    TEXT NOT NULL DEFAULT 'image/png',
    pay_url       TEXT NOT NULL DEFAULT '',   -- 也可给收款链接（如赞赏码/收钱码跳转）
    account_name  TEXT NOT NULL DEFAULT '',   -- 收款人昵称，显示给买家
    enabled       INTEGER NOT NULL DEFAULT 1,
    sort_order    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pay_confirm (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_ref     TEXT NOT NULL,
    buyer_id      TEXT NOT NULL DEFAULT '',
    amount_cents  INTEGER NOT NULL DEFAULT 0,
    channel       TEXT NOT NULL DEFAULT '',   -- 买家说用哪个码付的
    note          TEXT NOT NULL DEFAULT '',   -- 买家填的付款备注 / 尾号
    claimed_at    TEXT NOT NULL,
    confirmed_at  TEXT,
    rejected_at   TEXT,
    reject_reason TEXT NOT NULL DEFAULT '',
    reviewer      TEXT NOT NULL DEFAULT '',
    UNIQUE(order_ref)
);
"""


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def connect(path: str) -> sqlite3.Connection:
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db(path: str) -> None:
    con = connect(path)
    try:
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------- 收款码管理

def _sniff_image(raw: bytes) -> str:
    """只靠文件头判断图片类型，不信任扩展名与客户端 Content-Type。"""
    for magic, kind in ALLOWED_IMG_MAGIC.items():
        if raw.startswith(magic):
            if kind == "webp":
                if len(raw) >= 12 and raw[8:12] == b"WEBP":
                    return "image/webp"
                continue
            return "image/" + kind
    raise PayQRError("不是有效的图片文件（仅支持 PNG / JPG / GIF / WEBP）")


@contextmanager
def _transaction(db_path, conn):
    if conn is not None:
        if not conn.in_transaction:
            raise PayQRError("确认操作需要写事务")
        yield conn
        return
    init_db(db_path)
    db = connect(db_path)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def save_qr(
    db_path: str,
    kind: str,
    image_bytes: bytes = b"",
    label: str = "",
    pay_url: str = "",
    account_name: str = "",
    enabled: bool = True,
    *, conn=None,
) -> Dict[str, Any]:
    """保存/更新一套收款码。同一 kind 覆盖旧的，避免越传越乱。"""
    if kind not in QR_KINDS:
        raise PayQRError(f"收款码类型必须是 {QR_KINDS} 之一")
    if pay_url:
        url = urlsplit(pay_url)
        if url.scheme != "https" or not url.hostname or url.username is not None:
            raise PayQRError("收款链接必须使用 HTTPS")
    if not image_bytes and not pay_url:
        raise PayQRError("必须上传收款码图片，或填一个收款链接")
    if image_bytes:
        if len(image_bytes) > MAX_QR_BYTES:
            raise PayQRError(f"图片超过 {MAX_QR_BYTES // 1024 // 1024}MB，请压缩后再传")
        mime = _sniff_image(image_bytes)
        b64 = base64.b64encode(image_bytes).decode()
    else:
        mime, b64 = "", ""

    with _transaction(db_path, conn) as con:
        t = now_text()
        old = con.execute("SELECT id FROM pay_qr WHERE kind = ?", (kind,)).fetchone()
        if old:
            con.execute(
                """UPDATE pay_qr SET label=?, image_b64=?, image_mime=?, pay_url=?,
                   account_name=?, enabled=?, updated_at=? WHERE kind=?""",
                (label, b64, mime, pay_url, account_name, 1 if enabled else 0, t, kind),
            )
            qr_id = old["id"]
        else:
            cur = con.execute(
                """INSERT INTO pay_qr (kind, label, image_b64, image_mime, pay_url,
                   account_name, enabled, sort_order, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (kind, label, b64, mime, pay_url, account_name,
                 1 if enabled else 0, len(QR_KINDS), t, t),
            )
            qr_id = cur.lastrowid
        return {"ok": True, "id": qr_id, "kind": kind, "has_image": bool(b64),
                "mime": mime, "pay_url": pay_url}


def list_qr(db_path: str, only_enabled: bool = True) -> List[Dict[str, Any]]:
    init_db(db_path)
    con = connect(db_path)
    try:
        sql = "SELECT * FROM pay_qr"
        if only_enabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY sort_order, id"
        out = []
        for r in con.execute(sql):
            out.append({
                "id": r["id"], "kind": r["kind"], "label": r["label"],
                "account_name": r["account_name"], "enabled": bool(r["enabled"]),
                "pay_url": r["pay_url"], "has_image": bool(r["image_b64"]),
                "image_mime": r["image_mime"],
                # 不把整张 base64 塞进列表响应，单独走 /api/payqr/image/<id>
                "image_bytes": len(r["image_b64"]) * 3 // 4 if r["image_b64"] else 0,
            })
        return out
    finally:
        con.close()


def get_qr_image(db_path: str, qr_id: int) -> Optional[tuple]:
    con = connect(db_path)
    try:
        r = con.execute("SELECT image_b64, image_mime FROM pay_qr WHERE id=?",
                        (qr_id,)).fetchone()
        if not r or not r["image_b64"]:
            return None
        return (base64.b64decode(r["image_b64"]), r["image_mime"] or "image/png")
    finally:
        con.close()


def delete_qr(db_path: str, kind: str) -> bool:
    con = connect(db_path)
    try:
        cur = con.execute("DELETE FROM pay_qr WHERE kind=?", (kind,))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def has_any_qr(db_path: str) -> bool:
    """卖家能不能开卖，就看有没有至少一套启用的收款码。"""
    try:
        return len(list_qr(db_path, only_enabled=True)) > 0
    except Exception:
        return False


# ---------------------------------------------------------------- 买家侧

def buyer_pay_info(db_path: str, order_ref: str, amount_cents: int,
                   book_title: str = "") -> Dict[str, Any]:
    """给买家看的付款页数据：卖家收款码 + 订单号 + 金额。"""
    if not ORDER_REF_RE.match(order_ref or ""):
        raise PayQRError("订单号格式不对")
    qrs = list_qr(db_path, only_enabled=True)
    if not qrs:
        raise PayQRError("卖家还没配置收款码，暂时无法付款")
    # 金额拆成「元」显示，同时给出建议备注（订单号后 6 位，方便卖家核对）
    return {
        "order_ref": order_ref,
        "amount_yuan": f"{amount_cents / 100:.2f}",
        "amount_cents": amount_cents,
        "book_title": book_title,
        "suggest_note": order_ref[-6:],
        "channels": qrs,
        "tip": "扫码付款后，请回来点「我已付款」并填上付款备注（如订单号后 6 位），卖家核对后会自动发书。",
    }


def claim_paid(db_path: str, order_ref: str, buyer_id: str = "",
               amount_cents: int = 0, channel: str = "",
               note: str = "") -> Dict[str, Any]:
    """买家点「我已付款」。幂等：重复点只更新备注，不重复入队。"""
    if not ORDER_REF_RE.match(order_ref or ""):
        raise PayQRError("订单号格式不对")
    if channel and channel not in QR_KINDS:
        raise PayQRError("渠道不对")
    init_db(db_path)
    con = connect(db_path)
    try:
        t = now_text()
        row = con.execute("SELECT * FROM pay_confirm WHERE order_ref=?",
                          (order_ref,)).fetchone()
        if row:
            if row["confirmed_at"]:
                return {"ok": True, "state": STATUS_PAID, "already": True}
            if row["rejected_at"]:
                # 被驳回过再点，重新入队
                con.execute(
                    """UPDATE pay_confirm SET claimed_at=?, note=?, channel=?,
                       rejected_at=NULL, reject_reason='' WHERE order_ref=?""",
                    (t, note[:200], channel, order_ref),
                )
                con.commit()
                return {"ok": True, "state": STATUS_PENDING, "requeued": True}
            con.execute(
                "UPDATE pay_confirm SET claimed_at=?, note=?, channel=? WHERE order_ref=?",
                (t, note[:200], channel, order_ref),
            )
            con.commit()
            return {"ok": True, "state": STATUS_PENDING, "updated": True}

        con.execute(
            """INSERT INTO pay_confirm (order_ref, buyer_id, amount_cents, channel,
               note, claimed_at) VALUES (?,?,?,?,?,?)""",
            (order_ref, buyer_id[:64], int(amount_cents), channel, note[:200], t),
        )
        con.commit()
        return {"ok": True, "state": STATUS_PENDING, "created": True}
    finally:
        con.close()


def confirm_paid(db_path: str, order_ref: str, reviewer: str = "admin",
                 amount_cents: Optional[int] = None) -> Dict[str, Any]:
    """卖家点「确认收款」→ 订单可发书。金额可校正（买家少付时改实数）。"""
    init_db(db_path)
    con = connect(db_path)
    try:
        row = con.execute("SELECT * FROM pay_confirm WHERE order_ref=?",
                          (order_ref,)).fetchone()
        if not row:
            raise PayQRError("这笔订单没有待确认记录")
        if row["confirmed_at"]:
            return {"ok": True, "already": True, "confirmed_at": row["confirmed_at"]}
        t = now_text()
        amt = int(amount_cents) if amount_cents is not None else row["amount_cents"]
        con.execute(
            """UPDATE pay_confirm SET confirmed_at=?, reviewer=?, amount_cents=?
               WHERE order_ref=?""",
            (t, reviewer[:64], amt, order_ref),
        )
        con.commit()
        return {"ok": True, "order_ref": order_ref, "amount_cents": amt,
                "confirmed_at": t}
    finally:
        con.close()


# ---------------------------------------------------------------- 发货闭环

def fulfill_order(db_path: str, order_ref: str, reviewer: str = "admin",
                  amount_cents: Optional[int] = None,
                  act_secret: str = "", *, conn=None) -> Dict[str, Any]:
    """复用确认事务。在线单只交付 v2 码，旧单仍按原算法交付。"""
    import ebook_orders
    import activation_v2
    import order_events
    with _transaction(db_path, conn) as con:
        row = con.execute("SELECT * FROM pay_confirm WHERE order_ref=?", (order_ref,)).fetchone()
        if not row or row["rejected_at"]:
            raise PayQRError("没有可确认的收款记录")
        if row["confirmed_at"]:
            return {"ok": True, "already": True, "delivered": False,
                    "confirmed_at": row["confirmed_at"]}
        amt = amount_cents if amount_cents is not None else row["amount_cents"]
        if not ebook_orders.valid_amount(amt):
            raise PayQRError("金额必须为正整数分")
        t = ebook_orders.now_text()
        tables = {item[1] for item in con.execute("PRAGMA table_list") if item[2] == "table"}
        if "orders" not in tables:
            raise PayQRError("缺订单库，不可确认")
        order = con.execute("SELECT * FROM orders WHERE order_ref=?", (order_ref,)).fetchone()
        if not order or order["status"] != "unpaid" or amt != order["amount_cents"]:
            raise PayQRError("订单状态或金额不符")
        online = None
        if "online_orders" in tables:
            online = con.execute("SELECT * FROM online_orders WHERE order_ref=?", (order_ref,)).fetchone()
        activation = order["activation"]
        if not online and not activation:
            if not act_secret.strip() or act_secret == "__UNSET__":
                raise PayQRError("旧书发码密钥未配置")
            activation = ebook_orders.make_activation(order["buyer_id"], order["book_key"], act_secret)
        con.execute("""UPDATE pay_confirm SET confirmed_at=?, reviewer=?, amount_cents=?
                       WHERE order_ref=?""", (t, reviewer[:64], amt, order_ref))
        con.execute("UPDATE orders SET status='paid', activation=?, paid_at=? WHERE order_ref=?",
                    (activation, t, order_ref))
        if online:
            key = activation_v2.load_key(ebook_orders.required_env("EBOOK_V2_KEY"))
            activation = activation_v2.issue_v2(con, order_ref, key, edition=online["edition"],
                                                kid=os.environ.get("EBOOK_V2_KID", "v1"))
            event_key = order_events.key("manual", "qr", "sale", order_ref)
            order_events.enqueue(con, event_key, order_ref, "sale", order_ref, amt, int(time.time()))
            # 后台持有分销事务，同步记佣。独立调用由补偿扫描处理。
            if conn is not None:
                order_events.complete(con, event_key)
        return {"ok": True, "order_ref": order_ref, "amount_cents": amt,
                "confirmed_at": t, "activation": activation, "delivered": True,
                "buyer_id": order["buyer_id"], "book_key": order["book_key"]}


def sync_order_status(db_path: str, order_ref: str, status: str = "paid") -> Dict[str, Any]:
    """把确认结果同步到 orders 表，让发书链路认这笔单。

    不做静默兜底：orders 表不存在就如实返回 skipped_reason，
    由调用方决定要不要报警——吞异常会让「确认了收款却没发书」变成幽灵 bug。
    """
    con = connect(db_path)
    try:
        has = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='orders'"
        ).fetchone()
        if not has:
            return {"ok": False, "skipped_reason": "no_orders_table"}
        cur = con.execute(
            "UPDATE orders SET status=? WHERE order_ref=? AND status='unpaid' "
            "AND activation<>'' AND refunded_at IS NULL", (status, order_ref)
        )
        con.commit()
        if cur.rowcount == 0:
            return {"ok": False, "skipped_reason": "order_not_found"}
        return {"ok": True, "updated": cur.rowcount, "status": status}
    finally:
        con.close()


def reject_paid(db_path: str, order_ref: str, reason: str = "",
                reviewer: str = "admin") -> Dict[str, Any]:
    """卖家核对后没收到钱 → 驳回，买家可以重新提交。"""
    con = connect(db_path)
    try:
        row = con.execute("SELECT * FROM pay_confirm WHERE order_ref=?",
                          (order_ref,)).fetchone()
        if not row:
            raise PayQRError("这笔订单没有待确认记录")
        if row["confirmed_at"]:
            raise PayQRError("这笔已经确认收款，不能驳回")
        t = now_text()
        con.execute(
            """UPDATE pay_confirm SET rejected_at=?, reject_reason=?, reviewer=?
               WHERE order_ref=?""",
            (t, reason[:200], reviewer[:64], order_ref),
        )
        con.commit()
        return {"ok": True, "order_ref": order_ref, "rejected_at": t}
    finally:
        con.close()


def list_pending(db_path: str) -> List[Dict[str, Any]]:
    """卖家后台的「待确认收款」队列。"""
    init_db(db_path)
    con = connect(db_path)
    try:
        out = []
        for r in con.execute(
            """SELECT * FROM pay_confirm
               WHERE confirmed_at IS NULL AND rejected_at IS NULL
               ORDER BY claimed_at DESC LIMIT 500"""
        ):
            out.append({
                "order_ref": r["order_ref"], "buyer_id": r["buyer_id"],
                "amount_yuan": f"{r['amount_cents'] / 100:.2f}",
                "channel": r["channel"], "note": r["note"],
                "claimed_at": r["claimed_at"],
            })
        return out
    finally:
        con.close()


def order_state(db_path: str, order_ref: str) -> Dict[str, Any]:
    """订单在「收款」这一环的真实状态，给买家页和后台共用。"""
    con = connect(db_path)
    try:
        r = con.execute("SELECT * FROM pay_confirm WHERE order_ref=?",
                        (order_ref,)).fetchone()
        if not r:
            return {"order_ref": order_ref, "state": STATUS_UNPAID}
        if r["confirmed_at"]:
            return {"order_ref": order_ref, "state": STATUS_PAID,
                    "confirmed_at": r["confirmed_at"],
                    "amount_yuan": f"{r['amount_cents'] / 100:.2f}"}
        if r["rejected_at"]:
            return {"order_ref": order_ref, "state": STATUS_REJECTED,
                    "reason": r["reject_reason"], "rejected_at": r["rejected_at"]}
        return {"order_ref": order_ref, "state": STATUS_PENDING,
                "claimed_at": r["claimed_at"], "note": r["note"]}
    finally:
        con.close()


# ---------------------------------------------------------------- 自检

def selftest(db_path: str) -> int:
    """跑完返回通过数，失败抛异常。用临时库，不动生产数据。"""
    import shutil
    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="payqr_")
    db = os.path.join(tmpdir, "t.db")
    passed = 0

    def check(name, cond):
        nonlocal passed
        if not cond:
            raise AssertionError(f"[FAIL] {name}")
        passed += 1
        print(f"  [PASS] {name}")

    try:
        init_db(db)

        # 1. 没配收款码时不能付款
        check("1. 未配置收款码 → 拒绝付款",
              not has_any_qr(db))

        # 2. 假图片被拒（不看扩展名，只看文件头）
        try:
            save_qr(db, "wechat", image_bytes=b"not an image at all")
            raise AssertionError("假图片居然通过了")
        except PayQRError:
            check("2. 非图片文件被拒（验文件头）", True)

        # 3. 真 PNG 能存
        png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
        r = save_qr(db, "wechat", image_bytes=png, label="我的微信码",
                    account_name="阿进")
        check("3. 真 PNG 收款码保存成功", r["ok"] and r["has_image"])

        # 4. 同 kind 覆盖，不重复堆积
        save_qr(db, "wechat", image_bytes=png, label="改过的名字")
        check("4. 同渠道覆盖不堆积", len(list_qr(db)) == 1)

        # 5. 支付宝码也能加
        save_qr(db, "alipay", image_bytes=png, label="支付宝码")
        check("5. 可加多渠道收款码", len(list_qr(db)) == 2)

        # 6. 卖家能开卖了
        check("6. 有码即视为可开卖", has_any_qr(db))

        # 7. 买家付款页拿到码和金额
        info = buyer_pay_info(db, "ORD20261221001", 9900, "测试书")
        check("7. 买家付款页有码有金额",
              info["amount_yuan"] == "99.00" and len(info["channels"]) == 2)
        check("8. 建议备注=订单号后6位", info["suggest_note"] == "221001")

        # 9. 非法订单号被拒
        try:
            buyer_pay_info(db, "'; DROP TABLE pay_qr;--", 100)
            raise AssertionError("非法订单号居然通过")
        except PayQRError:
            check("9. 非法订单号被拒（防注入）", True)

        # 10. 买家点已付款 → 入队
        c = claim_paid(db, "ORD20261221001", "buyer-1", 9900, "wechat", "210001")
        check("10. 买家报付款 → 待确认", c["state"] == STATUS_PENDING)

        # 11. 重复点幂等
        c2 = claim_paid(db, "ORD20261221001", "buyer-1", 9900, "wechat", "210001")
        check("11. 重复点已付款幂等", c2.get("updated") or c2.get("created") is not True)
        check("12. 队列里只有 1 条", len(list_pending(db)) == 1)

        # 13. 状态查询
        st = order_state(db, "ORD20261221001")
        check("13. 订单状态=待确认", st["state"] == STATUS_PENDING)

        # 14. 卖家驳回
        reject_paid(db, "ORD20261221001", "没收到这笔")
        check("14. 驳回后状态=已驳回",
              order_state(db, "ORD20261221001")["state"] == STATUS_REJECTED)
        check("15. 驳回后不在待确认队列", len(list_pending(db)) == 0)

        # 16. 驳回后买家可重新提交
        c3 = claim_paid(db, "ORD20261221001", "buyer-1", 9900, "wechat", "210001")
        check("16. 驳回后可重新提交", c3["state"] == STATUS_PENDING)

        # 17. 卖家确认收款
        cf = confirm_paid(db, "ORD20261221001", "admin")
        check("17. 确认收款成功", cf["ok"] and cf["amount_cents"] == 9900)
        check("18. 确认后状态=已付款",
              order_state(db, "ORD20261221001")["state"] == STATUS_PAID)

        # 19. 已确认不能再驳回
        try:
            reject_paid(db, "ORD20261221001", "手滑")
            raise AssertionError("已确认的居然能驳回")
        except PayQRError:
            check("19. 已确认收款禁止驳回", True)

        # 20. 已确认的重复确认幂等
        cf2 = confirm_paid(db, "ORD20261221001")
        check("20. 重复确认幂等", cf2.get("already") is True)

        # 21. 买家少付时卖家可改实数
        claim_paid(db, "ORD20261221002", "buyer-2", 100, "alipay", "少付")
        cf3 = confirm_paid(db, "ORD20261221002", "admin", amount_cents=50)
        check("21. 可校正实收金额", cf3["amount_cents"] == 50)

        # 22. 删除收款码后不能再卖
        delete_qr(db, "wechat")
        delete_qr(db, "alipay")
        check("22. 删完码后不能再卖", not has_any_qr(db))

        # 23. 无码时买家页报错
        try:
            buyer_pay_info(db, "ORD20261221003", 100)
            raise AssertionError("无码居然能付款")
        except PayQRError:
            check("23. 无码时买家页明确报错", True)

        # 24. 收款链接模式（不上传图，只给链接）
        save_qr(db, "other", pay_url="https://example.com/pay", label="赞赏码")
        check("24. 支持只填收款链接", has_any_qr(db))

        # 25. 图片能被取回（后台展示用）
        save_qr(db, "wechat", image_bytes=png)
        qrs = list_qr(db)
        wid = [q for q in qrs if q["kind"] == "wechat"][0]["id"]
        img = get_qr_image(db, wid)
        check("25. 收款码图片可取回", img is not None and img[0] == png)

        print(f"\n  自检完成: {passed} 通过, 0 失败")
        return passed
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        print("=" * 60)
        selftest(":memory:")
        print("=" * 60)
    else:
        print("用法: python pay_qr.py --selftest")
