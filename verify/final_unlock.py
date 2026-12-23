# -*- coding: utf-8 -*-
"""终极验收（v1.2 在线链路）：建单 → 签名回调 → 买家取码 → 真兑换 → 退款后码失效。

为什么重写（2026-12-24）：
- 旧版验的是「离线 12 位激活码 + commercialize 打包静态书」，v1.2 在线商品已改走
  activation_v2（16 位派生码）+ online_reader 逐章密封，旧断言必然失败；
- 旧版还发 sign 字段，新协议只认 X-Callback-Signature 头。

现在验四件要紧事：
1. 未兑换时 paid 章节取不到明文；
2. 兑换后同一章节能取到明文（码是真能用，不只是发出来）；
3. 错码被拒；
4. 退款回调后同一个码立刻失效（防白嫖全书）。
"""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from _paths import PY, ROOT, CONV, BASE, ORD, AFF, check_layout

check_layout()
sys.path.insert(0, CONV)
import online_reader  # noqa: E402

ODB = os.path.join(BASE, "final_orders.db")
ADB = os.path.join(BASE, "final_aff.db")
V2_KEY = os.path.join(BASE, "final_v2.key")
CONTENT_KEY = os.path.join(BASE, "final_content.key")
BOOKS_JSON = os.path.join(BASE, "final_books.json")
SEALED = os.path.join(BASE, "final_online.json")
PORT = 18902
ORIGIN = "https://reader.example.invalid"
PAY_SEC = "final_pay_2026"
ACT_SEC = "final_act_2026"
TOKEN = "final_tok"
CHANNEL = "finalchan"
MERCHANT = "finalmch"
BOOK_KEY = "AI员工与Agent工程化"
EDITION = "final-1"
AMOUNT = 9900
BUYER = "u_final_001"
CANARY = "canvas-canary-final-001"

for f in (ODB, ADB, V2_KEY, CONTENT_KEY, BOOKS_JSON, SEALED):
    for suf in ("", "-wal", "-shm", ".initialized"):
        if os.path.exists(f + suf):
            try:
                os.remove(f + suf)
            except OSError:
                pass

Path(V2_KEY).write_bytes(secrets.token_bytes(32))
Path(CONTENT_KEY).write_bytes(secrets.token_bytes(32))
content_key = Path(CONTENT_KEY).read_bytes()

ENV = dict(os.environ)
ENV.update({
    "EBOOK_PAY_SECRET": PAY_SEC, "EBOOK_ACT_SECRET": ACT_SEC,
    "EBOOK_ORDER_TOKEN": TOKEN, "EBOOK_AFF_DB": ADB, "PYTHONPATH": "",
    "EBOOK_BOOKS_FILE": BOOKS_JSON, "EBOOK_BOOK_DIR": BASE,
    "EBOOK_READER_ORIGIN": ORIGIN, "EBOOK_CHANNEL": CHANNEL,
    "EBOOK_MERCHANT": MERCHANT, "EBOOK_V2_KEY": V2_KEY,
    "EBOOK_CONTENT_KEY": CONTENT_KEY,
    "EBOOK_SETTINGS_DB": os.path.join(BASE, "final_settings.db"),
})

R = {}
COOKIE = [""]


# ---------- 1. 造一本三章小书并逐章密封 ----------
source = (
    "<html><body>"
    "<h1>第一章 测试</h1><p>" + CANARY + "。</p>"
    "<h1>第二章 继续</h1><p>第二章正文。</p>"
    "<h1>第三章 结尾</h1><p>第三章正文。</p>"
    "</body></html>"
)
try:
    sealed = online_reader.build(source, BOOK_KEY, EDITION, ["paid"] * 3, content_key)
    chapters = 3
except ValueError as exc:
    sealed, chapters = None, str(exc)
R["1_章节逐章密封"] = (sealed is not None, f"{chapters} 章")
if sealed is None:
    print("密封失败：", chapters)
    sys.exit(1)
if isinstance(sealed, (bytes, bytearray)):
    Path(SEALED).write_bytes(sealed)
else:
    Path(SEALED).write_text(sealed, encoding="utf-8")
Path(BOOKS_JSON).write_text(json.dumps({
    BOOK_KEY: {"title": BOOK_KEY, "amount_cents": AMOUNT, "description": "验收书",
              "file": "final_online.json", "edition": EDITION}},
    ensure_ascii=False), encoding="utf-8")


# ---------- 2. 起服务 ----------
subprocess.run([PY, "-X", "utf8", AFF, "--db", ADB, "init"], env=ENV,
               capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
for code, parent in (("alice", None), ("bob", "alice")):
    a = [PY, "-X", "utf8", AFF, "--db", ADB, "create", "--code", code, "--name", code]
    if parent:
        a += ["--parent", parent]
    subprocess.run(a, env=ENV, capture_output=True,
                   stdin=subprocess.DEVNULL, timeout=120)
subprocess.run([PY, "-X", "utf8", ORD, "--db", ODB, "init"], env=ENV,
               capture_output=True, stdin=subprocess.DEVNULL, timeout=120)

SERVER_LOG = os.path.join(BASE, "final_server.log")
logfp = open(SERVER_LOG, "wb")
proc = subprocess.Popen([PY, "-X", "utf8", ORD, "--db", ODB, "serve", "--port", str(PORT)],
                        env=ENV, stdout=logfp, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL)


def headers(extra=None):
    h = {"Host": "reader.example.invalid", "Origin": ORIGIN,
         "X-Forwarded-Proto": "https", "X-Real-IP": "192.0.2.1",
         "Content-Type": "application/json"}
    if COOKIE[0]:
        h["Cookie"] = COOKIE[0]
    h.update(extra or {})
    return h


def request(path, body=None, raw=None, extra=None, method=None):
    if raw is not None:
        data, method = raw, method or "POST"
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        method = method or "POST"
    else:
        data, method = None, method or "GET"
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), data=data,
                                 headers=headers(extra), method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            for part in (r.headers.get("Set-Cookie") or "").split(","):
                seg = part.strip().split(";")[0]
                if seg.startswith("__Host-read-"):
                    COOKIE[0] = seg
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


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
R["2_订单服务启动"] = (ready, "ok" if ready else "失败")

try:
    if not ready:
        print("[ABORT] 服务未启动，日志：")
        logfp.flush()
        print(Path(SERVER_LOG).read_text(encoding="utf-8", errors="replace")[-2000:])
        raise SystemExit(1)

    st, data = request("/api/create-order",
                       {"book_key": BOOK_KEY, "buyer_id": BUYER, "ref": "bob"})
    ref = data.get("order_ref", "") if isinstance(data, dict) else ""
    R["3_建单成功"] = (st == 200 and bool(ref) and bool(COOKIE[0]), "%s %s" % (st, ref[:14]))
    if not ref:
        raise SystemExit(1)

    st, _ = request("/api/chapter", {"book_key": BOOK_KEY, "number": 1, "order_ref": ref})
    R["4_未付款取不到正文"] = (st == 403, st)

    event = {"channel": CHANNEL, "merchant": MERCHANT, "event_id": "evt-final-1",
             "kind": "payment_success", "order_ref": ref, "txn_ref": "txn-final-1",
             "buyer_id": BUYER, "book_key": BOOK_KEY, "edition": EDITION,
             "currency": "CNY", "amount_cents": AMOUNT, "ts": int(time.time())}
    raw = json.dumps(event, ensure_ascii=False).encode("utf-8")
    sig = hmac.digest(PAY_SEC.encode(), raw, "sha256").hex()
    st, res = request("/api/pay/callback", raw=raw, extra={"X-Callback-Signature": sig})
    R["5_签名回调成功"] = (st == 200 and res.get("ok") is True, "%s %s" % (st, res))

    st, dev = request("/api/order-delivery", {"order_ref": ref})
    act = dev.get("activation", "") if isinstance(dev, dict) else ""
    R["6_买家自取激活码"] = (st == 200 and len(act) == 16,
                          "%s state=%s len=%d" % (st, (dev or {}).get("state"), len(act)))

    st, _ = request("/api/chapter", {"book_key": BOOK_KEY, "number": 1, "order_ref": ref})
    R["7_拿到码但未兑换仍锁"] = (st == 403, st)

    st, _ = request("/api/redeem", {"order_ref": ref, "code": "0" * 16})
    R["8_错码被拒"] = (st in (401, 403, 429), st)

    st, res = request("/api/redeem", {"order_ref": ref, "code": act})
    R["9_真兑换成功"] = (st == 200 and res.get("ok") is True, "%s %s" % (st, res))

    st, chap = request("/api/chapter", {"book_key": BOOK_KEY, "number": 1, "order_ref": ref})
    body = json.dumps(chap, ensure_ascii=False) if isinstance(chap, dict) else str(chap)
    R["10_兑换后能读正文"] = (st == 200 and CANARY in body,
                          "%s 命中=%s" % (st, CANARY in body))

    con = sqlite3.connect(ADB)
    rows = list(con.execute(
        "SELECT a.code, cm.amount_cents FROM commissions cm "
        "JOIN affiliates a ON a.id=cm.affiliate_id "
        "WHERE cm.conversion_id=(SELECT id FROM conversions WHERE order_ref=?) "
        "ORDER BY cm.level", (ref,)))
    got = {c: amt for c, amt in rows}
    R["11_两级佣金30-10"] = (got == {"bob": 2970, "alice": 990}, got)
    con.close()

    rev = dict(event, kind="refund_success", event_id="evt-final-2",
               refund_ref="rf-final-1")
    rraw = json.dumps(rev, ensure_ascii=False).encode("utf-8")
    rsig = hmac.digest(PAY_SEC.encode(), rraw, "sha256").hex()
    st, res = request("/api/refund/callback", raw=rraw, extra={"X-Callback-Signature": rsig})
    R["12_退款回调成功"] = (st == 200, "%s %s" % (st, res))

    st, _ = request("/api/redeem", {"order_ref": ref, "code": act})
    R["13_退款后旧码失效"] = (st in (401, 403), st)
    st, _ = request("/api/chapter", {"book_key": BOOK_KEY, "number": 1, "order_ref": ref})
    R["14_退款后读不到正文"] = (st == 403, st)

finally:
    try:
        logfp.close()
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
    print("  %s  %s" % ("PASS" if v else "FAIL", k))
    if not v:
        print("        实际: %s" % (d,))
    ok += 1 if v else 0
print("\n结果: %d/%d" % (ok, len(R)))
sys.exit(0 if ok == len(R) else 1)
