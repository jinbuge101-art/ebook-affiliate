"""订单库持久收据与补偿队列。调用者持有 BEGIN IMMEDIATE 写锁。"""
import hashlib
import hmac
import json
import logging
import re

SCHEMA = """
CREATE TABLE IF NOT EXISTS online_orders (
    order_ref TEXT PRIMARY KEY REFERENCES orders(order_ref),
    edition TEXT NOT NULL,
    owner_digest BLOB NOT NULL,
    channel TEXT NOT NULL,
    merchant TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_events (
    id INTEGER PRIMARY KEY,
    business_key TEXT UNIQUE NOT NULL,
    order_ref TEXT NOT NULL REFERENCES orders(order_ref),
    kind TEXT NOT NULL CHECK(kind IN ('sale','refund')),
    txn_ref TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(typeof(amount_cents)='integer' AND amount_cents>0),
    received_utc INTEGER NOT NULL,
    done INTEGER NOT NULL DEFAULT 0 CHECK(done IN (0,1))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_sale ON order_events(order_ref) WHERE kind='sale';
CREATE INDEX IF NOT EXISTS event_queue ON order_events(done,order_ref,id);
CREATE TABLE IF NOT EXISTS callback_receipts (
    channel TEXT NOT NULL, merchant TEXT NOT NULL, event_id TEXT NOT NULL,
    event_key TEXT NOT NULL REFERENCES order_events(business_key),
    PRIMARY KEY(channel,merchant,event_id)
);
CREATE TABLE IF NOT EXISTS order_notifications (
    event_id INTEGER PRIMARY KEY REFERENCES order_events(id),
    notification_id TEXT UNIQUE NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    delivered_at INTEGER
);
"""


class Rejected(Exception):
    def __init__(self, status=409):
        self.status = status
        super().__init__("callback_rejected")


def validate(config, event, raw, signature, refund, now):
    """隔离模拟通道契约。签原始字节，严禁由请求选择密钥或通道。"""
    if not (config.channel and config.merchant and config.pay_secret):
        raise Rejected(503)
    expected = hmac.digest(config.pay_secret.encode(), raw, "sha256").hex()
    if not (re.fullmatch("[a-f0-9]{64}", signature) and hmac.compare_digest(expected, signature)):
        raise Rejected(401)
    fields = {"channel", "merchant", "event_id", "kind", "order_ref", "txn_ref",
              "buyer_id", "book_key", "edition", "currency", "amount_cents", "ts"}
    if refund:
        fields.add("refund_ref")
    if set(event) != fields or type(event["ts"]) is not int or type(event["amount_cents"]) is not int:
        raise Rejected(400)
    for name in fields - {"ts", "amount_cents"}:
        value = event[name]
        if (not isinstance(value, str) or not value or len(value) > 320
                or not value.isprintable() or value != value.strip()):
            raise Rejected(400)
    if not -30 <= now - event["ts"] <= 300:
        raise Rejected(401)
    if (event["kind"] != ("refund_success" if refund else "payment_success")
            or config.channel != event["channel"] or config.merchant != event["merchant"]
            or event["currency"] != "CNY" or not 0 < event["amount_cents"] <= 10**15):
        raise Rejected()


def key(channel, merchant, kind, ref):
    return json.dumps([channel, merchant, kind, ref], ensure_ascii=False, separators=(",", ":"))


def record(db, event, refund, now, local_time):
    ref, amount = event["order_ref"], event["amount_cents"]
    row = db.execute("""SELECT o.*,v.edition,v.channel,v.merchant FROM orders o
                         JOIN online_orders v USING(order_ref) WHERE order_ref=?""", (ref,)).fetchone()
    if not row or any(row[f] != event[f] for f in (
            "buyer_id", "book_key", "currency", "edition", "channel", "merchant")):
        raise Rejected()
    kind = "refund" if refund else "sale"
    txn = event["txn_ref"]
    business = key(row["channel"], row["merchant"], kind, event.get("refund_ref", txn))
    identity = (row["channel"], row["merchant"], event["event_id"])
    receipt = db.execute("""SELECT event_key FROM callback_receipts
                            WHERE channel=? AND merchant=? AND event_id=?""", identity).fetchone()
    if receipt and receipt[0] != business:
        raise Rejected()
    old = db.execute("""SELECT order_ref,txn_ref,amount_cents FROM order_events
                        WHERE business_key=?""", (business,)).fetchone()
    if old:
        if tuple(old) != (ref, txn, amount):
            raise Rejected()
    else:
        if refund:
            sale = db.execute("SELECT txn_ref FROM order_events WHERE order_ref=? AND kind='sale'",
                              (ref,)).fetchone()
            total = db.execute("""SELECT coalesce(sum(amount_cents),0) FROM order_events
                                 WHERE order_ref=? AND kind='refund'""", (ref,)).fetchone()[0]
            if (not sale or sale[0] != txn or row["status"] not in ("paid", "released", "review")
                    or amount + total > row["amount_cents"]):
                raise Rejected()
            status = "refunded" if amount == row["amount_cents"] else "review"
            db.execute("UPDATE orders SET status=?, refunded_at=? WHERE order_ref=?",
                       (status, local_time, ref))
            if status == "refunded":
                # 全额退款必须当场废掉已发出的解锁码（P0）。
                # 以前回调路径只改单 + 给分销引擎发退款事件，activation_v2 里
                # 那条 grant 还在，买家退款后仍能继续用旧码解锁 —— 白嫖全书。
                # 与 manual_refund 语义一致：改单、废码同一事务完成；
                # 部分退款（review）不动码，等人工判断。
                import activation_v2

                try:
                    activation_v2.revoke_order(db, ref, reason="refund_callback")
                except Exception:  # noqa: BLE001 废码失败不能阻断退款落账
                    logging.getLogger(__name__).exception(
                        "退款回调作废解锁码失败 ref=%s", ref)
        else:
            if (amount != row["amount_cents"] or db.execute(
                    "UPDATE orders SET status='paid', paid_at=? WHERE order_ref=? AND status='unpaid'",
                    (local_time, ref)).rowcount != 1):
                raise Rejected()
        enqueue(db, business, ref, kind, txn, amount, now)
    if not receipt:
        db.execute("INSERT INTO callback_receipts VALUES (?,?,?,?)", (*identity, business))


def enqueue(db, business, ref, kind, txn, amount, now):
    db.execute("""INSERT INTO order_events
                  (business_key,order_ref,kind,txn_ref,amount_cents,received_utc)
                  VALUES (?,?,?,?,?,?)""", (business, ref, kind, txn, amount, now))


def complete(db, business_key):
    db.execute("UPDATE order_events SET done=1 WHERE business_key=?", (business_key,))
    db.execute("""INSERT OR IGNORE INTO order_notifications(event_id)
                  SELECT id FROM order_events WHERE business_key=?""", (business_key,))


def manual_refund(db, ref, amount, *, reason=None):
    """仅限人工确认的收款码订单：改单、废码、退款入队，一次事务完成。

    以前这里 enqueue 后立刻 complete()，而 drain 只捞 done=0，于是退款事件
    永远到不了分销引擎：佣金不撤销、解锁码不作废。现在留 done=0 交给
    drain（支付回调 / 兜底线程 / drain 子命令）消费；幂等：已入队直接返回旧键。
    """
    import logging
    import time

    import activation_v2

    sale = key("manual", "qr", "sale", ref)
    if not db.execute("SELECT 1 FROM order_events WHERE business_key=? AND done=1 AND amount_cents=?",
                      (sale, amount)).fetchone():
        raise Rejected()
    business = key("manual", "qr", "refund", ref)
    if db.execute("SELECT 1 FROM order_events WHERE business_key=?", (business,)).fetchone():
        return business

    db.execute("""UPDATE orders SET status='refunded', refunded_at=?
                  WHERE order_ref=? AND status IN ('paid','released','review')""",
               (time.strftime("%Y-%m-%d %H:%M:%S"), ref))

    revoke = getattr(activation_v2, "revoke_order", None)
    if not callable(revoke):
        logging.getLogger(__name__).warning(
            "activation_v2 缺少 revoke_order，退款未作废解锁码 ref=%s", ref)
    else:
        try:
            revoke(db, ref, reason=reason)
        except Exception:  # noqa: BLE001 废码失败不能阻断退款入队
            logging.getLogger(__name__).exception("退款作废解锁码失败 ref=%s", ref)

    enqueue(db, business, ref, "refund", ref, amount, int(time.time()))
    return business
