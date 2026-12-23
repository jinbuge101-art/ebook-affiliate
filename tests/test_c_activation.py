"""Synthetic WAL orders only. Never print an activation code or key."""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import hashlib
import hmac
import multiprocessing
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import unittest

import activation_v2 as av
import commercialize
import ebook_orders as orders

NOW = 1_700_000_000
BUYER = "合成读者"
BOOK = "合成书"
EDITION = "第二版"


def create_orders(path):
    orders.init_db(path)
    with orders.read_db(path) as db:
        db.executescript(av.SCHEMA)
    with orders.write_db(path) as db:
        db.executemany(
            """INSERT INTO orders
               (id,order_ref,buyer_id,book_key,amount_cents,activation,paid_at,created_at)
               VALUES(?,?,?,?,10000,'',?,?)""",
            [(ref, ref, BUYER, BOOK, str(NOW), str(NOW)) for ref in ("O", "O2")],
        )


def redeem(path, key, code, *, ref="O", principal=BUYER, source="local", now=NOW):
    with orders.write_db(path) as db:
        return av.redeem_v2(db, principal, ref, code, source, key, now=now)


def initialize_workers(barrier):
    global gate
    gate = barrier


def concurrent_redeem(path, key, code):
    gate.wait(timeout=15)
    return redeem(path, key, code)


class ActivationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.path = str(self.base / "orders.db")
        self.key = secrets.token_bytes(32)
        create_orders(self.path)

    def issue(self, ref="O", **kwargs):
        with orders.write_db(self.path) as db:
            return av.issue_v2(db, ref, self.key, edition=EDITION, **kwargs)

    def revoke(self, ref="O", **kwargs):
        with orders.write_db(self.path) as db:
            return av.revoke_order(db, ref, **kwargs)

    def test_bound_reissue_and_grant(self):
        code = self.issue()
        fields = ["activation/v2", "v1", BUYER, BOOK, EDITION, "O", "1"]
        packed = b"".join(len(s.encode()).to_bytes(4, "big") + s.encode() for s in fields)
        expected = hmac.new(self.key, packed, hashlib.sha256).hexdigest()[:16]
        self.assertTrue(re.fullmatch("[0-9a-f]{16}", code) and code == expected)
        self.assertTrue(code == self.issue() and code != self.issue("O2"))
        with orders.read_db(self.path) as db:
            self.assertFalse(av.granted(db, BUYER, "O", BOOK, EDITION))
            self.assertFalse(any(code in line for line in db.iterdump()))
        self.assertEqual(redeem(self.path, self.key, code.upper()), 200)
        self.assertEqual(redeem(self.path, self.key, code, now=NOW + 60), 200)
        with orders.read_db(self.path) as db:
            self.assertTrue(av.granted(db, BUYER, "O", BOOK, EDITION))
            self.assertFalse(av.granted(db, BUYER, "O2", BOOK, EDITION))
            self.assertFalse(av.granted(db, BUYER, "O", BOOK, "第一版"))
            self.assertFalse(av.granted(db, BUYER, "O", "其他书", EDITION))
            self.assertEqual(db.execute("SELECT activated_at FROM activation_v2 "
                                        "WHERE order_ref='O'").fetchone()[0], NOW)
        with orders.write_db(self.path) as db:
            with self.assertRaises(ValueError):
                av.issue_v2(db, "O", secrets.token_bytes(32), edition=EDITION)
            with self.assertRaises(ValueError):
                av.issue_v2(db, "O", self.key, edition="第一版")
        replacement = self.issue(rotate=True)
        self.assertTrue(replacement != code)
        with orders.read_db(self.path) as db:
            self.assertFalse(av.granted(db, BUYER, "O", BOOK, EDITION))
        self.assertEqual(redeem(self.path, self.key, code), 403)
        self.assertEqual(redeem(self.path, self.key, replacement), 200)

    def test_revoke_invalidates_issued_code(self):
        code = self.issue()
        # 先证明这枚码本来有效；撤销的意义就是让“原本能用的码”失效。
        self.assertEqual(redeem(self.path, self.key, code), 200)
        self.assertTrue(self.revoke(reason="买家退款"))
        # 已撤销后旧码必须 fail-closed 为 403（不是 200、也不是 429）。
        self.assertEqual(redeem(self.path, self.key, code), 403)
        with orders.read_db(self.path) as db:
            self.assertFalse(av.granted(db, BUYER, "O", BOOK, EDITION))

    def test_revoke_is_idempotent(self):
        self.issue()
        self.assertTrue(self.revoke())
        # 第二次撤销不再做新动作：返回 False，且不抛异常、不重复写。
        self.assertFalse(self.revoke())
        self.assertFalse(self.revoke(reason="重复回调"))

    def test_revoke_other_order_keeps_untouched_order_redeemable(self):
        revoked_code, kept_code = self.issue("O"), self.issue("O2")
        self.assertTrue(self.revoke("O"))
        # 撤销 O 不能波及 O2：后者仍在 paid 且未撤销，应正常兑换 200。
        self.assertEqual(redeem(self.path, self.key, kept_code, ref="O2"), 200)
        self.assertEqual(redeem(self.path, self.key, revoked_code, ref="O"), 403)

    def test_d02_cross_order_concurrent_failures_restart_and_expiry(self):
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(4, mp_context=ctx, initializer=initialize_workers,
                                 initargs=(ctx.Barrier(4),)) as pool:
            rounds = int(os.environ.get("EBOOK_C_ROUNDS", "1"))
            self.assertGreaterEqual(rounds, 1)
            for i in range(rounds):
                with self.subTest(round=i):
                    self.path = str(self.base / f"orders-{i}.db")
                    create_orders(self.path)
                    code, other = self.issue(), self.issue("O2")
                    self.assertEqual(redeem(self.path, self.key, other), 403)
                    jobs = [pool.submit(concurrent_redeem, self.path, self.key, other)
                            for _ in range(4)]
                    self.assertEqual(sorted(j.result(timeout=30) for j in jobs),
                                     [403, 403, 403, 429])
                    with orders.read_db(self.path) as db:
                        self.assertFalse(av.granted(db, BUYER, "O", BOOK, EDITION))
                    orders.init_db(self.path)
                    self.assertEqual(redeem(self.path, self.key, code, now=NOW + 899), 429)
                    self.assertEqual(redeem(self.path, self.key, code, now=NOW + 900), 200)
                    with orders.read_db(self.path) as db:
                        self.assertTrue(av.granted(db, BUYER, "O", BOOK, EDITION))
                        total, granted = db.execute(
                            "SELECT count(*),count(activated_at) FROM activation_v2"
                        ).fetchone()
                        self.assertEqual((total, granted), (2, 1))
                    if rounds > 1:
                        print(f"D02 round={i + 1} orders=2 workers=4 grants=0->1 "
                              "wrong=5 locked_899=429 unlocked_900=200", flush=True)

    def test_status_refund_and_owner(self):
        code = self.issue()
        for i in range(5):
            self.assertEqual(redeem(self.path, self.key, code, principal="peer"),
                             429 if i == 4 else 403)
        self.assertEqual(redeem(self.path, self.key, code), 200)
        for status in ("unpaid", "review", "refunded"):
            with orders.write_db(self.path) as db:
                db.execute("UPDATE orders SET status=?", (status,))
                self.assertFalse(av.granted(db, BUYER, "O", BOOK, EDITION))
            self.assertEqual(redeem(self.path, self.key, code), 403)
            with self.assertRaises(ValueError):
                self.issue()
        with orders.write_db(self.path) as db:
            db.execute("UPDATE orders SET status='released'")
            self.assertTrue(av.granted(db, BUYER, "O", BOOK, EDITION))
            db.execute("UPDATE orders SET refunded_at=?", (str(NOW),))
            self.assertFalse(av.granted(db, BUYER, "O", BOOK, EDITION))
        self.assertEqual(redeem(self.path, self.key, code), 403)

    def test_source_limit_and_sliding_window(self):
        code = self.issue()
        for _ in range(30):
            self.assertEqual(redeem(self.path, self.key, code), 200)
        self.assertEqual(redeem(self.path, self.key, code, now=NOW + 59), 429)
        self.assertEqual(redeem(self.path, self.key, code, now=NOW + 60), 200)
        for i in (60, 61, 62, 63, 660):
            self.assertEqual(redeem(self.path, self.key, code + " ", now=NOW + i), 403)
        self.assertEqual(redeem(self.path, self.key, code, now=NOW + 661), 200)

    def test_legacy_reader_code_isolated(self):
        old_key = secrets.token_urlsafe()
        old = commercialize.make_activation(BUYER, BOOK, old_key)
        self.assertTrue(len(old) == 12 and orders.make_activation(BUYER, BOOK, old_key) == old)
        page = commercialize.inject_gate("<html><body>F</body></html>", old,
                                        BOOK, [], "", buyer=BUYER, secret=old_key)
        self.assertTrue('var __ACT = "' + old.lower() + '"' in page)
        with orders.write_db(self.path) as db:
            db.execute("UPDATE orders SET activation=? WHERE order_ref='O2'", (old,))
            self.assertFalse(av.is_v2(db, "O2"))
        with self.assertRaises(ValueError):
            self.issue("O2")
        code = self.issue()
        self.assertTrue(code not in page)
        for invalid in (old, code + "\n", "１" * 16, None):
            self.assertEqual(redeem(self.path, self.key, invalid), 403)
        self.assertEqual(redeem(self.path, self.key, code), 200)
        self.assertEqual(redeem(self.path, self.key, code, ref="O2"), 429)

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions required")
    def test_key_initialization_and_recovery(self):
        path = self.base / "issuer"
        fresh = self.base / "new.db"
        with self.assertRaises(ValueError):
            av.init_key(path, orders_db=self.path)

        def init(_):
            try:
                av.init_key(path, orders_db=fresh)
                return True
            except FileExistsError:
                return False

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(init, range(4))), 1)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        key = av.load_key(path)
        self.assertTrue(len(key) == 32 and av.load_key(path) == key)
        path.chmod(0o640)
        with self.assertRaises(ValueError):
            av.load_key(path)
        path.chmod(0o600)
        path.write_bytes(b"")
        with self.assertRaises(ValueError):
            av.load_key(path)
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            av.load_key(path)
        with self.assertRaises(FileExistsError):
            av.init_key(path, orders_db=fresh)
        path.symlink_to(self.path)
        with self.assertRaises(OSError):
            av.load_key(path)
        path.unlink()
        path.write_bytes(key)
        path.chmod(0o600)
        self.assertTrue(av.load_key(path) == key)


if __name__ == "__main__":
    unittest.main()
