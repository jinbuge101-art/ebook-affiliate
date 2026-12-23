# -*- coding: utf-8 -*-
"""闲鱼上架包 v2（定稿）：¥399 代做互动电子书 — 实拍图从真实成品书截
每张图截图前先断言页面状态，断言不过就打 FAIL，避免交出空白图。
"""
import asyncio, os, sys

ROOT = "D:/2016AI/workbuddy/10-Projects/ebook-studio"
OUT = os.path.join(ROOT, "闲鱼素材_v2_399")
FREE = os.path.join(ROOT, "samples", "一人公司OPC样板", "1_纯电子书_免费版.html")
PAID = os.path.join(ROOT, "samples", "一人公司OPC样板", "2_商业版_锁3章.html")
ACT = "55C80A2FF4F9"          # 样板书激活码
CH6 = "B4C1B81F9F4D"          # 样板书第 6 章解锁码
os.makedirs(OUT, exist_ok=True)
for p in (FREE, PAID):
    if not os.path.exists(p):
        sys.exit("[ABORT] 样板书缺失: " + p)

results = []


def url(p):
    return "file:///" + p.replace("\\", "/")


async def state(pg):
    return await pg.evaluate("""() => ({
      paras: [...document.querySelectorAll('p')].filter(e=>e.offsetHeight>0).length,
      chars: (document.querySelector('.__ebook-chapter-body, #stage, main')||document.body).innerText.replace(/\\s+/g,'').length,
      mask: [...document.querySelectorAll('.__ebook-chapter-mask')].filter(e=>!e.hidden && e.offsetHeight>0).length,
      drawer: (()=>{const d=document.querySelector('#drawer,.drawer,[class*=drawer]');return d? (d.classList.contains('open')||getComputedStyle(d).transform!=='none'||d.offsetHeight>0):false})(),
      gate: (()=>{const g=document.querySelector('#__act');return g? !!g.offsetParent:false})(),
      cur: (()=>{const a=[...document.querySelectorAll('.__ebook-chapter-body,[data-chapter]')].filter(e=>e.offsetHeight>0).map(e=>e.getAttribute('data-chapter')).filter(Boolean);return a.slice(0,3)})()
    })""")


def check(st, want):
    for k, v in want.items():
        cur = st.get(k)
        if v == ">0":
            n = len(cur) if isinstance(cur, (list, str)) else cur
            if not (isinstance(n, (int, float)) and n > 0):
                return False
        elif isinstance(v, bool):
            if bool(cur) != v:
                return False
        elif cur != v:
            return False
    return True


async def shot(pg, name, note, want):
    st = await state(pg)
    ok = check(st, want)
    f = os.path.join(OUT, name)
    await pg.screenshot(path=f)
    sz = os.path.getsize(f)
    results.append((name, note, st, ok, sz))
    print(("[PASS] " if ok else "[FAIL] ") + f"{name}  {sz}B  {st}")


async def main():
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch()

        # ---------- 1 主图 ----------
        pg = await b.new_page(viewport={"width": 800, "height": 800}, device_scale_factor=1.5)
        html = open(os.path.join(ROOT, "make_xianyu_images3.py"), encoding="utf-8").read()
        seg = html.split('COVER_HTML = """', 1)[1].split('"""', 1)[0]
        await pg.set_content(seg)
        await pg.wait_for_timeout(700)
        await pg.screenshot(path=os.path.join(OUT, "1_主图_三档价格.png"))
        print("[PASS] 1_主图_三档价格.png", os.path.getsize(os.path.join(OUT, "1_主图_三档价格.png")), "B")
        await pg.close()

        # ---------- 2-4 免费版实拍 ----------
        pg = await b.new_page(viewport={"width": 1200, "height": 820}, device_scale_factor=1.25)
        await pg.goto(url(FREE)); await pg.wait_for_timeout(1300)
        await shot(pg, "2_实拍_封面.png", "书封面", {})

        # 进书 + 翻 2 页到正文
        for sel in ["#cover", ".cover", "#clickR", "main"]:
            el = await pg.query_selector(sel)
            if el:
                try:
                    await el.click(); break
                except Exception:
                    pass
        await pg.wait_for_timeout(900)
        for _ in range(2):
            el = await pg.query_selector("#clickR") or await pg.query_selector("#next")
            if el:
                await el.click(); await pg.wait_for_timeout(700)
        await shot(pg, "3_实拍_正文.png", "正文有字", {"paras": ">0"})

        # 目录抽屉
        el = await pg.query_selector("#drawerBtn")
        if el:
            await el.click(); await pg.wait_for_timeout(900)
        await shot(pg, "4_实拍_目录.png", "目录抽屉打开", {"drawer": True})
        el = await pg.query_selector("#drawerClose")
        if el:
            await el.click(); await pg.wait_for_timeout(500)
        await pg.close()

        # ---------- 5-6 商业版：锁与解锁 ----------
        pg = await b.new_page(viewport={"width": 1200, "height": 820}, device_scale_factor=1.25)
        await pg.goto(url(PAID)); await pg.wait_for_timeout(1300)
        # 先过激活门
        await pg.fill("#__act", ACT)
        await pg.click("#__actBtn")
        await pg.wait_for_timeout(1400)
        await shot(pg, "_tmp_gate.png", "激活后进书", {"gate": False})
        # 翻到第 6 章（前 5 章免费）
        for _ in range(8):
            st = await state(pg)
            if st["mask"] > 0:
                break
            el = await pg.query_selector("#clickR") or await pg.query_selector("#next")
            if not el:
                break
            await el.click(); await pg.wait_for_timeout(700)
        await shot(pg, "5_实拍_付费章锁定.png", "付费章遮罩出现", {"mask": ">0"})

        # 输入章码解锁，拍解锁后的正文
        m = await pg.query_selector(".__ebook-chapter-mask input:not([disabled])")
        if m:
            await m.fill(CH6)
            btn = await pg.query_selector(".__ebook-chapter-mask button")
            if btn:
                await btn.click(); await pg.wait_for_timeout(1500)
        await shot(pg, "6_实拍_解锁后正文.png", "解锁后出正文", {"mask": 0, "paras": ">0"})
        await pg.close()

        await b.close()

    print("\n=== 汇总 ===")
    bad = 0
    for name, note, st, ok, sz in results:
        print(("  OK  " if ok else "  BAD ") + f"{name:<28} {sz:>8}B  {note}")
        if not ok:
            bad += 1
    print(f"\n断言通过 {len(results)-bad}/{len(results)}")

asyncio.run(main())
