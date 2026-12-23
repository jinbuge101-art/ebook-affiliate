"""Exercise real admin requests using the in-memory HTTP transport and synthetic ledgers."""
import concurrent.futures
from contextlib import closing
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import admin_console as admin
import admin_guard as guard
import admin_security as sec
import ebook_affiliate as affiliate
import ebook_orders as orders
import pay_qr


class AdminGuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = admin.AdminDB(str(root / "settings.db"))
        self.addCleanup(self.db._conn().close)
        self.engine = affiliate.AffiliateEngine(str(root / "aff.db"))
        self.addCleanup(self.engine.close)
        self.orders = str(root / "orders.db")
        orders.init_db(self.orders)
        pay_qr.init_db(self.orders)
        self.password = secrets.token_urlsafe()
        self.seed = sec.generate_totp_secret()
        self.db.set_2fa(self.seed, enabled=True)
        self.now = 1800000000
        self.enterContext(patch("time.time", lambda: self.now))
        self.enterContext(patch.object(admin, "TRUSTED_PROXIES", {"127.0.0.1"}))
        self.enterContext(patch.dict(admin._tokens, clear=True))
        admin.record_login_success("127.0.0.1")

        class Handler(admin.AdminHandler):
            admin_db = self.db
            admin_password = self.password
            aff_engine = self.engine
            orders_db_path = self.orders
            admin_origin = "https://admin.example.invalid"

        self.handler = Handler

    def request(self, path, body=None, session=None, extra=(), origin=None, proxy=True):
        raw = json.dumps(body).encode() if body is not None else b""
        method = "POST" if body is not None else "GET"
        lines = [f"{method} {path} HTTP/1.1", "Host: admin.example.invalid", "Connection: close"]
        if proxy:
            lines.append("X-Forwarded-Proto: https")
        if session:
            lines.append("Cookie: " + session[0])
            if session[1] and body is not None:
                lines.append("X-CSRF-Token: " + session[1])
        if body is not None:
            lines.extend(["Origin: " + (origin or self.handler.admin_origin),
                          "Content-Type: application/json", f"Content-Length: {len(raw)}"])
        sock = orders.MemorySocket(("\r\n".join(lines + list(extra))+"\r\n\r\n").encode() + raw)
        self.handler(sock, ("127.0.0.1", 10000), object())
        head, data = sock.output.getvalue().split(b"\r\n\r\n", 1)
        status = int(head.split()[1])
        headers = dict(s.split(": ", 1) for s in head.decode().split("\r\n")[1:])
        return status, headers, json.loads(data) if "application/json" in headers["Content-Type"] else data

    def page(self, cookie=""):
        status, h, html = self.request("/", session=(cookie,"") if cookie else None)
        self.assertEqual(status, 200)
        self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        csrf = re.search(rb'"X-CSRF-Token"\]?\s*[:=]\s*"([A-Za-z0-9_-]{43})"', html)
        self.assertIsNotNone(csrf)
        return cookie or h["Set-Cookie"].split(";")[0], csrf[1].decode()

    def login(self):
        pre = self.page()
        payload = {"password":self.password, "otp":sec.totp_at(self.seed)}
        status, h, _ = self.request("/api/login", payload, pre)
        self.assertEqual(status, 200)
        for flag in ("Secure","HttpOnly","SameSite=Strict","Path=/"):
            self.assertTrue(flag in h["Set-Cookie"])
        self.assertFalse("Domain=" in h["Set-Cookie"])
        auth = self.page(h["Set-Cookie"].split(";")[0])
        self.assertTrue(pre[0] != auth[0] and pre[1] != auth[1])
        self.assertEqual(self.request("/api/login", payload, pre)[0], 403)
        return auth

    def test_pre_session_origin_cookie_and_logout(self):
        pre = self.page()
        self.assertEqual(self.request("/", proxy=False)[0], 403)
        self.assertEqual(self.request("/api/login", {"password":self.password}, pre)[0], 401)
        self.assertEqual(self.request("/api/settings", {}, pre)[0], 403)
        self.assertEqual(self.request("/api/login", {}, (pre[0], ""))[0], 403)
        session = self.login()
        bearer = "Authorization: Bearer " + session[0].split("=")[1]
        self.assertEqual(self.request("/api/settings", extra=(bearer,))[0], 401)
        self.assertEqual(self.request("/api/logout", {}, (session[0],""))[0], 403)
        self.assertEqual(self.request("/api/logout", {}, session)[0], 200)
        self.assertEqual(self.request("/api/settings", session=session)[0], 401)

    def test_missing_wrong_cross_and_duplicate_csrf_zero_writes(self):
        first = self.login()
        self.now += 30
        second = self.login()
        body = {"rates.level1_bps": "3100"}
        state = tuple(self.db._conn().iterdump())
        for path in ("/api/settings", "/api/affiliates", "/api/payqr/confirm",
                     "/api/backups/create", "/api/payouts/P/approve", "/api/orders/O/refund"):
            for token in ("", second[1]):
                self.assertEqual(self.request(path, body, (first[0],token))[0], 403)
            self.assertEqual(self.request(path, body, first, origin="https://other.invalid")[0], 403)
            self.assertEqual(self.request(path, body, first, extra=("X-CSRF-Token: x",))[0], 403)
        self.assertTrue(state == tuple(self.db._conn().iterdump()))
        self.assertFalse(self.engine.list_affiliates())

    def ticket(self, path, body, session):
        status, _, data = self.request(path, body, session)
        self.assertEqual(status, 428)
        return data["ticket"]

    def confirm(self, path, body, session, ticket):
        return self.request(path, body, session, extra=(
            "X-Confirm-Ticket: " + ticket, "X-Confirm-OTP: " + sec.totp_at(self.seed)))[0]

    def test_otp_replay_ticket_expiry_session_and_intent(self):
        first = self.login()
        path, body = "/api/settings", {"rates.level1_bps":"3100"}
        ticket = self.ticket(path, body, first)
        self.assertEqual(self.confirm(path, body, first, ticket), 403)
        self.now += 30
        second = self.login()
        self.now += 30
        self.assertEqual(self.confirm(path, body, second, ticket), 409)
        self.assertEqual(self.confirm(path, {"rates.level1_bps":"3200"}, first, ticket), 409)
        self.now += 60
        self.assertEqual(self.confirm(path, body, first, ticket), 409)
        self.assertEqual(self.db.get_setting("rates.level1_bps"), "3000")
        ticket = self.ticket(path, body, first)
        self.assertEqual(self.confirm(path, body, first, ticket), 200)
        self.assertEqual(self.db.get_setting("rates.level1_bps"), "3100")
        self.now += 30
        self.assertEqual(self.confirm(path, body, first, ticket), 409)

    def test_amount_change_and_concurrent_approval(self):
        auth = self.login()
        affiliate._make_test_chain(self.engine)
        self.engine.record_conversion("O1", "u_dave", 10000)
        self.engine.release_commissions("O1")
        pid = self.engine.request_payout("carol", 2000)["id"]
        path = f"/api/payouts/{pid}/approve"
        ticket = self.ticket(path, {}, auth)
        self.now += 30
        self.engine._conn.execute("UPDATE payouts SET amount_cents=1999 WHERE id=?", (pid,))
        self.assertEqual(self.confirm(path, {}, auth, ticket), 409)
        self.assertEqual(self.engine.get_payout(pid)["status"], "requested")
        self.engine._conn.execute("UPDATE payouts SET amount_cents=2000 WHERE id=?", (pid,))
        ticket = self.ticket(path, {}, auth)
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait(timeout=5)
            return self.confirm(path, {}, auth, ticket)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = [pool.submit(worker) for _ in range(2)]
            self.assertEqual(sorted(f.result() for f in results), [200,409])
        self.assertEqual(self.engine.get_payout(pid)["status"], "approved")
        self.assertEqual(sum(r["action"] == "confirm_approve" for r in self.db.list_audit()), 1)
        path = f"/api/payouts/{pid}/pay"
        body = {"payment_ref":"SYNTHETIC-1"}
        ticket = self.ticket(path, body, auth)
        self.now += 30
        self.assertEqual(self.confirm(path, body, auth, ticket), 200)
        self.assertEqual(self.engine.get_payout(pid)["status"], "paid")

    def test_rollback_on_rejected_business_write(self):
        auth = self.login()
        self.now += 30
        path, body = "/api/settings", {"rates.level1_bps":"3501"}
        ticket = self.ticket(path, body, auth)
        self.assertEqual(self.confirm(path, body, auth, ticket), 400)
        self.assertEqual(self.db.get_setting("rates.level1_bps"), "3000")
        body = {"rates.level1_bps":"3500"}
        ticket = self.ticket(path, body, auth)
        self.assertEqual(self.confirm(path, body, auth, ticket), 200)

    def test_qr_payment_and_refund(self):
        auth = self.login()
        self.enterContext(patch.dict(os.environ, EBOOK_ACT_SECRET=secrets.token_hex(32)))
        with closing(sqlite3.connect(self.orders)) as conn, conn:
            conn.execute("""INSERT INTO orders(id,order_ref,buyer_id,book_key,amount_cents,
                activation,status,paid_at,created_at) VALUES('1','ORD-01','B','book',10000,'','unpaid','','')""")
        pay_qr.claim_paid(self.orders, "ORD-01", "B", 10000)
        for path, body, state in [("/api/payqr/confirm",{"order_ref":"ORD-01"},"paid"),
                                  ("/api/orders/ORD-01/refund",{},"refunded")]:
            self.now += 30
            ticket = self.ticket(path, body, auth)
            self.assertEqual(self.confirm(path, body, auth, ticket), 200)
            self.assertEqual(orders.get_order(self.orders,"ORD-01")["status"], state)

    def test_online_qr_sale_and_refund_share_transaction(self):
        auth = self.login()
        key = Path(self.orders).with_name("synthetic.key")
        with os.fdopen(os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(secrets.token_bytes(32))
        self.enterContext(patch.dict(os.environ, EBOOK_V2_KEY=str(key)))
        with closing(sqlite3.connect(self.orders)) as conn, conn:
            conn.execute("""INSERT INTO orders(id,order_ref,buyer_id,book_key,amount_cents,
                activation,status,paid_at,created_at) VALUES('1','ORD-02','B','book',10000,'','unpaid','','')""")
            conn.execute("INSERT INTO online_orders VALUES ('ORD-02','v1',?,'manual','qr')",
                         (secrets.token_bytes(32),))
        pay_qr.claim_paid(self.orders, "ORD-02", "B", 10000)
        for path, body in [("/api/payqr/confirm",{"order_ref":"ORD-02"}),("/api/orders/ORD-02/refund",{})]:
            self.now += 30
            ticket = self.ticket(path, body, auth)
            self.assertEqual(self.confirm(path, body, auth, ticket), 200)
        with orders.read_db(self.orders) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM order_events WHERE done=1").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM order_notifications").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM activation_v2").fetchone()[0], 1)
        self.assertEqual(orders.get_order(self.orders, "ORD-02")["status"], "refunded")
