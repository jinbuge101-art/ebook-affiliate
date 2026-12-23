# -*- coding: utf-8 -*-
"""真切割验收：锁定章节正文必须从 HTML 里彻底消失，且阅读器仍能正常工作。

为什么单独写这条：
项目里「锁定章节」长期只是 CSS 遮罩 —— 正文以明文躺在 DATA 里，Ctrl+U 就能拿走。
更糟的是，按 DOM 的 h1/h2 切割会切掉 UI 面板（drawerClose/dlist），整页 JS 崩。
这两件事都只能靠真浏览器 + 真搜索正文来验证，静态检查看不出来。
"""
import os
import re
import subprocess
import sys

from _paths import PY, CM, BASE, check_layout

check_layout()

SECRET = "drv-cut-test-2026"
BOOK = "切割验收书"
OUT = os.path.join(BASE, "drmcut_book.html")
SRC = os.path.join(BASE, "drmcut_src.md")

R = {}


def run(*args):
    return subprocess.run([PY, "-X", "utf8", *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


# 造一本两章的书：第 1 章免费，第 2 章付费，正文里放唯一标记
with open(SRC, "w", encoding="utf-8") as f:
    f.write("# 第一章 公开\n\n公开正文 FREE-MARK-001。\n\n"
            "# 第二章 付费\n\n付费正文 SECRET-MARK-002 不得泄漏。\n")

r = run(os.path.join(os.path.dirname(CM), "..", "md2ebook.py"), SRC,
        "--title", BOOK, "--author", "验收", "--out", OUT)
R["1_出书成功"] = (os.path.isfile(OUT), (r.stdout or r.stderr).strip()[-120:])
if not os.path.isfile(OUT):
    print("出书失败，终止")
    for k, (v, d) in sorted(R.items()):
        print(("PASS" if v else "FAIL"), k, d)
    sys.exit(1)

# 真切割打包
r = run(CM, OUT, "--buyer", "u_cut", "--book", BOOK, "--secret", SECRET,
        "--lock-chapters", "2", "--drm-cut",
        "--out", os.path.join(BASE, "drmcut_locked.html"))
LOCKED = os.path.join(BASE, "drmcut_locked.html")
R["2_真切割打包成功"] = (os.path.isfile(LOCKED), (r.stdout or r.stderr).strip()[-150:])

html = open(LOCKED, encoding="utf-8").read() if os.path.isfile(LOCKED) else ""

# 核心断言：付费正文一个字都不能剩
R["3_付费正文零泄漏"] = (html.count("SECRET-MARK-002") == 0,
                         f"出现 {html.count('SECRET-MARK-002')} 次")
# 免费正文必须保留
R["4_免费正文保留"] = (html.count("FREE-MARK-001") >= 1,
                       f"出现 {html.count('FREE-MARK-001')} 次")
# 密文标志必须在
R["5_有加密占位"] = ("__ebook-locked" in html, "__ebook-locked" in html)
R["6_HAS_CIPHER为真"] = ("var __HAS_CIPHER = true" in html,
                         "var __HAS_CIPHER = true" in html)

# UI 元素不能被切掉（这是按 DOM 切的老 bug）
for eid in ("drawerBtn", "mask", "drawerClose", "dlist"):
    R[f"7_UI保留_{eid}"] = (f'id="{eid}"' in html, html.count(f'id="{eid}"'))

# DATA 结构完好
m = re.search(r"const\s+DATA\s*=\s*(\{.*?\})\s*;", html, re.S)
ok_data = False
detail = "无 DATA"
if m:
    import json
    try:
        d = json.loads(m.group(1))
        chs = d.get("chapters") or []
        ok_data = len(chs) >= 2 and d.get("total") == 2
        detail = f"章数={len(chs)} total={d.get('total')}"
    except Exception as exc:
        detail = f"解析失败 {exc}"
R["8_DATA结构完好"] = (ok_data, detail)

# 真浏览器：无 JS 报错 + 免费章可读 + 付费章被锁
try:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        pg = b.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto("file:///" + LOCKED.replace("\\", "/"))
        pg.wait_for_timeout(1500)

        R["9_无JS报错"] = (len(errs) == 0, errs[:2])

        # 过激活门
        import hashlib, hmac
        act = hmac.new(SECRET.encode(), f"u_cut|{BOOK}".encode(),
                       hashlib.sha256).hexdigest()[:12].upper()
        pg.evaluate("""(c) => {
            const i = document.getElementById('__act');
            i.value = c;
            i.dispatchEvent(new Event('input', {bubbles: true}));
            const bt = document.getElementById('__actBtn');
            bt.disabled = false;
            bt.click();
        }""", act)
        pg.wait_for_timeout(1500)
        gate = pg.evaluate("""() => {
            const g = document.getElementById('__gate');
            return g ? getComputedStyle(g).display : 'gone';
        }""")
        R["10_激活门打开"] = (gate == "none", gate)

        # 点开书
        pg.evaluate("""() => {
            const o = document.querySelector('.open');
            if (o) { o.click(); o.dispatchEvent(new MouseEvent('click', {bubbles: true})); }
        }""")
        pg.wait_for_timeout(1500)
        body = pg.evaluate("() => document.body.innerText")

        R["11_免费章可读"] = ("FREE-MARK-001" in body, "FREE-MARK-001" in body)

        # 章节是逐页渲染的，首屏只有第 1 章，被锁的第 2 章还没进 DOM。
        # 必须翻到被锁那章再断言，否则永远查不到锁定提示（假失败）。
        for _ in range(3):
            pg.evaluate("""() => {
                const b = document.querySelector('.pnext, #next, .next');
                if (b) { b.click(); }
            }""")
            pg.wait_for_timeout(600)
        body = pg.evaluate("() => document.body.innerText")
        masks = pg.evaluate(
            "() => document.querySelectorAll('.__ebook-chapter-mask').length"
        )

        R["12_付费章被锁"] = (
            ("尚未解锁" in body) or ("付费内容" in body) or masks > 0,
            "提示=%s mask=%d" % (("尚未解锁" in body or "付费内容" in body), masks),
        )
        R["13_付费章正文不可见"] = ("SECRET-MARK-002" not in body,
                                   "SECRET-MARK-002" not in body)
        b.close()
except Exception as exc:
    R["9_无JS报错"] = (False, f"playwright 不可用: {exc}")

ok = 0
for k, (v, d) in sorted(R.items(), key=lambda x: int(x[0].split("_")[0])):
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
    if not v:
        print(f"        实际: {d}")
    ok += bool(v)
print(f"\n结果: {ok}/{len(R)}")
sys.exit(0 if ok == len(R) else 1)
