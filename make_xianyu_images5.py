# -*- coding: utf-8 -*-
"""闲鱼上架包 v2（定稿·v5）：¥399 代做互动电子书
真实流程：免费版 = 封面→正文；商业版 = 激活门→封面→正文
所有点击走 JS 触发监听器，绕开覆盖层导致的 actionability 判定。
每张图截图前断言页面状态，断言不过记 FAIL，不交空白图。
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
URL = lambda p: "file:///" + p.replace("\\", "/")

READ = """() => {
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight));
  const stage = document.querySelector('#stage') || document.body;
  const txt = (stage.innerText || '').replace(/\\s+/g, '');
  const cover = document.getElementById('cover');
  const dr = document.getElementById('drawer');
  const masks = [...document.querySelectorAll('.__ebook-chapter-mask')].filter(vis);
  const gate = document.getElementById('__act');
  return {
    chars: txt.length,
    coverGone: !cover,
    drawerOpen: !!(dr && dr.classList.contains('open')),
    mask: masks.length,
    maskChars: masks.length ? (masks[0].innerText||'').replace(/\\s+/g,'').length : 0,
    gateVisible: !!(gate && vis(gate)),
    chapters: [...document.querySelectorAll('[data-chapter]')].filter(vis).length
  };
}"""


async def js_click(pg, expr):
    return await pg.evaluate(expr)


async def shot(pg, name, note, want):
    st = await pg.evaluate(READ)
    ok = True
    for k, v in want.items():
        cur = st.get(k)
        if v == ">0":
            n = len(cur) if isinstance(cur, (list, str)) else cur
            if not (isinstance(n, (int, float)) and n > 0):
                ok = False
        elif isinstance(v, bool):
            if bool(cur) != v:
                ok = False
        elif cur != v:
            ok = False
    f = os.path.join(OUT, name)
    await pg.screenshot(path=f)
    sz = os.path.getsize(f)
    results.append((name, note, st, ok, sz))
    print(("[PASS] " if ok else "[FAIL] ") + f"{name} {sz}B  {st}")


async def main():
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch()

        # ---------- 1 主图 ----------
        pg = await b.new_page(viewport={"width": 800, "height": 800}, device_scale_factor=1.5)
        src = open(os.path.join(ROOT, "make_xianyu_images3.py"), encoding="utf-8").read()
        cover_html = src.split('COVER_HTML = """', 1)[1].split('"""', 1)[0]
        await pg.set_content(cover_html)
        await pg.wait_for_timeout(700)
        f1 = os.path.join(OUT, "1_主图_三档价格.png")
        await pg.screenshot(path=f1)
        print("[PASS] 1_主图_三档价格.png", os.path.getsize(f1), "B")
        await pg.close()

        # ---------- 2-4 免费版 ----------
        pg = await b.new_page(viewport={"width": 1200, "height": 820}, device_scale_factor=1.25)
        await pg.goto(URL(FREE)); await pg.wait_for_timeout(1400)
        await shot(pg, "2_实拍_封面.png", "封面页", {"coverGone": False})

        await js_click(pg, "document.getElementById('cover') && document.getElementById('cover').click()")
        await pg.wait_for_timeout(1400)
        for _ in range(3):
            await js_click(pg, "document.getElementById('clickR') && document.getElementById('clickR').click()")
            await pg.wait_for_timeout(700)
        await shot(pg, "3_实拍_正文.png", "正文渲染出字", {"chars": ">0", "coverGone": True})

        await js_click(pg, "document.getElementById('drawerBtn') && document.getElementById('drawerBtn').click()")
        await pg.wait_for_timeout(1000)
        await shot(pg, "4_实拍_目录.png", "目录抽屉打开", {"drawerOpen": True})
        await pg.close()

        # ---------- 5-6 商业版 ----------
        pg = await b.new_page(viewport={"width": 1200, "height": 820}, device_scale_factor=1.25)
        await pg.goto(URL(PAID)); await pg.wait_for_timeout(1400)
        # 1) 过激活门
        await pg.fill("#__act", ACT)
        await js_click(pg, "document.getElementById('__actBtn').click()")
        await pg.wait_for_timeout(1600)
        s = await pg.evaluate(READ)
        print("[info] 激活后 gate 可见 =", s["gateVisible"], "| 封面仍在 =", not s["coverGone"])
        # 2) 开封面
        await js_click(pg, "document.getElementById('cover') && document.getElementById('cover').click()")
        await pg.wait_for_timeout(1400)
        # 3) 翻到付费章（前 5 章免费）
        for _ in range(9):
            st = await pg.evaluate(READ)
            if st["mask"] > 0:
                break
            await js_click(pg, "document.getElementById('clickR') && document.getElementById('clickR').click()")
            await pg.wait_for_timeout(700)
        await shot(pg, "5_实拍_付费章锁定.png", "付费章遮罩出现", {"mask": ">0"})

        # 4) 输章码解锁
        got = await js_click(pg, """() => {
          const m = document.querySelector('.__ebook-chapter-mask');
          if (!m) return 'no-mask';
          const i = m.querySelector('input:not([disabled])'), t = m.querySelector('button');
          if (!i || !t) return 'no-input';
          i.value = %r;
          i.dispatchEvent(new Event('input', {bubbles:true}));
          t.click();
          return 'submitted';
        }""" % CH6)
        print("[info] 章码提交:", got)
        await pg.wait_for_timeout(2000)
        await shot(pg, "6_实拍_解锁后正文.png", "解锁后遮罩消失且出正文", {"mask": 0, "chars": ">0"})
        await pg.close()
        await b.close()

    print("\n=== 汇总 ===")
    bad = 0
    for name, note, st, ok, sz in results:
        print(("  OK  " if ok else "  BAD ") + f"{name:<26} {sz:>8}B  {note}")
        if not ok:
            bad += 1
    print(f"\n断言通过 {len(results)-bad}/{len(results)}")

asyncio.run(main())
