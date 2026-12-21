# -*- coding: utf-8 -*-
"""资金全链路实测：下单→释放→提现→审核→打款→余额归零。"""
import json
import os
import sqlite3
import subprocess
import sys

PY = r"C:/Users/admin/AppData/Local/Programs/Python/Python310/python.exe"
AFF = r"D:/2016AI/workbuddy/10-Projects/ebook-studio/converters/ebook_affiliate.py"
DB = r"C:/Users/admin/AppData/Local/hermes/cache/scratch/aff_money.db"

if os.path.exists(DB):
    os.remove(DB)


def run(*args):
    r = subprocess.run([PY, "-X", "utf8", AFF, "--db", DB] + list(args),
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def jout(*args):
    rc, out = run(*args)
    for i, ch in enumerate(out):
        if ch in "{[":
            try:
                return json.loads(out[i:])
            except Exception:
                pass
    return None


run("init")
run("create", "--code", "alice", "--name", "Alice")
run("create", "--code", "bob", "--name", "Bob", "--parent", "alice")
run("bind", "--buyer", "u1", "--ref", "bob")
rc, out = run("convert", "--order", "M001", "--buyer", "u1", "--amount", "10000")
print(f"[1] 下单 100 元 → rc={rc}")

c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row
bal_before = jout("balance", "--code", "bob")
print(f"[2] bob 余额(未释放): {json.dumps(bal_before, ensure_ascii=False)}")

rc, out = run("release", "--order", "M001")
print(f"[3] 释放佣金 → rc={rc} {out.strip()[:100]}")

bal_rel = jout("balance", "--code", "bob")
print(f"[4] bob 余额(已释放): {json.dumps(bal_rel, ensure_ascii=False)}")

# 提现
rc, out = run("payout", "--code", "bob", "--amount", "3000")
print(f"[5] 申请提现 30 元 → rc={rc} {out.strip()[:150]}")
pid = None
for line in out.splitlines():
    if "payout_" in line:
        import re
        m = re.search(r"payout_[0-9a-f]+", line)
        if m:
            pid = m.group(0)
            break
if not pid:
    row = c.execute("SELECT id FROM payouts ORDER BY created_at DESC LIMIT 1").fetchone()
    pid = row[0] if row else None
print(f"    payout_id = {pid}")

bal_after_req = jout("balance", "--code", "bob")
print(f"[6] 申请后余额: {json.dumps(bal_after_req, ensure_ascii=False)}")

# 审核 + 打款
if pid:
    rc, out = run("approve", "--payout", pid)
    print(f"[7] 审核通过 → rc={rc} {out.strip()[:100]}")
    rc, out = run("pay", "--id", pid, "--payment-ref", "BANK-TEST-001")
    print(f"[8] 打款 → rc={rc} {out.strip()[:100]}")

bal_final = jout("balance", "--code", "bob")
print(f"[9] 最终余额: {json.dumps(bal_final, ensure_ascii=False)}")

# 审计日志
n_audit = c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
print(f"[10] 审计日志条数: {n_audit}")

# 守恒校验：available 应回到 0，paid 应等于提现额
R = {
    "释放前available=0": bal_before and bal_before.get("available") == 0,
    "释放后available>0": bal_rel and bal_rel.get("available", 0) > 0,
    "提现申请后available减少": (bal_after_req and bal_rel
                               and bal_after_req["available"] < bal_rel["available"]),
    "打款后paid=3000": bal_final and bal_final.get("paid") == 3000,
    "审计日志有记录": n_audit >= 3,
}
print("\n" + "=" * 54)
for k, v in R.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
print(f"\n结果: {sum(1 for v in R.values() if v)}/{len(R)}")
c.close()
