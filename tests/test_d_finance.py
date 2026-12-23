"""Synthetic WAL ledgers only. D_ROUNDS=50 enables the extended race run."""
import json
import multiprocessing as mp
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from admin_payments import ClawbackEngine
from ebook_affiliate import AffiliateEngine, AffiliateError

PAID_AT = 1700000000


def fixture(path, release=True):
    with AffiliateEngine(path, min_payout_cents=1) as engine:
        engine.create_affiliate("A", "A")
        engine.create_affiliate("B", "B", parent_code="A")
        engine.create_affiliate("C", "C", parent_code="B")
        engine.bind_referral("buyer", "C")
        engine.record_conversion("O", "buyer", 10000,
                                 occurred_at=datetime.fromtimestamp(PAID_AT, timezone.utc))
        if release:
            engine.release_commissions("O")


def payout(engine, cents=3000, code="C"):
    result = engine.request_payout(code, cents, request_id="one", destination_ref=code)
    return engine.approve_payout(result["id"])["id"]


def summary(path):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return {
            "ledger": db.execute("""
                SELECT status,count(*),sum(amount_cents),sum(reserved_cents),sum(paid_cents)
                FROM commissions GROUP BY status ORDER BY status
            """).fetchall(),
            "payouts": db.execute("""
                SELECT status,count(*),sum(amount_cents) FROM payouts GROUP BY status ORDER BY status
            """).fetchall(),
            "due": db.execute("""
                SELECT count(*),coalesce(sum(due_cents),0) FROM refund_receivable WHERE status='open'
            """).fetchone(),
            "paid_refs": db.execute("SELECT count(DISTINCT payment_ref) FROM payouts").fetchone()[0],
        }


def mock_send(path, intent):
    """Separate channel database. Commit a transfer, then lose its response."""
    with closing(sqlite3.connect(path.with_suffix(".channel"))) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS transfers (intent TEXT NOT NULL)")
        db.execute("INSERT INTO transfers VALUES (?)", (json.dumps(intent),))
    raise TimeoutError("synthetic acknowledgement lost")


def mock_lookup(path):
    if not path.with_suffix(".channel").exists():
        return []
    with closing(sqlite3.connect(path.with_suffix(".channel"))) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT intent FROM transfers")]


def init_race(barrier, first_done):
    global gate, done
    gate, done = barrier, first_done


def worker(path, action, arg, position):
    with AffiliateEngine(path, min_payout_cents=1) as engine:
        gate.wait(timeout=15)
        if position == 2 and not done.wait(15):
            raise TimeoutError("first writer did not commit")
        try:
            if action == "request":
                return engine.request_payout("C", 2000, request_id=arg, destination_ref="C")["id"]
            if action == "refund":
                return engine.apply_refund("O", "refund", 10000)["status"]
            if action == "claim":
                claim = engine.claim_dispatch(arg, "mock")
                if claim["send"]:
                    try:
                        mock_send(path, claim["intent"])
                    except TimeoutError:
                        pass
                return claim
            raise AssertionError(action)
        except AffiliateError as exc:
            if exc.code not in ("insufficient_balance", "invalid_payout_status"):
                raise
            return exc.code
        finally:
            if position == 1:
                done.set()


class FinanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.path = self.base / "ledger.db"

    def test_d06_d07_d11_process_races(self):
        rounds = int(os.environ.get("D_ROUNDS", "1"))
        self.assertGreater(rounds, 0)
        ctx = mp.get_context("spawn")
        done = ctx.Event()
        with ProcessPoolExecutor(max_workers=2, mp_context=ctx, initializer=init_race,
                                 initargs=(ctx.Barrier(2), done)) as pool:
            for index in range(rounds):
                for case in ("D06_same", "D06_different", "D07", "D11_refund", "D11_dispatch"):
                    with self.subTest(round=index, case=case):
                        done.clear()
                        path = self.base / f"{case}-{index}.db"
                        fixture(path)
                        if case.startswith("D06"):
                            args = [("request", "r1", 0),
                                    ("request", "r1" if case == "D06_same" else "r2", 0)]
                        else:
                            with AffiliateEngine(path) as engine:
                                pid = payout(engine, 2000 if case == "D07" else 3000)
                            if case == "D07":
                                args = [("claim", pid, 0)] * 2
                            else:
                                refund_first = case == "D11_refund"
                                args = [("claim", pid, 2 if refund_first else 1),
                                        ("refund", None, 1 if refund_first else 2)]
                        before = summary(path)
                        futures = [pool.submit(worker, path, *a) for a in args]
                        results = [f.result(40) for f in futures]
                        channel = mock_lookup(path)
                        sent = len(channel)
                        self.assertEqual(sent, sum(isinstance(r, dict) and r["send"] for r in results))
                        with AffiliateEngine(path) as engine:
                            if case.startswith("D06"):
                                if case == "D06_same":
                                    self.assertEqual(results[0], results[1])
                                else:
                                    self.assertEqual(results.count("insufficient_balance"), 1)
                                self.assertEqual(engine.get_balance_details("C")["available"], 1000)
                                self.assertEqual(engine.get_balance_details("C")["frozen"], 2000)
                                pid = engine.list_payouts()[0]["id"]
                                engine.reject_payout(pid, "fixture")
                                engine.reject_payout(pid, "fixture")
                                self.assertEqual(engine.get_balance("C")["available"], 3000)
                            elif case == "D11_refund":
                                self.assertEqual(results, ["invalid_payout_status", "void"])
                                self.assertEqual(sent, 0)
                                self.assertEqual(engine.get_payout(pid)["status"], "rejected")
                            else:
                                self.assertEqual(sent, 1)
                                intent = channel[0]
                                self.assertEqual(intent, results[0]["intent"])
                                engine.resolve_dispatch(**intent, status="unknown")
                                self.assertEqual(engine.get_balance_details("C")["frozen"],
                                                 intent["amount_cents"])
                                with self.assertRaises(AffiliateError):
                                    engine.reject_payout(pid, "unknown")
                                with self.assertRaises(AffiliateError):
                                    engine.mark_payout_paid(pid, "bypass")
                                with self.assertRaises(AffiliateError):
                                    engine.resolve_dispatch(**dict(intent, amount_cents=1),
                                                            status="paid", payment_ref="fixture")
                                for _ in range(2):
                                    engine.resolve_dispatch(**intent, status="paid", payment_ref="fixture")
                                self.assertFalse(engine.claim_dispatch(pid, "mock")["send"])
                                self.assertEqual(engine.get_balance("C")["paid"], intent["amount_cents"])
                            self.assertEqual(engine.report_overview()["frozen_cents"], 0)
                            if case.startswith("D11"):
                                self.assertEqual(engine.report_overview()["available_cents"], 0)
                                self.assertEqual(engine.release_due("O", PAID_AT + 100, 1, 2)["released_cents"], 0)
                        after = summary(path)
                        self.assertEqual(after["paid_refs"], sent)
                        self.assertEqual(after["due"], (1, 3000) if case == "D11_dispatch" else (0, 0))
                        if rounds > 1:
                            print(json.dumps(dict(case=case, round=index+1, before=before, after=after,
                                                  mock_accepted=sent), separators=(",", ":")))

    def test_d08_three_paid_and_replay(self):
        fixture(self.path)
        with AffiliateEngine(self.path, min_payout_cents=1) as engine:
            for affiliate, amount in (("C", 3000), ("B", 1000), ("A", 500)):
                pid = payout(engine, amount, affiliate)
                engine.mark_payout_paid(pid, "mock-" + affiliate)
            for replay in (False, True, True):
                self.assertEqual(engine.apply_refund("O", "refund", 10000)["duplicate"], replay)
            for bad in (("refund", 9999, "CNY"), ("other", 10000, "CNY"), ("refund", 10000, "USD")):
                with self.assertRaises(AffiliateError):
                    engine.apply_refund("O", *bad)
            self.assertEqual(summary(self.path)["due"], (3, 4500))
            self.assertEqual(engine.report_overview()["available_cents"], 0)
            self.assertEqual({p["payment_ref"] for p in engine.list_payouts(status="paid")},
                             {"mock-A", "mock-B", "mock-C"})
            engine.record_conversion("O2", "buyer", 10000)
            engine.release_commissions("O2")
            second = engine.request_payout("C", 3000)
            engine.approve_payout(second["id"])
            self.assertEqual(ClawbackEngine(self.path).total_debt("C"), 3000)

    def test_d09_review_and_d10_windows(self):
        fixture(self.path, release=False)
        with AffiliateEngine(self.path) as engine:
            for _ in range(2):
                self.assertEqual(engine.apply_refund("O", "refund", 2500)["status"], "review")
            self.assertEqual(engine.release_due("O", PAID_AT + 500, 10, 300)["released_cents"], 0)
            with self.assertRaises(AffiliateError):
                engine.release_commissions("O")
            self.assertEqual(summary(self.path)["due"], (0, 0))
            engine.record_conversion("O2", "buyer", 10000,
                                     occurred_at=datetime.fromtimestamp(PAID_AT, timezone.utc))
            with self.assertRaises(AffiliateError):
                engine.release_due("O2", PAID_AT+500, None, 100)
            for delta, amount in ((299, 0), (300, 4500), (301, 0), (300, 0)):
                self.assertEqual(engine.release_due("O2", PAID_AT+delta, 100, 300)["released_cents"], amount)
            engine.apply_refund("O2", "part2", 2500)
            self.assertEqual(engine.get_balance("C")["available"], 0)
            with self.assertRaises(AffiliateError):
                engine.request_payout("C", 1000)

    def test_untraceable_refund_rolls_back(self):
        fixture(self.path)
        with AffiliateEngine(self.path) as engine:
            pid = payout(engine)
            engine.mark_payout_paid(pid, "receipt")
            with closing(sqlite3.connect(self.path)) as damaged, damaged:
                damaged.execute("DELETE FROM payout_allocations")
            with self.assertRaisesRegex(AffiliateError, "ledger_inconsistent"):
                engine.apply_refund("O", "refund", 10000)
            self.assertEqual(engine.get_conversion("O")["conversion"]["status"], "active")
            self.assertEqual(summary(self.path)["due"], (0, 0))
            self.assertEqual(engine._conn.execute("SELECT COUNT(*) FROM refund_events").fetchone()[0], 0)

    def test_split_allocation_and_failure(self):
        fixture(self.path)
        with AffiliateEngine(self.path) as engine:
            pid = payout(engine, 1000)
            for changed in ((2000, "C"), (1000, "other")):
                with self.assertRaises(AffiliateError):
                    engine.request_payout("C", changed[0], request_id="one", destination_ref=changed[1])
            engine.mark_payout_paid(pid, "first")
            pid2 = engine.request_payout("C", 1000)["id"]
            engine.approve_payout(pid2)
            intent = engine.claim_dispatch(pid2, "mock")["intent"]
            engine.apply_refund("O", "refund", 10000)
            self.assertEqual(engine.get_balance("C")["available"], 0)
            engine.resolve_dispatch(**intent, status="failed")
            self.assertEqual(summary(self.path)["due"], (1, 1000))
            self.assertEqual(engine.report_overview()["total_commission_cents"], 1000)
            self.assertEqual(engine.get_balance("C")["available"], 0)
            with self.assertRaises(AffiliateError):
                engine.request_payout("C", 1000)


if __name__ == "__main__":
    unittest.main()
