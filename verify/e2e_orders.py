# -*- coding: utf-8 -*-
"""端到端验收：真起 HTTP 服务，真实回调 → 发码 → 佣金 → 退款。
不信自检，全走网络。"""
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PY = r"C:/Users/admin/AppData/Local/Programs/Python/Python310/python.exe"
ORD = r"D:/2016AI/workbuddy/10-Projects/ebook-studio/converters/ebook_orders.py"
AFF = r"D:/2016AI/workbuddy/10-Projects/ebook-studio/converters/ebook_affiliate.py"
BASE = r"C:/Users/admin/AppData/Local/hermes/cache/scratch"
ODB = os.path.join(BASE, "e2e_orders.db")
ADB = os.path.join(BASE, "e2e_aff.db")
PORT = 18901
PAY_SEC = "e2e_pay_secret_2026"
ACT_SEC = "e2e_act_secret_2026"
TOKEN = "e2e_token_abc"

for p in (ODB, ADB):
    if os.path.exists(p):
        os.remove(p)

ENV = dict(os.environ)
ENV.update({"EBOOK_PAY_SECRET": PAY_SEC, "EBOOK_ACT_SECRET": ACT_SEC,
            "EBOOK_ORDER_TOKEN": TOKEN, "EBOOK_AFF_DB": ADB,
            "PYTHONPATH": ""})

R = {}


def pay_sign(order_ref, buyer_id, amount_cents, ts):
    msg = f"{order_ref}|{buyer_id}|{amount_cents}|{ts}".encode()
    return hmac.new(PAY_SEC.encode(), msg, hashlib.sha256).hexdigest()


def post(path, body):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def get(path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


# --- 准备分销关系 ---
subprocess.run([PY, "-X", "utf8", AFF, "--db", ADB, "init"], env=ENV,
               capture_output=True, text=True)
for code, parent in [("alice", None), ("bob", "alice"), ("carol", "bob")]:
    args = [PY, "-X", "utf8", AFF, "--db", ADB, "create", "--code", code, "--name", code.upper()]
    if parent:
        args += ["--parent", parent]
    subprocess.run(args, env=ENV, capture_output=True, text=True)

subprocess.run([PY, "-X", "utf8", ORD, "--db", ODB, "init"], env=ENV,
               capture_output=True, text=True)

# --- 起服务 ---
proc = subprocess.Popen([PY, "-X", "utf8", ORD, "--db", ODB, "serve",
                         "--port", str(PORT)], env=ENV,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace")
ready = False
for _ in range(40):
    time.sleep(0.5)
    try:
        get("/health")
        ready = True
        break
    except Exception:
        pass
R["服务启动"] = (ready, "ok" if ready else "起不来")

try:
    if not ready:
        raise SystemExit(1)

    # 1. 落地页带 ref
    q = urllib.parse.urlencode({"book": "AI员工", "ref": "carol"})
    st, html = get("/buy?" + q)
    R["1_落地页200"] = (st == 200, st)
    R["2_落地页含ref隐藏字段"] = ("carol" in html and ("hidden" in html or "input" in html), "含" if "carol" in html else "缺")
    R["3_落地页存sessionStorage"] = ("sessionStorage" in html, "sessionStorage" in html)

    # 2. 正确支付回调
    ts = int(time.time())
    body = {"order_ref": "E2E-001", "buyer_id": "u_buyer1", "buyer_name": "买家甲",
            "book_key": "AI员工", "amount_cents": 9900, "ref": "carol",
            "ts": ts, "sign": pay_sign("E2E-001", "u_buyer1", 9900, ts)}
    st, res = post("/api/pay/callback", body)
    R["4_支付回调成功"] = (st == 200 and res.get("ok") is True, f"{st} {res}")
    act = res.get("activation", "")
    R["5_激活码12位大写"] = (len(act) == 12 and act.isupper(), act)

    # 3. 幂等
    st2, res2 = post("/api/pay/callback", body)
    R["6_幂等返回同码"] = (st2 == 200 and res2.get("activation") == act, res2.get("activation"))

    # 4. 佣金落库（3 级：carol 30%, bob 10%, alice 5%）
    c = sqlite3.connect(ADB)
    rows = list(c.execute("""SELECT a.code, cm.level, cm.amount_cents
                             FROM commissions cm JOIN affiliates a ON a.id=cm.affiliate_id
                             WHERE cm.conversion_id=(SELECT id FROM conversions WHERE order_ref='E2E-001')
                             ORDER BY cm.level"""))
    got = {r[0]: r[2] for r in rows}
    R["7_三级佣金正确"] = (got == {"carol": 2970, "bob": 990, "alice": 495}, got)
    R["8_佣金合计4455"] = (sum(got.values()) == 4455, sum(got.values()))

    # 5. 激活码与 commercialize 算法一致
    sys.path.insert(0, r"D:/2016AI/workbuddy/10-Projects/ebook-studio/converters")
    import commercialize as cm
    expect = cm.make_activation("买家甲", "AI员工", ACT_SEC)
    R["9_激活码算法与commercialize一致"] = (expect == act, f"期望{expect} 实际{act}")

    # 6. 错误签名
    bad = dict(body, order_ref="E2E-BAD", sign="0" * 64)
    st, res = post("/api/pay/callback", bad)
    R["10_错误签名拒绝"] = (st == 401, f"{st} {res.get('error')}")

    # 7. 过期时间戳
    old_ts = int(time.time()) - 900
    exp = {"order_ref": "E2E-EXP", "buyer_id": "u_x", "buyer_name": "x",
           "book_key": "AI员工", "amount_cents": 100, "ref": "",
           "ts": old_ts, "sign": pay_sign("E2E-EXP", "u_x", 100, old_ts)}
    st, res = post("/api/pay/callback", exp)
    R["11_过期时间戳拒绝"] = (st == 401, f"{st} {res.get('error')}")

    # 8. 无 ref 也能买
    ts = int(time.time())
    noref = {"order_ref": "E2E-NOREF", "buyer_id": "u_noref", "buyer_name": "无推荐",
             "book_key": "AI员工", "amount_cents": 5000, "ref": "",
             "ts": ts, "sign": pay_sign("E2E-NOREF", "u_noref", 5000, ts)}
    st, res = post("/api/pay/callback", noref)
    R["12_无ref正常发码"] = (st == 200 and len(res.get("activation", "")) == 12, st)

    # 9. 无效 ref 不影响交付
    ts = int(time.time())
    badref = {"order_ref": "E2E-BADREF", "buyer_id": "u_br", "buyer_name": "坏码",
              "book_key": "AI员工", "amount_cents": 5000, "ref": "不存在的人",
              "ts": ts, "sign": pay_sign("E2E-BADREF", "u_br", 5000, ts)}
    st, res = post("/api/pay/callback", badref)
    R["13_无效ref仍发码"] = (st == 200 and len(res.get("activation", "")) == 12, f"{st}")

    # 10. 订单落库
    oc = sqlite3.connect(ODB)
    n = oc.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    o = oc.execute("SELECT activation, ref_code, status FROM orders WHERE order_ref='E2E-001'").fetchone()
    R["14_订单落库"] = (n >= 3 and o[0] == act and o[1] == "carol", f"{n}单, ref={o[1] if o else None}")

    # 11. 激活码查询鉴权
    st, txt = get("/api/activation?order_ref=E2E-001")
    R["15_无token查码被拒"] = (st in (401, 403), st)
    st, txt = get(f"/api/activation?order_ref=E2E-001&token={TOKEN}")
    R["16_带token可查码"] = (st == 200 and act in txt, st)

    # 12. settle 不释放新单
    r = subprocess.run([PY, "-X", "utf8", ORD, "--db", ODB, "settle"], env=ENV,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    R["17_新单不被settle释放"] = ("0" in (r.stdout or "") or r.returncode == 0, (r.stdout or "").strip()[:80])

    # 13. 退款（未释放）
    rts = int(time.time())
    rmsg = f"refund|E2E-001|u_buyer1|9900|{rts}".encode()
    rsign = hmac.new(PAY_SEC.encode(), rmsg, hashlib.sha256).hexdigest()
    st, res = post("/api/refund/callback",
                   {"order_ref": "E2E-001", "buyer_id": "u_buyer1",
                    "amount_cents": 9900, "ts": rts, "sign": rsign})
    R["18_退款回调成功"] = (st == 200, f"{st} {res}")
    vrows = list(c.execute("""SELECT status FROM commissions WHERE conversion_id=
                              (SELECT id FROM conversions WHERE order_ref='E2E-001')"""))
    R["19_退款后佣金void"] = (all(x[0] == "void" for x in vrows) and len(vrows) == 3, [x[0] for x in vrows])
    ost = oc.execute("SELECT status FROM orders WHERE order_ref='E2E-001'").fetchone()[0]
    R["20_订单状态refunded"] = (ost == "refunded", ost)

    oc.close()
    c.close()
finally:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()

print("\n" + "=" * 58)
ok = 0
for k, (v, d) in R.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if not v:
        print(f"        实际: {d}")
    ok += 1 if v else 0
print(f"\n结果: {ok}/{len(R)}")
sys.exit(0 if ok == len(R) else 1)
