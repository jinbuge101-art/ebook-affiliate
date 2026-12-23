# -*- coding: utf-8 -*-
"""闲鱼上架包 v2（2026-12-22）：¥399 代做互动电子书
复用 make_xianyu_images.py 的模板风格，改价为三档阶梯，
实拍图从 samples/一人公司OPC样板/ 的**真实成品书**里截，不用假图。
"""
import asyncio, os, sys

ROOT = "D:/2016AI/workbuddy/10-Projects/ebook-studio"
OUT = os.path.join(ROOT, "闲鱼素材_v2_399")
FREE_BOOK = os.path.join(ROOT, "samples", "一人公司OPC样板", "1_纯电子书_免费版.html")
PAID_BOOK = os.path.join(ROOT, "samples", "一人公司OPC样板", "2_商业版_锁3章.html")
os.makedirs(OUT, exist_ok=True)

for p, n in [(FREE_BOOK, "免费版样板书"), (PAID_BOOK, "商业版样板书")]:
    if not os.path.exists(p):
        sys.exit(f"[ABORT] 找不到{n}：{p}")

COVER_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
*{margin:0;padding:0;box-sizing:border-box}
body{width:800px;height:800px;font-family:"Microsoft YaHei",sans-serif;background:linear-gradient(135deg,#1a1a2e,#16213e 60%,#0f3460);color:#fff;display:flex;flex-direction:column;justify-content:center;padding:56px}
.badge{display:inline-block;background:#e94560;color:#fff;font-size:21px;padding:7px 20px;border-radius:20px;margin-bottom:24px;width:fit-content;letter-spacing:2px}
h1{font-size:48px;line-height:1.28;margin-bottom:14px}
h1 em{color:#ffd700;font-style:normal}
.sub{font-size:22px;color:#a8b2d1;margin-bottom:30px}
.src{font-size:19px;color:#cfd8ea;line-height:1.85;margin-bottom:30px}
.src b{color:#ffd700}
.prices{display:flex;gap:16px}
.card{flex:1;background:rgba(255,255,255,.08);border:2px solid rgba(255,255,255,.15);border-radius:16px;padding:20px 14px;text-align:center}
.card.hot{border-color:#ffd700;background:rgba(255,215,0,.13);position:relative}
.card.hot::after{content:"推荐";position:absolute;top:-13px;right:14px;background:#ffd700;color:#1a1a2e;font-size:15px;font-weight:700;padding:3px 12px;border-radius:12px}
.p{font-size:40px;font-weight:700;color:#ffd700;line-height:1}
.card .p small{font-size:19px}
.t{font-size:17px;margin-top:9px;color:#e8ecf4;line-height:1.55}
.foot{margin-top:30px;font-size:17px;color:#7f8cab;text-align:center;line-height:1.7}
</style></head><body>
<div class="badge">一人AI共创 · 出书工作室</div>
<h1>把你已有的内容<br>变成一本<em>能翻能听能卖</em>的书</h1>
<div class="sub">公众号 · 课程录音 · 群聊精华 · 报告 · Word/PDF · Markdown</div>
<div class="src">📱 手机电脑双击即开，一个 HTML 文件，不用装任何东西<br>🔒 每本独立编码 + 章节防盗，别人扒走也读不出正文<br>✍️ <b>只接你原创或已获授权的内容</b>，不代做他人作品</div>
<div class="prices">
<div class="card"><div class="p"><small>¥</small>39</div><div class="t">试做档<br>1 章样书<br>当天出</div></div>
<div class="card hot"><div class="p"><small>¥</small>399</div><div class="t">标准档<br>整本互动电子书<br>≤3万字 当天交付</div></div>
<div class="card"><div class="p"><small>¥</small>899</div><div class="t">精装档<br>+听书+EPUB<br>+3篇推广推文</div></div>
</div>
<div class="foot">先付 39 看样书，不满意全退 · 确认要做再补差价<br>当天 22:00 前交稿 · 含一次免费改版</div>
</body></html>"""


async def main():
    from playwright.async_api import async_playwright
    made = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 800, "height": 800}, device_scale_factor=1.5)

        # 1) 价格主图
        await pg.set_content(COVER_HTML)
        await pg.wait_for_timeout(600)
        f = os.path.join(OUT, "1_主图_三档价格.png")
        await pg.screenshot(path=f); made.append(f)
        print("[1] 主图 OK")

        # 2) 实拍：免费版封面
        await pg.set_viewport_size({"width": 1200, "height": 820})
        await pg.goto("file:///" + FREE_BOOK.replace("\\", "/"))
        await pg.wait_for_timeout(1200)
        f = os.path.join(OUT, "2_实拍_封面.png"); await pg.screenshot(path=f); made.append(f)
        print("[2] 封面 OK")

        # 3) 实拍：点开进正文
        clicked = False
        for sel in ["#cover", ".cover", ".book-cover", "main", "article"]:
            el = await pg.query_selector(sel)
            if el:
                try:
                    await el.click(); clicked = True; break
                except Exception:
                    pass
        if not clicked:
            await pg.mouse.click(600, 400)
        await pg.wait_for_timeout(1400)
        f = os.path.join(OUT, "3_实拍_正文.png"); await pg.screenshot(path=f); made.append(f)
        print("[3] 正文 OK  (clicked=%s)" % clicked)

        # 4) 实拍：目录/抽屉
        for sel in [".toc-btn", "#toc", "[class*=toc]", "button:has-text('目录')"]:
            try:
                el = await pg.query_selector(sel)
                if el:
                    await el.click(); await pg.wait_for_timeout(900)
                    break
            except Exception:
                pass
        f = os.path.join(OUT, "4_实拍_目录.png"); await pg.screenshot(path=f); made.append(f)
        print("[4] 目录 OK")

        # 5) 实拍：商业版付费章被锁的样子（这张最能证明"能防盗"）
        await pg.goto("file:///" + PAID_BOOK.replace("\\", "/"))
        await pg.wait_for_timeout(1200)
        for sel in ["#cover", ".cover", "main", "article"]:
            el = await pg.query_selector(sel)
            if el:
                try:
                    await el.click(); break
                except Exception:
                    pass
        await pg.wait_for_timeout(1000)
        # 翻到锁定章
        for _ in range(6):
            for sel in [".next", "#next", "[class*=next]", "button:has-text(' next')"]:
                el = await pg.query_selector(sel)
                if el:
                    try:
                        await el.click(); break
                    except Exception:
                        pass
            await pg.wait_for_timeout(450)
        f = os.path.join(OUT, "5_实拍_付费章锁定.png"); await pg.screenshot(path=f); made.append(f)
        print("[5] 锁定章 OK")

        await b.close()

    print("\n=== 产出 ===")
    for m in made:
        print(" ", os.path.basename(m), os.path.getsize(m), "bytes")

asyncio.run(main())
