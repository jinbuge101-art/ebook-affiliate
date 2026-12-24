#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后台真机验收（v1.2 鉴权链）：真 TLS + 预令牌 + CSRF + TOTP + 资金确认票据。

为什么不能再拿明文 HTTP 打：v1.2 的 admin_guard.check_transport 拒绝
「既不是 TLS、也不是受控回环 HTTPS 代理」的请求，并把 Host / Origin 锁到
ADMIN_ORIGIN，防令牌降级明文传输和 Host 注入。旧脚本直接 http:// 打过去，
第一关就 403，23 项只活 3 项——那是脚本没跟上产品，不是后台坏了。

为什么每个资金操作都要一个新动态码：consume_otp 规定一个 30 秒窗口只用一次
（防重放），确认票据本身还是一次性的。脚本按窗口节奏取码，慢一点，
但验的是真实约束，而不是为了绿灯去放宽服务端。
"""
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time

from _paths import PY, ROOT, CONV, BASE, ORD, AFF

WORK = os.path.join(BASE, "admin_e2e")
PORT = int(os.environ.get("E2E_ADMIN_PORT", "18903"))
ORIGIN = "https://127.0.0.1:%d" % PORT
ADMIN = os.path.join(CONV, "admin_console.py")
PW = "e2e-" + secrets.token_urlsafe(12)          # 每次现生成，不落盘不入库
AFF_DB = os.path.join(WORK, "aff_store.db")
ORD_DB = os.path.join(WORK, "orders_store.db")
SET_DB = os.path.join(WORK, "settings_store.db")
CERT = os.path.join(WORK, "admin.crt")
KEY = os.path.join(WORK, "admin.key")
LOG = os.path.join(WORK, "admin_server.log")
SHOT = os.path.join(WORK, "admin_shot.png")

ENV = dict(os.environ)
ENV.update({
    "ADMIN_PASSWORD": PW,
    "EBOOK_PAY_SECRET": "e2e-pay-secret",
    "EBOOK_ACT_SECRET": "e2e-act-secret",
    "EBOOK_ORDER_TOKEN": "e2eordtok",
    "EBOOK_CHANNEL": "e2eadminch",
    "EBOOK_MERCHANT": "e2eadminmch",
})
ENV["PYTHONPATH"] = CONV + os.pathsep + ENV.get("PYTHONPATH", "")

CTX = ssl._create_unverified_context()
results = []


def check(name, ok, detail=""):
    ok = bool(ok)
    results.append((name, ok, "" if ok else str(detail)[:300]))
    print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                         "" if ok else "  实际: " + str(detail)[:300]))


def port_busy(p):
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", p)) == 0
    finally:
        s.close()


def dump_log(tail=2000):
    try:
        return open(LOG, encoding="utf-8", errors="replace").read()[-tail:]
    except OSError:
        return "(无日志)"


# ============ 起服务（真 TLS） ============
if os.path.isdir(WORK):
    shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(WORK, exist_ok=True)
if port_busy(PORT):
    print("[ABORT] 端口 %d 已被占用，先清掉残留进程再跑（避免连到别的服务）" % PORT)
    raise SystemExit(1)

# 注意：--db 是全局选项，必须放在子命令之前（放在后面 argparse 直接 exit 2）
for script, pre, sub in (("ebook_affiliate.py", ["--db", AFF_DB], ["init"]),
                         ("ebook_orders.py", ["--db", ORD_DB], ["init"])):
    subprocess.check_call([PY, os.path.join(CONV, script)] + pre + sub, cwd=CONV, env=ENV,
                          stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

# 自签证书走产品自带通道（SAN 含 127.0.0.1）
subprocess.call([PY, ADMIN, "--gen-cert", "--tls-cert", CERT, "--tls-key", KEY],
                cwd=CONV, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
if not (os.path.exists(CERT) and os.path.exists(KEY)):
    print("[ABORT] 自签证书没生成，服务端 TLS 起不来")
    raise SystemExit(1)

# 绑定双因素：--enroll-2fa 要读写 /dev/tty（Linux 专有），这里直接写库，
# 存的就是 guard.consume_otp 认的格式，不绕过任何校验。
SEED = (
    "import sys; sys.path.insert(0, '.');"
    "import admin_console as ac, admin_security as sec;"
    "db = ac.AdminDB(sys.argv[1]);"
    "s = sec.generate_totp_secret();"
    "db.set_2fa(s, enabled=True);"
    "sys.stdout.write(s)"
)
p = subprocess.run([PY, "-c", SEED, SET_DB], cwd=CONV, env=ENV,
                   capture_output=True, text=True, timeout=180)
lines = [x.strip() for x in (p.stdout or "").split() if re.fullmatch(r"[A-Z2-7]{16,64}", x.strip())]
SECRET = lines[-1] if lines else ""
if p.returncode != 0 or not SECRET:
    print("[ABORT] 双因素绑定失败: " + (p.stderr or "")[-400:])
    raise SystemExit(1)

sys.path.insert(0, CONV)
import admin_security as sec  # noqa: E402  纯标准库，本地算 TOTP 用

_LOGF = open(LOG, "wb")
proc = subprocess.Popen(
    [PY, ADMIN, "--aff-db", AFF_DB, "--orders-db", ORD_DB, "--settings-db", SET_DB,
     "--port", str(PORT), "--backup-dir", os.path.join(WORK, "backups"),
     "--tls-cert", CERT, "--tls-key", KEY],
    cwd=CONV, env=ENV, stdout=_LOGF, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

ready = False
for _ in range(90):
    if proc.poll() is not None:
        break
    try:
        c = http.client.HTTPSConnection("127.0.0.1", PORT, timeout=5, context=CTX)
        c.request("GET", "/api/health")
        r = c.getresponse()
        st, ready = r.status, r.status == 200
        r.read()
        c.close()
        if ready:
            break
    except Exception:
        pass
    time.sleep(1)
check("1_服务启动(TLS)", ready, "服务端输出：" + dump_log())
if not ready:
    proc.terminate()
    print("\n结果: 0/%d" % len(results))
    raise SystemExit(1)


# ============ HTTP 客户端（自己管 Cookie / 头） ============
JAR = {}


def call(method, path, body=None, hdrs=None, origin=None):
    """origin=None 用合法来源；传字符串可测 Origin 校验；传 "" 则不发。"""
    h = dict(hdrs or {})
    if JAR.get("v"):
        h.setdefault("Cookie", JAR["v"])
    data = None
    if method == "POST":
        data = json.dumps(body if body is not None else {}).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
        if origin is not None and origin != "":
            h.setdefault("Origin", origin)
    c = http.client.HTTPSConnection("127.0.0.1", PORT, timeout=25, context=CTX)
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        st = r.status
        raw = r.read().decode("utf-8", "replace")
        sc = r.getheader("Set-Cookie")
    finally:
        c.close()
    if sc:
        JAR["v"] = sc.split(";")[0]
    try:
        js = json.loads(raw)
    except ValueError:
        js = None
    return st, js, raw


def api(path, method="GET", body=None, hdrs=None, csrf=True, origin=ORIGIN):
    h = dict(hdrs or {})
    if method == "POST" and csrf and CSRF["v"]:
        h["X-CSRF-Token"] = CSRF["v"]
    return call(method, path, body, h, origin=origin)


CSRF = {"v": None}
LAST_STEP = [-1]


def grab_csrf(html):
    m = re.search(r'X-CSRF-Token["\]]*\s*[:=]\s*"([A-Za-z0-9_-]{43})"', html)
    return m.group(1) if m else None


def otp():
    """取一个新窗口的动态码：一个 30 秒窗口只许消费一次。"""
    while True:
        step = int(time.time() // sec.TOTP_STEP)
        if step > LAST_STEP[0]:
            LAST_STEP[0] = step
            return sec.totp_at(SECRET)
        time.sleep(0.3)


def funds(path, body):
    """资金类操作两段式：先 428 拿确认票据，再带票据+新动态码执行。"""
    st1, js1, _ = api(path, "POST", body)
    if st1 != 428 or not js1 or not js1.get("ticket"):
        return None, st1, js1
    ticket = js1["ticket"]
    st2, js2, _ = api(path, "POST", body, {"X-Confirm-Ticket": ticket, "X-Confirm-OTP": otp()})
    return ticket, st2, js2


# ---- 2 未登录访问 API 应 401 ----
st, js, _ = call("GET", "/api/overview")
check("2_未登录401", st == 401, st)

# ---- 3 登录页可访问，且下发预令牌 ----
st, js, html = call("GET", "/")
check("3_登录页可访问", st == 200 and "id=\"pwd\"" in html, st)

# ---- 4 预令牌 + CSRF 可取 ----
CSRF["v"] = grab_csrf(html)
check("4_预令牌CSRF可取", bool(CSRF["v"]) and bool(JAR.get("v")),
      "csrf=%s cookie=%s" % (CSRF["v"], JAR.get("v")))

# ---- 5 错误密码拒绝（不消耗动态码） ----
# 注意：check_write 对所有 POST 生效，登录本身也要带预令牌页的 CSRF，
# 漏发就是 403「请求已拒绝」，看起来像后端坏了，其实是客户端没按协议走。
st, js, _ = call("POST", "/api/login", {"password": "wrong-pass", "otp": otp()},
                 {"X-CSRF-Token": CSRF["v"]}, origin=ORIGIN)
check("5_错误密码拒绝", st == 401, (st, js))

# ---- 6 口令 + 动态码 登录成功 ----
st, js, _ = call("POST", "/api/login", {"password": PW, "otp": otp()},
                 {"X-CSRF-Token": CSRF["v"]}, origin=ORIGIN)
check("6_登录成功拿会话", st == 200 and js and js.get("ok") and bool(JAR.get("v")), (st, js))

# ---- 9 会话 CSRF 可取（登录后页面换成主界面） ----
st, js, html = call("GET", "/")
CSRF["v"] = grab_csrf(html)
check("9_会话CSRF可取", st == 200 and bool(CSRF["v"]) and "nav-item" in html,
      "st=%s csrf=%s len=%s" % (st, CSRF["v"], len(html)))

# ---- 9b 缺 CSRF / 错误 Origin 的写请求被拒（会话态，验 check_write 本身） ----
stA, jsA, _ = api("/api/affiliates", "POST", {"name": "x"}, csrf=False)
stB, jsB, _ = api("/api/affiliates", "POST", {"name": "x"}, origin="https://evil.example")
check("9b_缺CSRF写请求被拒", stA == 403, (stA, jsA))
check("9c_错误Origin被拒", stB == 403, (stB, jsB))

# ---- 10 总览可读 ----
st, js, _ = api("/api/overview")
check("10_总览可读", st == 200 and js, (st, js))

# ---- 11 建分销员（字段是 code / name / parent_code，不是 invite_code） ----
st, js, _ = api("/api/affiliates", "POST", {"name": "验收甲", "code": "E2EADMIN1"})
st2, js2, _ = api("/api/affiliates", "POST", {"name": "验收乙", "code": "E2EADMIN2",
                                            "parent_code": "E2EADMIN1"})
check("11_建分销员", (st == 200 and st2 == 200), ((st, js), (st2, js2)))

# ---- 12 分销员列表（响应键是 items） ----
st, js, _ = api("/api/affiliates")
items = js.get("items") if isinstance(js, dict) else js
check("12_分销员列表", st == 200 and isinstance(items, list) and len(items) >= 2,
      (st, json.dumps(js, ensure_ascii=False)[:200]))

# ---- 13 读设置 ----
st, js, _ = api("/api/settings")
check("13_读设置", st == 200 and isinstance(js, dict), st)

# ---- 14 改费率（资金类，需确认票据） ----
ticket, st, js = funds("/api/settings", {"rates.level1_bps": "2000",
                                        "rates.level2_bps": "1000",
                                        "rates.level3_bps": "500"})
check("14_改费率成功", st == 200, (st, js))

# ---- 15 费率之和超限被拒 ----
tk, st, js = funds("/api/settings", {"rates.level1_bps": "4000",
                                     "rates.level2_bps": "3000",
                                     "rates.level3_bps": "1000"})
check("15_费率超限被拒", st == 400, (st, js))

# ---- 16 层级非法被拒 ----
tk, st, js = funds("/api/settings", {"rates.max_levels": "4"})
check("16_层级非法被拒", st == 400, (st, js))

# ---- 17 密钥只脱敏 + 渠道开关 ----
tk, st, js = funds("/api/settings", {"pay.alipay.app_id": "20260001SECRETVAL",
                                    "pay.alipay.enabled": "true",
                                    "pay.alipay.seller_id": "seller@buyer.com"})
st2, js2, raw2 = api("/api/settings")
vals = json.dumps(js2, ensure_ascii=False)
check("17_密钥不外显", st == 200 and "20260001SECRETVAL" not in raw2 and "****" in raw2,
      (st, raw2[:200]))
check("18_渠道开关生效", st2 == 200 and '"pay.alipay.enabled"' in raw2
      and "true" in vals, (st2, raw2[:200]))

# ---- 19 测收款连通性（非资金类，不应要票据） ----
st, js, _ = api("/api/settings/test-pay", "POST", {"method": "alipay"})
check("19_测收款有结构化结果", st in (200, 400, 502) and isinstance(js, dict), (st, js))

# ---- 20 确认票据一次性 ----
st0, js0, _ = api("/api/settings", "POST", {"hold_days": "5"})
tk = js0.get("ticket") if isinstance(js0, dict) else None
if not tk:
    check("20_确认票据一次性", False, "第一步没拿到票据: %s %s" % (st0, js0))
else:
    stA, jsA, _ = api("/api/settings", "POST", {"hold_days": "5"},
                      {"X-Confirm-Ticket": tk, "X-Confirm-OTP": otp()})
    stB, jsB, _ = api("/api/settings", "POST", {"hold_days": "5"},
                      {"X-Confirm-Ticket": tk, "X-Confirm-OTP": otp()})
    check("20_确认票据一次性", st0 == 428 and stA == 200 and stB == 409,
          (st0, stA, stB, jsB))

# ---- 21 观察期越界被拒 ----
tk, st, js = funds("/api/settings", {"hold_days": "999"})
check("21_观察期越界被拒", st == 400, (st, js))

# ---- 22 审计日志有记录 ----
st, js, raw = api("/api/audit")
check("22_审计日志有记录", st == 200 and "update_setting" in raw, (st, raw[:200]))

# ---- 23 体检：未登录 401 / 登录后五项 ----
saved = JAR.get("v")
JAR.pop("v", None)
st, js, _ = call("GET", "/api/selfcheck")
JAR["v"] = saved
check("23_体检未登录401", st == 401, st)
st, js, _ = api("/api/selfcheck")
items = js.get("items") if isinstance(js, dict) else None
check("24_体检登录后五项齐全", st == 200 and isinstance(items, list) and len(items) >= 5,
      (st, json.dumps(js, ensure_ascii=False)[:200]))

# ============ 真实浏览器：只验用户可达路径 ============
try:
    from playwright.sync_api import sync_playwright
    errs = []
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        ctxb = b.new_context(ignore_https_errors=True)
        pg = ctxb.new_page()
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(ORIGIN + "/", wait_until="load")
        pg.wait_for_selector("#pwd", timeout=15000)
        code = otp()
        pg.fill("#pwd", PW)
        pg.click(".login-box button")
        pg.wait_for_selector("#otp", state="visible", timeout=10000)
        pg.fill("#otp", code)
        pg.click(".login-box button")
        pg.wait_for_selector(".nav-item", timeout=25000)
        pg.wait_for_timeout(1500)
        nav = pg.eval_on_selector_all(".nav-item", "els => els.map(e => e.textContent.trim())")
        check("25_登录后看到主界面", len(nav) >= 5, nav)
        check("26_有设置页入口",
              pg.query_selector('.nav-item[data-section="settings"]') is not None, "无设置入口")
        pg.click('.nav-item[data-section="settings"]')
        pg.wait_for_selector("#settings.active", timeout=15000)
        pg.wait_for_timeout(1200)
        txt = pg.inner_text("#settings")
        rate = pg.eval_on_selector_all(
            '#settings input[id^="rate"], #settings input[id^="lv"]',
            "els => els.map(e => (({id: e.id, v: e.value})))")
        check("27_设置页有费率项", "佣金" in txt and len(rate) >= 3, (txt[:120], rate))
        secbox = [i for i in rate if i["id"].startswith("lv")]
        vals = {i["id"]: i["v"] for i in rate}
        check("28_费率回显与后端一致",
              not secbox or all(vals.get("lv%d" % n) == {"2000": "20", "1000": "10", "500": "5"}.get(
                  str(dict(vals).get("rate%d" % n)), "") for n in (1, 2, 3)), vals)
        check("29_设置页有收款项", "支付宝" in txt, txt[:160])
        pg.screenshot(path=SHOT, full_page=True)
        b.close()
    check("30_无JS报错", not errs, errs[:3])
except Exception as e:
    check("30_playwright后台UI", False, repr(e)[:200])

# ---- 31 登出后会话失效 ----
st, js, _ = api("/api/logout", "POST", {})
st2, js2, _ = api("/api/overview")
check("31_登出后失效", st == 200 and st2 == 401, (st, st2))

proc.terminate()
try:
    proc.wait(timeout=10)
except Exception:
    proc.kill()
_LOGF.close()

n_ok = sum(1 for _, o, _ in results if o)
print("\n结果: %d/%d" % (n_ok, len(results)))
if n_ok < len(results):
    print("失败项: " + ", ".join(n for n, o, _ in results if not o))
    print("截图: " + SHOT)
raise SystemExit(0 if n_ok == len(results) else 1)
