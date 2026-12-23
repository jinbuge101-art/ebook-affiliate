"""Audit and reconciliation for actual isolated admin, orders and affiliate databases."""
from contextlib import closing
import csv
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from admin_console import AdminDB
from ebook_affiliate import AffiliateEngine
import ebook_orders
import ops_audit
import ops_export
import order_events


class OperationsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.admin = self.root / "admin.db"
        self.orders = self.root / "orders.db"
        self.aff = self.root / "aff.db"
        self.manager = AdminDB(str(self.admin))
        self.addCleanup(self.manager._conn().close)
        ebook_orders.init_db(str(self.orders))
        self.ident = "private-" + secrets.token_hex(16)

    def enqueue(self, db, n, utc):
        ref = self.ident + str(n)
        db.execute("""INSERT INTO orders(id,order_ref,buyer_id,book_key,amount_cents,activation,paid_at,created_at)
                     VALUES (?,?,?,'book',10000,'','','')""", (ref, ref, self.ident))
        order_events.enqueue(db, ref, ref, "sale", ref, 10000, utc)
        order_events.complete(db, ref)

    def test_recon_half_open_and_readonly(self):
        with ebook_orders.write_db(str(self.orders)) as db:
            for i, ts in enumerate((99, 100, 199, 200)):
                self.enqueue(db, i, ts)
        with closing(ops_audit.connect(self.orders)) as db:
            for start, end in ((-1, 1), (100, 100), (101, 100), (True, 100)):
                with self.assertRaises(ValueError):
                    ops_export.export(db, start, end, io.StringIO())
            a = io.StringIO()
            self.assertEqual(2, ops_export.export(db, 100, 200, a))
            b = io.StringIO()
            ops_export.export(db, 100, 200, b)
            self.assertEqual(a.getvalue(), b.getvalue())
            self.assertNotIn(self.ident, a.getvalue())
            rows = list(csv.DictReader(io.StringIO(a.getvalue())))
            self.assertEqual([r["utc_s"] for r in rows], ["100", "199"])
            for row in rows:
                self.assertRegex(row["ref"], r"^r_[0-9a-f]{24}$")
                self.assertEqual(row["kind"], "sale")
                self.assertEqual(row["cents"], "10000")

    def test_affiliate_ledger_movements(self):
        with AffiliateEngine(str(self.aff)) as eng:
            eng.create_affiliate("A", self.ident)
            eng.bind_referral(self.ident, "A")
            eng.record_conversion(self.ident, self.ident, 10000)
            eng.release_commissions(self.ident)
            pid = eng.request_payout("A", 3000, request_id="one", destination_ref=self.ident)["id"]
            eng.approve_payout(pid)
            eng.mark_payout_paid(pid, payment_ref=self.ident)
            eng.apply_refund(self.ident, "refund", 10000)
        out = io.StringIO()
        with closing(ops_audit.connect(self.aff)) as db:
            self.assertEqual(ops_export.export(db, 0, 2**40, out), 6)
        self.assertNotIn(self.ident, out.getvalue())
        rows = list(csv.DictReader(io.StringIO(out.getvalue())))
        self.assertEqual({r["kind"]: int(r["cents"]) for r in rows},
                         dict(sale=10000, commission=3000, release=3000,
                              paid=3000, refund=10000, due=3000))

    def test_attachment_rollback_and_separate_queues(self):
        with AffiliateEngine(str(self.aff)) as eng:
            db = eng._conn
            db.execute("ATTACH ? AS book_orders", (str(self.orders),))
            db.execute("ATTACH ? AS admin_guard", (str(self.admin),))
            for abort in (True, False):
                db.execute("BEGIN IMMEDIATE")
                db.execute("""INSERT INTO admin_guard.audit_log(action,details)
                              VALUES('confirm_manual','{"cents":10000}')""")
                self.enqueue(db, 0, 100)
                eng.record_conversion.__wrapped__(eng, self.ident, self.ident, 10000)
                db.rollback() if abort else db.commit()
                for name in ("main", "admin_guard", "book_orders"):
                    n = db.execute(f"SELECT count(*) FROM {name}.ops_outbox").fetchone()[0]
                    self.assertEqual(n, 0 if abort else 1)
        for p in (self.admin, self.aff, self.orders):
            with closing(ops_audit.connect(p, write=True)) as db:
                path = p.with_suffix(".jsonl")
                self.assertEqual(ops_audit.archive(db, path, append=True)["count"], 1)
                self.assertNotIn(self.ident, path.read_text())

    def test_archive_redaction_retry_and_tamper(self):
        for _ in range(3):
            self.manager.add_audit("login_failed", {"name": self.ident}, self.ident, self.ident)
        path = self.root / "archive.jsonl"
        with closing(ops_audit.connect(self.admin, write=True)) as db:
            with self.assertRaises(OSError):
                ops_audit.archive(db, self.root / "missing" / path.name, append=True)
            with patch("ops_audit.os.fsync", side_effect=OSError()), self.assertRaises(OSError):
                ops_audit.archive(db, path, append=True)
            self.assertFalse(db.execute("SELECT 1 FROM ops_seals").fetchone())
            saved = path.read_bytes()
            seal = ops_audit.archive(db, path, append=True)
            self.assertEqual(seal, ops_audit.archive(db, path, append=True))
            self.assertEqual(saved, path.read_bytes())
            self.assertEqual(len(saved.splitlines()), 3)
            self.assertNotIn(self.ident.encode(), saved)
            self.assertEqual(ops_audit.archive(db, path, trusted=(3, seal["sha256"])), seal)
            with self.assertRaises(ValueError):
                ops_audit.archive(db, path, trusted=(3, "0" * 64))
            for bad in (b"".join(saved.splitlines(True)[:2]), saved.replace(b"admin", b"actor"),
                        b"".join(saved.splitlines(True)[1:])):
                path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    ops_audit.archive(db, path, append=True)
            path.write_bytes(saved)
            for sql in ("DELETE FROM ops_outbox", "UPDATE audit_log SET details='{}'",
                        "DELETE FROM ops_seals"):
                with self.assertRaises(sqlite3.IntegrityError), db:
                    db.execute(sql)
            # Simulate a change by someone with DDL privilege on a copy.
            with db:
                db.execute("DROP TRIGGER ops_audit_log_UPDATE")
                db.execute("UPDATE audit_log SET details='{}' WHERE id=2")
            with self.assertRaises(ValueError):
                ops_audit.archive(db, path)

    def test_bad_ref_and_failed_pipeline_publish_nothing(self):
        with ebook_orders.write_db(str(self.orders)) as db:
            self.enqueue(db, 0, 100)
        age = self.root / "age"
        age.write_text("#!/bin/sh\ncat >/dev/null\nprintf partial\nexit 9\n")
        age.chmod(0o700)
        out = self.root / "out.csv.age"
        with closing(ops_audit.connect(self.orders)) as db, patch.dict(
                os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            with self.assertRaises(RuntimeError):
                ops_export.encrypted(db, 0, 200, "fixture", out)
        self.assertFalse(out.exists())
        self.assertFalse(list(self.root.glob(".recon-*")))
        with ebook_orders.write_db(str(self.orders)) as db:
            db.execute("DROP TRIGGER ops_ops_outbox_UPDATE")
            db.execute("UPDATE ops_outbox SET event_id='=bad'")
        with closing(ops_audit.connect(self.orders)) as db, self.assertRaises(ValueError):
            ops_export.export(db, 0, 200, io.StringIO())
