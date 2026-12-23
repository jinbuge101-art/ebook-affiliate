# -*- coding: utf-8 -*-
"""端到端验收（v2 在线链路）：真起 HTTP 服务，真实签名回调 → 发码 → 买家自取 → 佣金 → 退款废码。

与旧版的差别（2026-12-24）：
- 回调协议改为 X-Callback-Signature 头签名原始报文，事件必须含
  channel/merchant/event_id/txn_ref/kind/edition，并与 online_orders 行逐字段一致；
- 订单必须先由 POST /api/create-order 落库（带 owner cookie），回调不再直接回激活码；
- 验签后由 drain_events 发 v2 码，买家凭 owner cookie 走 POST /api/order-delivery 取码。
旧版发 sign 字段、期望回调直接返回 activation，在新协议下必然被拒 —— 那不是产品坏了。
"""
import hashlib
import hmac
import json
import os
import secrets
from _paths import PY, ROOT, CONV, BASE, ORD, AFF, check_layout
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

check_layout()

ODB = os.path.join(BASE, "e2e_orders.db")
ADB = os.path.join(BASE, "e2e_aff.db")
BOOKS_JSON = os.path.join(BASE, "e2e_books.json")
V2_KEY = os.path.join(BASE, "e2e_v2.key")
CONTENT_KEY = os.path.join(BASE, "e2e_content.key")
DUMMY_BOOK = os.path.join(BASE, "e2e_dummy_locked.html")
PORT = 18901
ORIGIN = "https://reader.example.invalid"
PAY_SEC = "e2e_pay_2026"
ACT_SEC = "e2e_act_2026"
TOKEN = "e2e_tok"
CHANNEL = "e2echan"
MERCHANT = "e2emch"
BOOK_KEY = "AI员工"
EDITION = "demo-1"
AMOUNT = 9900
BUYER = "u_buyer1"

for p in (ODB, ADB, V2_KEY, CONTENT_KEY):
    if os.path.exists(p):
        os.remove(p)
for suffix in ("-wal", "-shm", ".initialized"):
    for base in (ODB, ADB):
        if os.path.exists(base + suffix):
            os.remove(base + suffix)

# 两把独立密钥：内容密钥与激活密钥必须不同（Config.content_key 会硬校验）
Path = __import__("pathlib").Path
Path(V2_KEY).write_bytes(secrets.token_bytes(32))
Path(CONTENT_KEY).write_bytes(secrets.token_bytes(32))
Path(DUMMY_BOOK).write_text("<html><body><h1>E2E</h1></body></html>", encoding="utf-8")
with open(BOOKS_JSON, "w", encoding="utf-8") as f:
    json.dump({BOOK_KEY: {"title": BOOK_KEY, "amount_cents": AMOUNT,
                          "description": "验收书", "file": "e2e_dummy_locked.html",
                          "edition": EDITION}}, f, ensure_ascii=False)

ENV = dict(os.environ)
ENV.update({
    "EBOOK_PAY_SECRET": PAY_SEC, "EBOOK_ACT_SECRET": ACT_SEC,
    "EBOOK_ORDER_TOKEN": TOKEN, "EBOOK_AFF_DB": ADB, "PYTHONPATH": "",
    "EBOOK_BOOKS_FILE": BOOKS_JSON, "EBOOK_BOOK_DIR": BASE,
    "EBOOK_READER_ORIGIN": ORIGIN, "EBOOK_CHANNEL": CHANNEL,
    "EBOOK_MERCHANT": MERCHANT, "EBOOK_V2_KEY": V2_KEY,
    "EBOOK_CONTENT_KEY": CONTENT_KEY,
    "EBOOK_SETTINGS_DB": os.path.join(BASE, "e2e_settings.db"),
})

R = {}
COOKIE = [""]


def headers(extra=None):
    h = {"Host": "reader.example.invalid", "Origin": ORIGIN,
         "X-Forwarded-Proto": "https", "X-Real-IP": "192.0.2.1",
         "Content-Type": "application/json"}
    if COOKIE[0]:
        h["Cookie"] = COOKIE[0]
    h.update(extra or {})
    return h


def request(path, body=None, raw=None, extra=None, method=None):
    """body/raw 都为 None 才是 GET。空字节串不是 GET —— 旧写法把 /health
    发成 POST，服务端只认 GET，于是探活永远失败。"""
    if raw is not None:
        data, method = raw, method or "POST"
    elif body is not None:
        data, method = json.dumps(body, ensure_ascii=False).encode("utf-8"), method or "POST"
    else:
        data, method = None, method or "GET"
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=data,
                                 headers=headers(extra), method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            sc = r.headers.get("Set-Cookie") or ""
            for part in sc.split(","):
                seg = part.strip().split(";")[0]
                if seg.startswith("__Host-read-") and seg not in COOKIE:
                    COOKIE[0] = seg
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def post(path, body=None, raw=None, extra=None):
    return request(path, body=body, raw=raw, extra=extra, method="POST")


# --- 分销三级关系 ---
subprocess.run([PY, "-X", "utf8", AFF, "--db", ADB, "init"], env=ENV,
               capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
for c, parent in [("alice", None), ("bob", "alice"), ("carol", "bob")]:
    a = [PY, "-X", "utf8", AFF, "--db", ADB, "create", "--code", c, "--name", c.upper()]
    if parent:
        a += ["--parent", parent]
    subprocess.run(a, env=ENV, capture_output=True,
                   stdin=subprocess.DEVNULL, timeout=120)
subprocess.run([PY, "-X", "utf8", ORD, "--db", ODB, "init"], env=ENV,
               capture_output=True, stdin=subprocess.DEVNULL, timeout=120)

SERVER_LOG = os.path.join(BASE, "e2e_orders_server.log")
_logfp = open(SERVER_LOG, "wb")
proc = subprocess.Popen([PY, "-X", "utf8", ORD, "--db", ODB, "serve", "--port", str(PORT)],
                        env=ENV, stdout=_logfp, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL)
ready = False
for _ in range(60):
    time.sleep(0.5)
    try:
        st, _ = request("/health")
        if st == 200:
            ready = True
            break
    except Exception:
        pass
R["1_服务启动"] = (ready, "ok" if ready else "起不来")

try:
    if not ready:
        print("[ABORT] 服务未启动，日志：")
        try:
            _logfp.flush()
            print(open(SERVER_LOG, encoding="utf-8", errors="replace").read()[-3000:])
        except Exception:
            pass
        raise SystemExit(1)

    # --- 建单（v2 必走这一步：回调必须对上 online_orders 行）---
    st, data = post("/api/create-order", {"book_key": BOOK_KEY, "buyer_id": BUYER, "ref": "carol"})
    ref = data.get("order_ref", "") if isinstance(data, dict) else ""
    R["2_建单成功"] = (st == 200 and bool(ref) and bool(COOKIE[0]),
                      f"{st} ref={ref[:12]} cookie={'有' if COOKIE[0] else '无'}")
    if not ref:
        raise SystemExit(1)

    def sign(raw):
        return hmac.digest(PAY_SEC.encode(), raw, "sha256").hex()

    def event(kind="payment_success", **over):
        ev = {"channel": CHANNEL, "merchant": MERCHANT, "event_id": "evt-" + kind,
              "kind": kind, "order_ref": ref, "txn_ref": "txn-1", "buyer_id": BUYER,
              "book_key": BOOK_KEY, "edition": EDITION, "currency": "CNY",
              "amount_cents": AMOUNT, "ts": int(time.time())}
        ev.update(over)
        return ev

    # --- 正确签名回调 ---
    raw = json.dumps(event(), ensure_ascii=False).encode("utf-8")
    st, res = post("/api/pay/callback", raw=raw,
                   extra={"X-Callback-Signature": sign(raw)})
    R["3_签名回调成功"] = (st == 200 and res.get("ok") is True, f"{st} {res}")

    oc = sqlite3.connect(ODB)
    row = oc.execute("SELECT status, activation FROM orders WHERE order_ref=?", (ref,)).fetchone()
    R["4_订单转paid"] = (bool(row) and row[0] == "paid", row[0] if row else "无单")

    # --- 买家自取激活码（owner cookie）---
    st, dev = post("/api/order-delivery", {"order_ref": ref})
    act = dev.get("activation", "") if isinstance(dev, dict) else ""
    R["5_买家自取激活码"] = (st == 200 and len(act) == 16 and dev.get("state") == "paid",
                          f"{st} state={dev.get('state')} len={len(act)}")
    R["6_取码带阅读入口"] = (bool(dev.get("reader_url")) if isinstance(dev, dict) else False,
                          (dev or {}).get("reader_url"))

    # --- 幂等：重复回调同码 ---
    st2, res2 = post("/api/pay/callback", raw=raw, extra={"X-Callback-Signature": sign(raw)})
    st3, dev2 = post("/api/order-delivery", {"order_ref": ref})
    R["7_重复回调幂等"] = (st2 == 200 and dev2.get("activation") == act, f"{st2} 同码={dev2.get('activation') == act}")

    # --- 坏签名 ---
    bad_raw = json.dumps(event(event_id="evt-bad"), ensure_ascii=False).encode("utf-8")
    st, res = post("/api/pay/callback", raw=bad_raw, extra={"X-Callback-Signature": "0" * 64})
    R["8_坏签名拒绝"] = (st in (401, 403), st)

    # --- 旧协议哨兵：sign 字段不再被接受 ---
    legacy = event(event_id="evt-legacy")
    legacy["sign"] = "0" * 64
    lraw = json.dumps(legacy, ensure_ascii=False).encode("utf-8")
    st, res = post("/api/pay/callback", raw=lraw, extra={"X-Callback-Signature": sign(lraw)})
    R["9_旧sign字段被拒"] = (st in (400, 401, 403), st)

    # --- 三级佣金 ---
    ac = sqlite3.connect(ADB)
    rows = list(ac.execute("""SELECT a.code, cm.amount_cents FROM commissions cm
                              JOIN affiliates a ON a.id=cm.affiliate_id
                              WHERE cm.conversion_id=(SELECT id FROM conversions
                                                      WHERE order_ref=?)
                              ORDER BY cm.level""", (ref,)))
    got = {c: amt for c, amt in rows}
    R["10_三级佣金30-10-5"] = (got == {"carol": 2970, "bob": 990, "alice": 495}, got)

    # --- 退款：订单转 refunded + 佣金 void + 码作废 ---
    rev = event(kind="refund_success", refund_ref="rf-1")
    rraw = json.dumps(rev, ensure_ascii=False).encode("utf-8")
    st, res = post("/api/refund/callback", raw=rraw, extra={"X-Callback-Signature": sign(rraw)})
    R["11_退款回调成功"] = (st == 200, f"{st} {res}")

    ost = oc.execute("SELECT status, refunded_at FROM orders WHERE order_ref=?", (ref,)).fetchone()
    R["12_订单转refunded"] = (ost[0] == "refunded" and bool(ost[1]), ost)
    vrows = [x[0] for x in ac.execute("""SELECT status FROM commissions WHERE conversion_id=
                                       (SELECT id FROM conversions WHERE order_ref=?)""", (ref,))]
    R["13_退款后佣金void"] = (vrows == ["void"] * 3, vrows)

    with sqlite3.connect(ODB) as chk:
        gen = chk.execute("SELECT generation, length(binding) FROM activation_v2 WHERE order_ref=?",
                          (ref,)).fetchone()
    R["14_退款后激活码作废"] = (bool(gen) and gen[0] >= 2, gen)
    st, dev3 = post("/api/order-delivery", {"order_ref": ref})
    R["15_退款后买家取不到码"] = (dev3.get("state") == "refunded" and not dev3.get("activation"),
                            f"state={dev3.get('state')} act={dev3.get('activation')!r}")

    oc.close()
    ac.close()
finally:
    try:
        _logfp.close()
    except Exception:
        pass
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()

print("\n" + "=" * 58)
ok = 0
for k, (v, d) in sorted(R.items(), key=lambda x: int(x[0].split("_")[0])):
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if not v:
        print(f"        实际: {d}")
    ok += 1 if v else 0
print(f"\n结果: {ok}/{len(R)}")
sys.exit(0 if ok == len(R) else 1)
