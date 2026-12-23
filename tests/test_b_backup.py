"""合成 WAL 库。age 成功用例仅替代子进程字节管道，不提供加密证据。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import admin_console
import admin_ops as ops
import backup_drill as drill
import ebook_orders
from ebook_affiliate import AffiliateEngine


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "dest"
        self.src = self.root / "orders.db"
        ebook_orders.init_db(str(self.src))
        self.db = sqlite3.connect(self.src, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("""INSERT INTO orders(id,order_ref,buyer_id,book_key,amount_cents,
                        activation,paid_at,created_at) VALUES('1','O1','alias','book',10000,'','','')""")

    def snapshot(self, *paths):
        ok, msg, manifest = ops.backup_databases([self.src, *paths], self.dest, key_version="test-v1")
        self.assertTrue(ok, msg)
        self.assertIn(manifest["receipt_sha256"], msg)
        self.assertEqual(manifest["mapping_sha256"], drill.MAPPING_SHA)
        self.assertEqual(manifest["key_version"], "test-v1")
        return Path(manifest["dir"]), manifest["receipt_sha256"]

    def test_three_ledger_wal_restore_drill_and_isolation(self):
        admin = self.root / "settings.db"
        aff = self.root / "affiliate.db"
        admin_console.AdminDB(str(admin))
        with AffiliateEngine(str(aff)) as engine:
            engine.create_affiliate("alice", "A")
            engine.bind_referral("alias", "alice")
            engine.record_conversion("O1", "alias", 10000)
            engine.release_commissions("O1")
            engine.request_payout("alice", 2000)
            root, sha = self.snapshot(aff, admin)
        self.db.execute("UPDATE orders SET amount_cents=1")
        groups = drill.drill(root, sha)
        self.assertEqual(groups["orders.db"]["orders"], [["paid", 1, 10000]])
        self.assertEqual(groups["affiliate.db"]["commissions"], [["available", 1, 3000, 2000, 0]])
        self.assertEqual(groups["affiliate.db"]["payouts"], [["requested", 1, 2000]])
        self.assertIn("refund_receivable", groups["affiliate.db"])
        self.assertIn("activation_v2", groups["orders.db"])
        self.assertIn("admin_tickets", groups["settings.db"])
        self.assertEqual(self.db.execute("SELECT amount_cents FROM orders").fetchone()[0], 1)
        self.assertEqual(len(list(self.dest.iterdir())), 1)

    def test_truncated_and_wrong_receipt(self):
        root, sha = self.snapshot()
        with self.assertRaises(ValueError):
            drill.drill(root, "0" * 64)
        path = root / self.src.name
        path.write_bytes(path.read_bytes()[:128])
        self.assertFalse(ops.verify_backup(root)[0])

    def test_mismatched_cents_and_mapping_even_with_recomputed_receipt(self):
        root, _ = self.snapshot()
        path = root / "manifest.json"
        manifest = json.loads(path.read_bytes())
        for field in ("groups", "mapping"):
            if field == "groups":
                manifest["files"][0]["groups"]["orders"][0][2] -= 1
            else:
                manifest["files"][0]["groups"]["orders"][0][2] += 1
                manifest["mapping"]["orders"][1] = "wrong"
            path.write_text(json.dumps(manifest))
            sha = drill.digest(path)
            (root / "receipt.json").write_text(json.dumps(drill.receipt(manifest, sha)))
            with self.assertRaises(ValueError):
                drill.drill(root, sha)

    def test_orphan_noninteger_and_incomplete_batch_not_published(self):
        self.db.execute("UPDATE orders SET amount_cents=1.5")
        self.assertFalse(ops.backup_databases([self.src], self.dest)[0])
        self.db.execute("UPDATE orders SET amount_cents=10000")
        self.db.execute("INSERT INTO online_orders VALUES('missing','ed',randomblob(32),'','')")
        self.assertFalse(ops.backup_databases([self.src], self.dest)[0])
        self.assertFalse(ops.backup_databases([self.src, self.root / "missing"], self.dest)[0])
        self.assertFalse(ops.backup_databases([self.src, self.src], self.dest)[0])
        self.assertFalse(ops.backup_databases([self.src], self.dest, label="../../x")[0])
        self.assertFalse(list(self.dest.iterdir()))

    def test_seal_missing_mount_or_age(self):
        root, sha = self.snapshot()
        with self.assertRaises(ValueError):
            drill.seal(root, sha, self.root / "unused", self.dest)
        with patch.object(type(Path(".")), "is_mount", return_value=True), patch.dict("os.environ", PATH=""):
            with self.assertRaises(FileNotFoundError):
                drill.seal(root, sha, self.root / "unused", self.dest)
        self.assertFalse(list(self.dest.glob("*.age")))

    def test_archive_roundtrip_with_only_a_pipe_fixture(self):
        root, sha = self.snapshot()
        identity = self.root / "dummy"
        identity.touch(mode=0o600)
        popen = subprocess.Popen

        def pipe(args, **kwargs):
            if args[:2] == ["age", "-R"]:
                script = "import sys; open(sys.argv[1],'xb').write(sys.stdin.buffer.read())"
                return popen([sys.executable, "-c", script, args[-1]], **kwargs)
            self.assertEqual(args[:2], ["age", "-d"])
            script = "import sys,shutil; shutil.copyfile(sys.argv[1],sys.argv[2])"
            return popen([sys.executable, "-c", script, args[-1], args[-2]], **kwargs)

        with patch.object(type(Path(".")), "is_mount", return_value=True), patch.object(subprocess, "Popen", side_effect=pipe):
            proof = drill.seal(root, sha, self.root / "unused", self.dest)
            path, = self.dest.glob("*.age")
            self.assertEqual(proof["age_sha256"], path.stem)
            groups = drill.drill_age(path, sha, identity, path.stem)
            self.assertEqual(groups["orders.db"]["orders"], [["paid", 1, 10000]])
            with self.assertRaises(ValueError):
                drill.drill_age(path, sha, identity, "0" * 64)
