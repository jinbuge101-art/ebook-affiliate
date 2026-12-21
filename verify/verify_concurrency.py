# -*- coding: utf-8 -*-
"""并发压测：多线程同时下单/提现，验证不重复计佣、不透支。"""
import os
import sqlite3
import sys
import threading

sys.path.insert(0, r"D:/2016AI/workbuddy/10-Projects/ebook-studio/converters")
os.environ.setdefault("PYTHONPATH", "")

from ebook_affiliate import AffiliateEngine  # noqa: E402

DB = r"C:/Users/admin/AppData/Local/hermes/cache/scratch/aff_conc.db"
if os.path.exists(DB):
    os.remove(DB)

eng = AffiliateEngine(db_path=DB)
eng.init()
eng.create_affiliate("alice", "Alice")
eng.create_affiliate("bob", "Bob", parent_code="alice")
eng.bind_referral("u1", "bob")

R = {}

# --- 测试1：20 线程同时下单同一个 order_ref ---
errs = []


def do_convert():
    try:
        eng.record_conversion("CONC-001", "u1", 10000)
    except Exception as e:
        errs.append(type(e).__name__ + ":" + str(e)[:60])


ts = [threading.Thread(target=do_convert) for _ in range(20)]
[t.start() for t in ts]
[t.join() for t in ts]

c = sqlite3.connect(DB)
n_conv = c.execute("SELECT COUNT(*) FROM conversions WHERE order_ref='CONC-001'").fetchone()[0]
n_comm = c.execute("""SELECT COUNT(*) FROM commissions WHERE conversion_id=
                      (SELECT id FROM conversions WHERE order_ref='CONC-001')""").fetchone()[0]
R["20线程同单只1订单"] = (n_conv == 1, f"orders={n_conv}")
R["20线程同单只1组佣金(2条)"] = (n_comm == 2, f"commissions={n_comm}")

# --- 测试2：并发提现不能透支 ---
eng.release_commissions("CONC-001")
bal = eng.get_balance("bob")
print(f"bob 可提现: {bal}")

ok_pay, fail_pay = [], []


def do_payout(i):
    try:
        p = eng.request_payout("bob", 3000, note=f"t{i}")
        ok_pay.append(p)
    except Exception as e:
        fail_pay.append(type(e).__name__ + ":" + str(e)[:50])


ts = [threading.Thread(target=do_payout, args=(i,)) for i in range(8)]
[t.start() for t in ts]
[t.join() for t in ts]

avail = bal["available"]
total_out = sum(p["amount_cents"] for p in ok_pay) if ok_pay and isinstance(ok_pay[0], dict) else 0
R["并发提现不透支"] = (total_out <= avail,
                     f"成功{len(ok_pay)}笔共{total_out}分 / 可用{avail}分")
print(f"提现: 成功 {len(ok_pay)} 笔, 失败 {len(fail_pay)} 笔")
if fail_pay:
    print(f"  失败原因样例: {fail_pay[0]}")

# --- 测试3：金额守恒 ---
rows = c.execute("""SELECT status, SUM(amount_cents) FROM commissions
                    GROUP BY status""").fetchall()
print(f"佣金状态汇总: {dict(rows)}")
bal2 = eng.get_balance("bob")
R["余额守恒(pending+available+paid=total)"] = (
    bal2["pending"] + bal2["available"] + bal2["paid"] == bal2["total"],
    bal2)

c.close()
print("\n" + "=" * 56)
for k, (v, d) in R.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if not v:
        print(f"        实际: {d}")
print(f"\n结果: {sum(1 for v, _ in R.values() if v)}/{len(R)}")
