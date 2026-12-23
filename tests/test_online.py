"""Loopback memory transport, fresh WAL ledgers and transient keys. No real payments."""
import contextlib
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import hashlib
import hmac
import json
import multiprocessing as mp
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import activation_v2
import ebook_orders as orders
import online_reader
import order_events
from ebook_affiliate import AffiliateEngine

ORIGIN = "https://reader.example.invalid"
NOW = 1780000000
BOOK = "合成书"
EDITION = "demo-2"
SOURCE = ('<html><body><h1>试读</h1>FREE_MARK<h2>一</h2>LOCK_ONE'
          '<img src="data:image/png;base64,iVBORw0KGgo=">END_ONE<h2>二</h2>LOCK_TWO'
          '<img src="data:image/gif;base64,R0lGODlh">END_TWO</body></html>')


def service(cfg):
    return orders.OrderService(cfg, lambda: AffiliateEngine(cfg.aff_db_path))


def request(cfg, url, data=None, *, cookie="", headers=None, transport=True):
    raw = orders.json_text(data).encode() if data is not None else b""
    lines = [("POST" if data is not None else "GET") + " " + url + " HTTP/1.1",
             "Host: reader.example.invalid", "Origin: " + ORIGIN, "Connection: close",
             "Content-Type: application/json", f"Content-Length: {len(raw)}"]
    if transport:
        lines.extend(["X-Real-IP: 192.0.2.1", "X-Forwarded-Proto: https"])
    if cookie:
        lines.append("Cookie: " + cookie)
    lines.extend(headers or [])
    socket = orders.MemorySocket(("\r\n".join(lines) + "\r\n\r\n").encode() + raw)
    with patch.object(orders, "unix_time", return_value=NOW):
        orders.OrderHandler(socket, ("127.0.0.1", 12345), orders.MemoryServer(service(cfg)))
    head, _, body = socket.output.getvalue().partition(b"\r\n\r\n")
    status = int(head.split()[1])
    if b"Cache-Control: no-store" not in head:
        raise AssertionError("missing cache policy")
    return status, head, json.loads(body) if b"application/json" in head else body.decode()


def callback(cfg, event, bad=False):
    raw = orders.json_text(event).encode() + (b" " if bad else b"")
    mac = hmac.digest(cfg.pay_secret.encode(), raw, "sha256").hex()
    route = "/api/refund/callback" if "refund_ref" in event else "/api/pay/callback"
    return request(cfg, route, event, headers=["X-Callback-Signature: " + mac])[0]


def create(cfg):
    status, head, data = request(cfg, "/api/create-order", dict(book_key=BOOK, buyer_id="buyer", ref="C"))
    if status != 200 or b"HttpOnly; Secure; SameSite=Strict" not in head:
        raise AssertionError("checkout failed: %s" % status)
    cookie = re.search(rb"Set-Cookie: ([^;]+)", head)[1].decode()
    event = dict(channel="test", merchant="fixture", event_id="e", kind="payment_success",
                 order_ref=data["order_ref"], txn_ref="txn", buyer_id="buyer", book_key=BOOK,
                 edition=EDITION, currency="CNY", amount_cents=10000, ts=NOW)
    return event, cookie


def init_gate(barrier):
    global gate
    gate = barrier


def pay_worker(cfg, event):
    gate.wait(15)
    return callback(cfg, event)


def init_ledgers(cfg):
    orders.init_db(cfg.db_path)
    with AffiliateEngine(cfg.aff_db_path) as engine:
        engine.create_affiliate("A", "A")
        engine.create_affiliate("B", "B", parent_code="A")
        engine.create_affiliate("C", "C", parent_code="B")


def fetch(path, sql):
    with contextlib.closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise AssertionError("foreign key failure")
        return db.execute(sql).fetchall()


class OnlineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        path = self.root / "orders.db"
        activation_v2.init_key(self.root/"issuer", orders_db=path)
        activation_v2.init_key(self.root/"content", orders_db=path)
        self.cfg = orders.Config(str(path), str(self.root/"aff.db"),
            pay_secret=secrets.token_urlsafe(), order_token=secrets.token_urlsafe(),
            channel="test", merchant="fixture", origin=ORIGIN, key_path=str(self.root/"issuer"),
            content_key_path=str(self.root/"content"), book_dir=self.root, refund_days=10,
            books={BOOK: orders.Book("测试", 10000, "", "private.bin", EDITION)})
        init_ledgers(self.cfg)
        self.event, self.cookie = create(self.cfg)
        self.ref = self.event["order_ref"]
        self.refund = dict(self.event, kind="refund_success", event_id="refund", refund_ref="R")

    def code(self, ref):
        status, _, data = request(self.cfg, "/api/activation", {"order_ref": ref},
                                  headers=["Authorization: Bearer " + self.cfg.order_token])
        self.assertEqual(status, 200)
        self.assertTrue(bool(re.fullmatch("[0-9a-f]{16}", data["activation"])))
        return data["activation"]

    def test_d01_online_reader(self):
        cfg = self.cfg
        packed = online_reader.build(SOURCE, BOOK, EDITION, ["free","paid","paid"], cfg.content_key())
        path = cfg.book_dir / "private.bin"
        path.write_bytes(packed)
        self.assertTrue(all(s not in packed for s in (b"LOCK_ONE",b"LOCK_TWO",b"iVBORw0KGgo=")))
        status, _, page = request(cfg, "/read?book=" + orders.quote(BOOK))
        self.assertEqual(status, 200)
        self.assertNotIn("LOCK_ONE", page)
        script = page.split("<script>")[1].split("</script>")[0]
        subprocess.run(["node", "--check"], input=script, text=True, check=True)
        def chapter(number):
            return request(cfg, "/api/chapter", dict(order_ref=self.ref, book_key=BOOK, number=number),
                           cookie=self.cookie)
        self.assertIn("FREE_MARK", chapter(1)[2]["html"])
        self.assertEqual(chapter(2)[0], 403)
        self.assertEqual(callback(cfg, self.event), 200)
        self.assertEqual(chapter(2)[0], 403)
        code = self.code(self.ref)
        self.assertTrue(code not in page)
        data = dict(order_ref=self.ref, code=code)
        self.assertEqual(request(cfg, "/api/redeem", data, cookie=self.cookie, transport=False)[0],403)
        self.assertEqual(request(cfg, "/api/redeem", data, cookie=create(cfg)[1])[0],403)
        for _ in range(2):
            self.assertEqual(request(cfg, "/api/redeem", data, cookie=self.cookie)[0],200)
        for i, mark, image in ((2,"ONE","iVBORw0KGgo="),(3,"TWO","R0lGODlh")):
            status, _, result = chapter(i)
            self.assertEqual(status,200)
            self.assertIn("LOCK_" + mark, result["html"])
            self.assertIn("END_" + mark, result["html"])
            self.assertIn(image, result["html"])
        self.assertEqual(fetch(cfg.db_path, "SELECT count(activated_at) FROM activation_v2"), [(1,)])
        with self.assertRaises(ValueError):
            online_reader.chapter(self.root, path.name, BOOK, "other", 2, cfg.content_key(), True)
        for mode in ("swap","forged-free","corrupt"):
            items = json.loads(packed)
            if mode == "swap":
                items[1], items[2] = items[2], items[1]
            elif mode == "forged-free":
                items[1][0] = "free"
            else:
                items[1][2] = items[1][2][:-4]
            path.write_text(json.dumps(items))
            self.assertEqual(chapter(2)[0],403)
        path.write_bytes(packed)
        self.assertEqual(callback(cfg,self.refund),200)
        self.assertEqual(callback(cfg,dict(self.refund,event_id="refund2")),200)
        self.assertEqual(chapter(2)[0],403)
        self.assertEqual(request(cfg, "/api/redeem", data, cookie=self.cookie)[0],403)
        self.assertEqual(fetch(cfg.aff_db_path,"SELECT count(*) FROM refund_events"),[(1,)])

    def test_d03_concurrent_replay(self):
        ctx = mp.get_context("spawn")
        with ProcessPoolExecutor(max_workers=2, mp_context=ctx, initializer=init_gate,
                                 initargs=(ctx.Barrier(2),)) as pool:
            for index in range(int(os.getenv("M1_ROUNDS", "1"))):
                cfg = replace(self.cfg, db_path=str(self.root/f"o{index}.db"),
                              aff_db_path=str(self.root/f"a{index}.db"))
                init_ledgers(cfg)
                event, _ = create(cfg)
                self.assertEqual(fetch(cfg.db_path,"SELECT status,count(*) FROM orders GROUP BY status"),[("unpaid",1)])
                futures = [pool.submit(pay_worker, cfg, event) for _ in range(2)]
                self.assertEqual([f.result(timeout=40) for f in futures], [200,200])
                self.assertEqual(callback(cfg,event),200)
                self.assertEqual(callback(cfg,dict(event,event_id="alias")),200)
                self.assertEqual(fetch(cfg.aff_db_path,"SELECT count(*) FROM conversions"), [(1,)])
                self.assertEqual(fetch(cfg.aff_db_path,"SELECT amount_cents FROM commissions ORDER BY level"),
                                 [(3000,),(1000,),(500,)])
                self.assertEqual(fetch(cfg.db_path,"""SELECT count(*),sum(done),
                    (SELECT count(*) FROM callback_receipts), (SELECT count(*) FROM activation_v2),
                    (SELECT count(*) FROM order_notifications), (SELECT count(*) FROM ops_outbox)
                    FROM order_events"""),[(1,1,2,1,1,1)])
                print(f"D03 round={index+1} O unpaid=1 paid=1 mock_txn=1 receipts=2 conversion=1 "
                      "pending=3 cents=4500 issue=1 activated=0", flush=True)

    def test_d04_reject(self):
        cfg = self.cfg
        self.assertEqual(callback(cfg,self.event,bad=True),401)
        for overrides in (dict(ts=NOW-301),dict(ts=NOW+31),dict(amount_cents=9999),
                          dict(currency="USD"),dict(merchant="wrong"),dict(channel="other"),
                          dict(book_key="other"),dict(edition="wrong"),dict(buyer_id="another"),
                          dict(kind="invalid"),dict(amount_cents=True)):
            self.assertGreaterEqual(callback(cfg,dict(self.event,**overrides)),400)
        self.assertEqual(fetch(cfg.db_path,"SELECT count(*) FROM order_events"),[(0,)])
        self.assertEqual(fetch(cfg.aff_db_path,"SELECT count(*) FROM conversions"),[(0,)])
        self.assertEqual(callback(cfg,self.event),200)
        other, _ = create(cfg)
        self.assertEqual(callback(cfg,dict(other,txn_ref="new")),409)
        self.assertEqual(callback(cfg,dict(other,event_id="new")),409)
        self.assertEqual(callback(cfg,dict(self.event,event_id="new",txn_ref="new")),409)
        self.assertEqual(fetch(cfg.db_path,"SELECT count(*) FROM orders WHERE status='unpaid'"),[(1,)])
        with orders.read_db(cfg.db_path) as db:
            row = db.execute("SELECT activation,raw_payload FROM orders WHERE status='paid'").fetchone()
            self.assertTrue(not row[0] and 'sign' not in row[1])

    def test_d05_rollbacks_and_restart(self):
        cfg = self.cfg
        raw = orders.json_text(self.event).encode()
        sig = hmac.digest(cfg.pay_secret.encode(), raw, "sha256").hex()
        record = order_events.record
        def interrupt(*args):
            record(*args)
            raise RuntimeError("transaction interrupted")
        with patch.object(orders, "unix_time", return_value=NOW):
            with patch.object(order_events,"record",interrupt), self.assertRaises(RuntimeError):
                service(cfg).accept_callback(raw,sig,refund=False)
            self.assertEqual(fetch(cfg.db_path,"SELECT count(*) FROM callback_receipts"),[(0,)])
            self.assertEqual(fetch(cfg.db_path,"SELECT count(*) FROM ops_outbox"),[(0,)])
            with patch.object(activation_v2,"issue_v2",side_effect=RuntimeError), self.assertRaises(RuntimeError):
                service(cfg).accept_callback(raw,sig,refund=False)
        self.assertEqual(fetch(cfg.db_path,"SELECT done FROM order_events"),[(0,)])
        self.assertEqual(service(cfg).drain_events(),1)
        self.assertEqual(service(cfg).drain_events(),0)
        self.assertEqual(fetch(cfg.aff_db_path,"SELECT count(*),sum(amount_cents) FROM commissions"),[(3,4500)])
        self.assertEqual(fetch(cfg.db_path,"SELECT count(*) FROM activation_v2"),[(1,)])

    def test_partial_refund_holds(self):
        cfg = self.cfg
        self.assertEqual(callback(cfg,self.event),200)
        partial = dict(self.refund,amount_cents=2500)
        self.assertEqual(callback(cfg,partial),200)
        self.assertEqual(callback(cfg,partial),200)
        self.assertEqual(callback(cfg,dict(partial,event_id="x",refund_ref="x",amount_cents=7501)),409)
        self.assertEqual(fetch(cfg.db_path,"SELECT status FROM orders"),[("review",)])
        self.assertEqual(fetch(cfg.aff_db_path,"SELECT status FROM refund_events"),[("review",)])
        self.assertEqual(fetch(cfg.aff_db_path,"SELECT count(*) FROM refund_receivable"),[(0,)])
