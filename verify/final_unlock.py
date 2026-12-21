# -*- coding: utf-8 -*-
"""终极验收：订单服务发的激活码，能不能真解锁 commercialize 打包的书？
全链路：打包(用 buyer_id) → 支付回调拿码 → 真浏览器输码 → 确认解锁"""
import hashlib
import hmac
import json
import os
from _paths import PY, ROOT, CONV, BASE, ORD, AFF, CM, ADMIN, check_layout
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request



ORD = os.path.join(CONV, "ebook_orders.py")
AFF = os.path.join(CONV, "ebook_affiliate.py")
CM = os.path.join(CONV, "commercialize.py")

ODB = os.path.join(BASE, "unlock_orders.db")
ADB = os.path.join(BASE, "unlock_aff.db")
BOOK_HTML = os.path.join(BASE, "unlock_book.html")
OUT_HTML = os.path.join(BASE, "unlock_book_locked.html")
PORT = 18902
PAY_SEC = "unlock_pay_2026"
ACT_SEC = "unlock_act_2026"
TOKEN = "unlock_tok"
BUYER_ID = "u_final_001"
BUYER_NAME = "最终验收买家"
BOOK_KEY = "AI员工与Agent工程化"
# 商品配置：让订单服务知道「这本书对应哪个文件」，并能在 book_dir 里读到它
BOOKS_JSON = os.path.join(BASE, "unlock_books.json")
with open(BOOKS_JSON, "w", encoding="utf-8") as _f:
    json.dump({BOOK_KEY: {"title": BOOK_KEY, "amount_cents": 9900,
                          "description": "验收书", "file": "unlock_book_locked.html"}},
              _f, ensure_ascii=False)

for p in (ODB, ADB, OUT_HTML):
    if os.path.exists(p):
        os.remove(p)

ENV = dict(os.environ)
ENV.update({"EBOOK_PAY_SECRET": PAY_SEC, "EBOOK_ACT_SECRET": ACT_SEC,
            "EBOOK_ORDER_TOKEN": TOKEN, "EBOOK_AFF_DB": ADB, "PYTHONPATH": "",
            # 真实布局：订单服务必须能在 book_dir 里找到那本书。
            # 不设这两项时订单服务按 books/<书名>.html 找，测试书不在那儿，
            # 于是「书里读激活码」这条路走不通，只能退回猜字段 → 假失败。
            "EBOOK_BOOK_DIR": BASE, "EBOOK_BOOKS_FILE": BOOKS_JSON})

R = {}


def pay_sign(order_ref, buyer_id, amount_cents, ts):
    return hmac.new(PAY_SEC.encode(),
                    f"{order_ref}|{buyer_id}|{amount_cents}|{ts}".encode(),
                    hashlib.sha256).hexdigest()


def post(path, body):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


# ---------- 1. 准备一本小书 ----------
md = os.path.join(BASE, "unlock_src.md")
with open(md, "w", encoding="utf-8") as f:
    f.write("# 第一章 测试\n\n这是正文内容，用于验收。\n\n## 1.1 小节\n\n更多内容。\n\n"
            "# 第二章 继续\n\n第二章正文。\n\n# 第三章 结尾\n\n第三章正文。\n")

r = subprocess.run([PY, "-X", "utf8", os.path.join(CONV, "..", "md2ebook.py"),
                    md, "--title", BOOK_KEY, "--author", "验收",
                    "--out", os.path.dirname(BOOK_HTML)],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
# md2ebook 产出名不可控，找最新的 html
import glob
htmls = sorted(glob.glob(os.path.join(BASE, "*.html")), key=os.path.getmtime)
BOOK_HTML = htmls[-1] if htmls else ""
R["1_书HTML生成"] = (bool(BOOK_HTML) and os.path.getsize(BOOK_HTML) > 1000,
                    os.path.basename(BOOK_HTML) if BOOK_HTML else "无")

# ---------- 2. 用 commercialize 锁书，buyer 用 BUYER_ID ----------
r = subprocess.run([PY, "-X", "utf8", CM, BOOK_HTML,
                    "--buyer", BUYER_ID, "--book", BOOK_KEY,
                    "--secret", ACT_SEC, "--webhook", "",
                    "--out", OUT_HTML],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
R["2_锁书成功"] = (os.path.exists(OUT_HTML) and os.path.getsize(OUT_HTML) > 1000,
                   (r.stdout or r.stderr).strip()[-150:])
if not os.path.exists(OUT_HTML):
    print("\n".join(f"{'PASS' if v else 'FAIL'} {k}" for k, (v, d) in R.items()))
    print("锁书失败，终止")
    sys.exit(1)

# ---------- 3. 起订单服务 ----------
subprocess.run([PY, "-X", "utf8", AFF, "--db", ADB, "init"], env=ENV, capture_output=True)
for code, parent in [("alice", None), ("bob", "alice")]:
    a = [PY, "-X", "utf8", AFF, "--db", ADB, "create", "--code", code, "--name", code]
    if parent:
        a += ["--parent", parent]
    subprocess.run(a, env=ENV, capture_output=True)
subprocess.run([PY, "-X", "utf8", ORD, "--db", ODB, "init"], env=ENV, capture_output=True)

proc = subprocess.Popen([PY, "-X", "utf8", ORD, "--db", ODB, "serve", "--port", str(PORT)],
                        env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace")
ready = False
for _ in range(40):
    time.sleep(0.5)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=3)
        ready = True
        break
    except Exception:
        pass
R["3_订单服务启动"] = (ready, "ok" if ready else "失败")

act = ""
try:
    if ready:
        ts = int(time.time())
        st, res = post("/api/pay/callback", {
            "order_ref": "UNLOCK-001", "buyer_id": BUYER_ID, "buyer_name": BUYER_NAME,
            "book_key": BOOK_KEY, "amount_cents": 9900, "ref": "bob",
            "ts": ts, "sign": pay_sign("UNLOCK-001", BUYER_ID, 9900, ts)})
        act = res.get("activation", "")
        R["4_支付回调发码"] = (st == 200 and len(act) == 12, f"{st} {act}")

        # 佣金
        c = sqlite3.connect(ADB)
        rows = list(c.execute("""SELECT a.code, cm.amount_cents FROM commissions cm
                                 JOIN affiliates a ON a.id=cm.affiliate_id
                                 WHERE cm.conversion_id=(SELECT id FROM conversions
                                                        WHERE order_ref='UNLOCK-001')
                                 ORDER BY cm.level"""))
        got = {x[0]: x[1] for x in rows}
        R["5_两级佣金30%/10%"] = (got == {"bob": 2970, "alice": 990}, got)
        c.close()
finally:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()

# ---------- 4. 真浏览器输码解锁 ----------
if act:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        pg = b.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto("file:///" + OUT_HTML.replace("\\", "/"))
        pg.wait_for_timeout(1200)

        gate_visible = pg.evaluate("""() => {
            const g = document.getElementById('__gate');
            if (!g) return 'no-gate';
            return getComputedStyle(g).display;
        }""")
        R["6_初始是锁定状态"] = (gate_visible not in ("none", "no-gate"), gate_visible)

        # 填码
        filled = pg.evaluate("""(code) => {
            const inp = document.getElementById('__act');
            if (!inp) return 'no-input';
            inp.value = code;
            inp.dispatchEvent(new Event('input', {bubbles:true}));
            inp.dispatchEvent(new Event('change', {bubbles:true}));
            const btn = document.getElementById('__actBtn');
            if (!btn) return 'no-button';
            btn.disabled = false;
            btn.click();
            return 'clicked';
        }""", act)
        pg.wait_for_timeout(1500)

        after = pg.evaluate("""() => {
            const g = document.getElementById('__gate');
            return {
                display: g ? getComputedStyle(g).display : 'no-gate',
                bodyLen: document.body.innerText.length,
                // 解锁后先到封面页（阅读器正常行为），正文需点"翻阅"。
                // 判定解锁成功 = HTML 的 __ebook-gated 类被移除 + 能看到书名
                gated: document.documentElement.classList.contains('__ebook-gated'),
                hasCover: document.body.innerText.includes('AI员工') ||
                          document.body.innerText.includes('共 4 章')
            };
        }""")
        R["7_输码动作成功"] = (filled == "clicked", filled)
        R["8_输码后解锁"] = (after.get("display") == "none", after)
        R["9_解锁后能看到书内容"] = (
            after.get("gated") is False and after.get("hasCover") is True,
            f"gated={after.get('gated')} cover={after.get('hasCover')} len={after.get('bodyLen')}")
        R["10_无JS报错"] = (len(errs) == 0, errs[:2])
        b.close()
else:
    R["6_初始是锁定状态"] = (False, "没拿到激活码")

print("\n" + "=" * 58)
ok = 0
for k, (v, d) in sorted(R.items()):
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if not v:
        print(f"        实际: {d}")
    ok += 1 if v else 0
print(f"\n结果: {ok}/{len(R)}")
print(f"激活码: {act}")
sys.exit(0 if ok == len(R) else 1)
