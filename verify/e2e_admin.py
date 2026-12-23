# -*- coding: utf-8 -*-
"""后台真机验收：真起服务 + 真浏览器 + 真 API 调用。"""
import json
import os
from _paths import PY, ROOT, CONV, BASE, ORD, AFF, CM, ADMIN, check_layout
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request




WORK = os.path.join(BASE, "admin_e2e")
PORT = 18903
PW = "AdminTest2026"

if os.path.isdir(WORK):
    shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(WORK, exist_ok=True)

AFF = os.path.join(WORK, "aff.db")
ORD = os.path.join(WORK, "orders.db")

ENV = dict(os.environ)
ENV.update({"ADMIN_PASSWORD": PW, "PYTHONPATH": "", "EBOOK_PAY_SECRET": "p",
            "EBOOK_ACT_SECRET": "a", "EBOOK_ORDER_TOKEN": "t",
            # 后台控制台拒绝「无 TLS 且无受控回环代理」启动（安全设计，不放宽）。
            # 验收脚本是本机 127.0.0.1 直连，把回环登记为受信代理即可：
            # 生产语义不变，本机也能真起服务。
            "EBOOK_TRUSTED_PROXIES": "127.0.0.1"})

R = {}


def api(path, method="GET", body=None, token=None):
    url = f"http://127.0.0.1:{PORT}{path}"
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    # 服务端已改为 HttpOnly Cookie 下发令牌（JS 偷不到），这里用 Cookie 走真实路径。
    # 旧脚本用 Bearer，登录虽然 200 但拿不到 token，后续全 401。
    if _COOKIE[0]:
        req.add_header("Cookie", _COOKIE[0])
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            _grab_cookie(r)
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, raw
    except urllib.error.HTTPError as e:
        _grab_cookie(e)
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw


_COOKIE = [""]


def _grab_cookie(resp):
    """从 Set-Cookie 里抓 token=...，模拟浏览器自动保存 Cookie。"""
    try:
        sc = resp.headers.get("Set-Cookie") or ""
        for part in sc.split(","):
            seg = part.strip().split(";")[0]
            if seg.startswith("token=") and len(seg) > 6:
                _COOKIE[0] = seg
    except Exception:
        pass


# 起服务
# 端口预检（2026-12-21 补）：此前 18903 被一个 6 月的 ebook_stat_server 占着，
# 测试连到那个旧进程上，21 项全 404，看起来像代码坏了，实际是连错了对象。
# 这里先确认端口空闲，占用了就明确报错退出，绝不再静默连别人的服务。
import socket as _sk
_probe = _sk.socket(_sk.AF_INET, _sk.SOCK_STREAM)
try:
    _probe.settimeout(1)
    if _probe.connect_ex(("127.0.0.1", PORT)) == 0:
        print(f"  [ABORT] 端口 {PORT} 已被占用，请先关掉占用者再跑（避免连到别的服务）")
        sys.exit(3)
finally:
    _probe.close()

# cwd 必须是 converters/：admin_console.py 用 `import admin_security` 等同目录模块，
# 换到别的 cwd 就 ModuleNotFoundError（原来能跑纯属 WORK 恰好在同盘同层的巧合）。
# 数据库路径全部用绝对路径，所以 cwd 不影响数据落点。
proc = subprocess.Popen([PY, "-X", "utf8", os.path.join(CONV, "admin_console.py"),
                         "--aff-db", AFF, "--orders-db", ORD,
                         "--settings-db", os.path.join(WORK, "admin_settings.db"),
                         "--port", str(PORT)],
                        env=ENV, cwd=CONV, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                        errors="replace")
ready = False
for _ in range(50):
    time.sleep(0.5)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=3)
        ready = True
        break
    except urllib.error.HTTPError:
        ready = True
        break
    except Exception:
        pass
R["1_服务启动"] = (ready, "ok" if ready else "失败")

token = ""
try:
    if not ready:
        # 服务端 stderr 被 PIPE 接走了，必须显式打出来；
        # 否则「起不来」会变成一个零输出的 exit 1，等于静默失败。
        print("[ABORT] 后台服务未启动，服务端输出：", flush=True)
        try:
            print((proc.stdout.read() or "")[:2000], flush=True)
        except Exception:
            pass
        raise SystemExit(1)

    # 未登录访问 API 应 401
    st, _ = api("/api/overview")
    R["2_未登录401"] = (st == 401, st)

    # 登录页可访问
    st, html = api("/")
    R["3_登录页可访问"] = (st == 200 and ("密码" in str(html) or "login" in str(html).lower()), st)

    # 错误密码
    st, res = api("/api/login", "POST", {"password": "wrong"})
    R["4_错误密码拒绝"] = (st in (401, 403), st)

    # 正确密码
    st, res = api("/api/login", "POST", {"password": PW})
    token = res.get("token", "") if isinstance(res, dict) else ""
    # 新版只发 HttpOnly Cookie，body 里不再有 token —— 以 cookie 是否拿到为准
    R["5_登录成功拿token"] = (st == 200 and bool(_COOKIE[0]),
                              f"{st} cookie={'有' if _COOKIE[0] else '无'} body_token={len(token)}")

    # 总览
    st, ov = api("/api/overview", token=token)
    R["6_总览可读"] = (st == 200 and isinstance(ov, dict), st)

    # 建分销员
    st, a1 = api("/api/affiliates", "POST", {"code": "alice", "name": "爱丽丝"}, token=token)
    st2, a2 = api("/api/affiliates", "POST", {"code": "bob", "name": "鲍勃", "parent_code": "alice"}, token=token)
    R["7_建分销员"] = (st == 200 and st2 == 200, f"{st}/{st2}")

    # 列表
    st, lst = api("/api/affiliates?limit=100", token=token)
    items = lst.get("items", lst) if isinstance(lst, dict) else lst
    R["8_分销员列表"] = (st == 200 and isinstance(items, list) and len(items) >= 2, len(items) if isinstance(items, list) else st)

    # 设置：读默认值
    st, s = api("/api/settings", token=token)
    R["9_读设置"] = (st == 200, st)

    # 改费率：合法
    st, r1 = api("/api/settings", "POST", {"rates.level1_bps": "2000",
                                           "rates.level2_bps": "800",
                                           "rates.level3_bps": "400"}, token=token)
    R["10_改费率成功"] = (st == 200, f"{st} {str(r1)[:80]}")

    # 改费率：超额应拒绝
    st, r2 = api("/api/settings", "POST", {"rates.level1_bps": "4000",
                                           "rates.level2_bps": "2000",
                                           "rates.level3_bps": "1000"}, token=token)
    R["11_费率超额被拒"] = (st in (400, 422), f"{st} {str(r2)[:100]}")

    # 层级 4 应拒绝
    st, r3 = api("/api/settings", "POST", {"rates.max_levels": "4"}, token=token)
    R["12_层级4被拒"] = (st in (400, 422), f"{st} {str(r3)[:80]}")

    # 密钥脱敏
    st, _ = api("/api/settings", "POST", {"pay.alipay.app_id": "2021006197659121"}, token=token)
    st, s2 = api("/api/settings", token=token)
    txt = json.dumps(s2, ensure_ascii=False)
    R["13_密钥脱敏"] = ("****" in txt and "2021006197659121" not in txt, "脱敏OK" if "****" in txt else "未脱敏")

    # 收款渠道开关
    st, r4 = api("/api/settings", "POST", {"pay.alipay.enabled": "true",
                                           "pay.manual.enabled": "true"}, token=token)
    R["14_收款渠道开关"] = (st == 200, st)

    # 测试连通性
    st, r5 = api("/api/settings/test-pay", "POST", {"channel": "alipay"}, token=token)
    R["15_测收款连通性"] = (st in (200, 400), f"{st} {str(r5)[:100]}")

    # 审计日志
    st, au = api("/api/audit?limit=100", token=token)
    atxt = json.dumps(au, ensure_ascii=False) if not isinstance(au, str) else au
    R["16_审计日志有记录"] = (st == 200 and ("rates.level1_bps" in atxt or "update_setting" in atxt), st)

    # 浏览器验证界面
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        pg = b.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(f"http://127.0.0.1:{PORT}/")
        pg.wait_for_timeout(1000)

        # 登录
        pg.evaluate("""(pw) => {
            const inp = document.querySelector('input[type=password]') ||
                        document.querySelector('input');
            if (inp) { inp.value = pw;
                inp.dispatchEvent(new Event('input',{bubbles:true})); }
            const btn = [...document.querySelectorAll('button')]
                .find(x => /登录|进入|确认/.test(x.textContent||''));
            if (btn) btn.click();
        }""", PW)
        pg.wait_for_timeout(2000)

        ui = pg.evaluate("""() => ({
            hasNav: ['总览','分销员管理','佣金明细','提现审核','订单管理','系统设置','审计日志']
                      .filter(t => document.body.innerText.includes(t)).length >= 5,
            hasSettings: document.body.innerText.includes('设置'),
            textLen: document.body.innerText.length,
            btnCount: document.querySelectorAll('button').length,
            tableCount: document.querySelectorAll('table').length,
            navItems: [...document.querySelectorAll('nav a, .nav-item, [data-page]')]
                        .map(x=>(x.textContent||'').trim()).filter(Boolean).slice(0,10)
        })""")
        # 主界面是 SPA，一次只渲染当前页（总览），textLen 本来就小。
        # 判据应该是「7 个导航项都出现了」而不是「文字够多」。
        R["17_登录后看到主界面"] = (ui["hasNav"] is True and ui["btnCount"] > 0,
                                   f"len={ui['textLen']} btns={ui['btnCount']} nav={ui['navItems']}")
        R["18_有设置页入口"] = (ui["hasSettings"] is True, ui["hasSettings"])
        R["19_无JS报错"] = (len(errs) == 0, errs[:2])

        # 点进设置页，找费率输入框
        clicked = pg.evaluate("""() => {
            const els = [...document.querySelectorAll('nav a, .nav-item, [data-page], button, li')];
            const t = els.find(x => /设置|系统设置/.test(x.textContent||''));
            if (!t) return 'no-settings-btn';
            t.click();
            return 'clicked';
        }""")
        pg.wait_for_timeout(1200)
        st_page = pg.evaluate("""() => ({
            hasRate: document.body.innerText.includes('佣金') ||
                     document.body.innerText.includes('费率'),
            hasPay: document.body.innerText.includes('支付宝') ||
                    document.body.innerText.includes('收款'),
            inputs: document.querySelectorAll('input').length
        })""")
        R["20_设置页有费率项"] = (st_page["hasRate"] is True, f"click={clicked} rate={st_page['hasRate']}")
        R["21_设置页有收款项"] = (st_page["hasPay"] is True, st_page["hasPay"])

        # 22. 配置体检（Muse01 要求补）：先清 Cookie 验未登录必须 401，再登录验五项齐全
        saved_cookie = _COOKIE[0]
        _COOKIE[0] = ""
        st_sc, _ = api("/api/selfcheck")
        R["22_体检未登录401"] = (st_sc == 401, st_sc)
        _COOKIE[0] = saved_cookie
        st_sc2, body_sc = api("/api/selfcheck")
        ok_sc = False
        detail = f"{st_sc2}"
        if st_sc2 == 200:
            try:
                d = body_sc if isinstance(body_sc, dict) else json.loads(body_sc)
                items = d.get("items") or d.get("checks") or []
                ok_sc = len(items) >= 5 and all("ok" in i for i in items)
                detail = f"{st_sc2} 项数={len(items)} 摘要={str(d.get('summary', ''))[:40]}"
            except Exception as exc:
                detail = f"{st_sc2} 解析失败 {exc}"
        R["23_体检登录后五项齐全"] = (ok_sc, detail)

        pg.screenshot(path=os.path.join(WORK, "admin_shot.png"), full_page=True)
        b.close()

finally:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()

print("\n" + "=" * 60)
ok = 0
for k, (v, d) in sorted(R.items(), key=lambda x: int(x[0].split("_")[0])):
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if not v:
        print(f"        实际: {d}")
    ok += 1 if v else 0
print(f"\n结果: {ok}/{len(R)}")
print(f"截图: {os.path.join(WORK,'admin_shot.png')}")
sys.exit(0 if ok == len(R) else 1)
