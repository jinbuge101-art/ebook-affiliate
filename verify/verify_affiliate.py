# -*- coding: utf-8 -*-
"""独立验收 ebook_affiliate.py：不信自检，自己造场景跑。"""
import json
import os
import sqlite3
import subprocess
import sys

PY = r"C:/Users/admin/AppData/Local/Programs/Python/Python310/python.exe"
AFF = r"D:/2016AI/workbuddy/10-Projects/ebook-studio/converters/ebook_affiliate.py"
DB = r"C:/Users/admin/AppData/Local/hermes/cache/scratch/aff_verify.db"

if os.path.exists(DB):
    os.remove(DB)

def run(*args, expect_fail=False):
    r = subprocess.run([PY, "-X", "utf8", AFF, "--db", DB] + list(args),
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r

def jrun(*args):
    """跑命令并尝试解析 JSON 输出"""
    r = run(*args)
    out = (r.stdout or "") + (r.stderr or "")
    # 找第一个 { 或 [ 开始的 JSON
    for i, ch in enumerate(out):
        if ch in "{[":
            try:
                return json.loads(out[i:]), out
            except Exception:
                pass
    return None, out

R = {}

# 建库
run("init")

# 1. 建三级链路
for code, parent in [("alice", None), ("bob", "alice"), ("carol", "bob"), ("dave", "carol")]:
    args = ["create", "--code", code, "--name", code.upper()]
    if parent:
        args += ["--parent", parent]
    run(*args)

# 2. dave 下单 9900 分
run("bind", "--buyer", "u_dave", "--ref", "dave")
res, out = jrun("convert", "--order", "ORD-001", "--buyer", "u_dave", "--amount", "9900")
print("下单输出:", out.strip()[:300])

# 直接查库验证（不信 CLI 输出）
c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row
rows = list(c.execute("""SELECT a.code, cm.level, cm.rate_bps, cm.amount_cents
                         FROM commissions cm JOIN affiliates a ON a.id=cm.affiliate_id
                         WHERE cm.conversion_id=(SELECT id FROM conversions WHERE order_ref='ORD-001')
                         ORDER BY cm.level"""))
got = {r["code"]: r["amount_cents"] for r in rows}
R["1_三级佣金金额"] = (got == {"dave": 2970, "carol": 990, "bob": 495}, got)
R["2_合计4455"] = (sum(got.values()) == 4455, sum(got.values()))
R["3_alice无佣金(超3级)"] = ("alice" not in got, "alice" in got)

# 3. 幂等重放
before = c.execute("SELECT COUNT(*) FROM commissions").fetchone()[0]
run("convert", "--order", "ORD-001", "--buyer", "u_dave", "--amount", "9900")
after = c.execute("SELECT COUNT(*) FROM commissions").fetchone()[0]
R["4_幂等不翻倍"] = (before == after == 3, f"{before}->{after}")

# 4. 整数精度：1 分 × 30% 应该是 0
run("create", "--code", "tiny")
run("bind", "--buyer", "u_tiny", "--ref", "tiny")
run("convert", "--order", "ORD-TINY", "--buyer", "u_tiny", "--amount", "1")
trow = list(c.execute("""SELECT cm.amount_cents FROM commissions cm
                         WHERE cm.conversion_id=(SELECT id FROM conversions WHERE order_ref='ORD-TINY')"""))
# 1 分 × 30% = 0.3 分 → 四舍五入 0 → 引擎正确做法是"不落库"而非记 0
R["5_1分×30%不产生佣金记录"] = (len(trow) == 0, [x[0] for x in trow])

# 5. 自荐
run("create", "--code", "selfy")
run("bind", "--buyer", "selfy", "--ref", "selfy")   # buyer_id 与 affiliate user_id 无关，这里测 create 时 user_id
r = run("create", "--code", "selfy2", "--user-id", "selfy2", "--parent", "selfy2")
R["6_自建上级被拒"] = (r.returncode != 0 or "自" in (r.stdout + r.stderr)
                       or "cycle" in (r.stdout + r.stderr).lower(),
                       (r.stdout + r.stderr).strip()[:120])

# 6. 防环：alice 挂到 dave 下
r = run("create", "--code", "alice_dup", "--parent", "dave")
# alice_dup 是新码，不算环；真正测环要把已有 alice 的 parent 改掉
# 直接测：让 dave 的子孙当 alice 的上级 —— 用 create 时 parent 指向自己的子孙
r2 = run("create", "--code", "loop_test", "--parent", "loop_test")
R["7_自引用被拒"] = (r2.returncode != 0, (r2.stdout + r2.stderr).strip()[:120])

# 7. 重复绑定
r = run("bind", "--buyer", "u_dave", "--ref", "alice")
bound = c.execute("SELECT affiliate_id FROM referrals WHERE buyer_id='u_dave'").fetchone()
orig = c.execute("SELECT id FROM affiliates WHERE code='dave'").fetchone()[0]
R["8_重复绑定被拒且保留原推荐人"] = (bound and bound[0] == orig,
                                    f"绑定={bound[0] if bound else None} 原={orig}")

# 8. 提现
bal, _ = jrun("balance", "--code", "dave")
print("dave 余额:", json.dumps(bal, ensure_ascii=False) if bal else "<解析失败>")
r = run("payout", "--code", "dave", "--amount", "100")  # 低于最低 1000
R["9_低于最低提现额被拒"] = (r.returncode != 0, (r.stdout + r.stderr).strip()[:100])

# 9. 退款 void
r = run("void", "--order", "ORD-001", "--reason", "测试退款")
vrows = list(c.execute("""SELECT status FROM commissions cm
                          WHERE cm.conversion_id=(SELECT id FROM conversions WHERE order_ref='ORD-001')"""))
R["10_退款全部void"] = (all(x[0] == "void" for x in vrows), [x[0] for x in vrows])

# 10. 费率超限校验
r = subprocess.run([PY, "-X", "utf8", AFF, "--db",
                    r"C:/Users/admin/AppData/Local/hermes/cache/scratch/aff_bad.db",
                    "init", "--rate1", "6000"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
R["11_费率>50%被拒"] = (r.returncode != 0, (r.stdout + r.stderr).strip()[:100])

# 11. 表结构完整性
tables = {x[0] for x in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
need = {"affiliates", "referrals", "conversions", "commissions", "payouts", "audit_log"}
R["12_六张表齐全"] = (need <= tables, sorted(tables))
c.close()

print("\n" + "=" * 62)
ok = 0
for k, (v, detail) in R.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if not v:
        print(f"        实际: {detail}")
    ok += 1 if v else 0
print(f"\n结果: {ok}/{len(R)}")
sys.exit(0 if ok == len(R) else 1)
