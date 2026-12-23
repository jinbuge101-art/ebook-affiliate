# -*- coding: utf-8 -*-
"""闲鱼上架图生成：用真实电子书截实拍效果图 + 价格主图"""
import asyncio, os

BOOK = "D:/2016AI/workbuddy/10-Projects/ebook-studio/md2ebook_output/集成测试书_电子书_fceac95719beaf5c.html"
OUT = "D:/2016AI/workbuddy/10-Projects/ebook-studio/闲鱼素材"
os.makedirs(OUT, exist_ok=True)

COVER_HTML = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{width:800px;height:800px;font-family:"Microsoft YaHei",sans-serif;background:linear-gradient(135deg,#1a1a2e,#16213e 60%,#0f3460);color:#fff;display:flex;flex-direction:column;justify-content:center;padding:70px}}
.badge{{display:inline-block;background:#e94560;color:#fff;font-size:22px;padding:8px 22px;border-radius:20px;margin-bottom:28px;width:fit-content;letter-spacing:2px}}
h1{{font-size:52px;line-height:1.3;margin-bottom:16px}}
h1 em{{color:#ffd700;font-style:normal}}
.sub{{font-size:24px;color:#a8b2d1;margin-bottom:44px}}
.src{{font-size:20px;color:#cfd8ea;line-height:1.9;margin-bottom:44px}}
.src b{{color:#ffd700}}
.prices{{display:flex;gap:24px}}
.card{{flex:1;background:rgba(255,255,255,.08);border:2px solid rgba(255,255,255,.15);border-radius:16px;padding:26px;text-align:center}}
.card.hot{{border-color:#ffd700;background:rgba(255,215,0,.12)}}
.p{{font-size:44px;font-weight:700;color:#ffd700}}
.card .p small{{font-size:20px}}
.t{{font-size:20px;margin-top:8px;color:#e8ecf4}}
.foot{{margin-top:40px;font-size:18px;color:#7f8cab;text-align:center}}
</style></head><body>
<div class="badge">一人AI共创 · 出书工作室</div>
<h1>把你的内容<br>变成一本<em>能听的书</em></h1>
<div class="sub">录音 · 聊天记录 · 公众号 · Word/PDF · Markdown</div>
<div class="src">🎙️ 一段录音 → 一本书<br>💬 群聊精华 → 一本书<br>📱 文章合集 → 一本书<br><b>手机电脑双击即开，能翻·能听·能搜·能防盗</b></div>
<div class="prices">
<div class="card"><div class="p"><small>¥</small>9.9</div><div class="t">基础档 · 互动电子书<br>当天交付</div></div>
<div class="card hot"><div class="p"><small>¥</small>19.9</div><div class="t">全家桶 · +听书+EPUB<br>+AI导读+3篇推文</div></div>
</div>
<div class="foot">10万字内当天出 · 每本独立编码防盗 · 仅限原创/授权内容</div>
</body></html>"""

async def main():
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 800, "height": 800}, device_scale_factor=1.5)

        # 1) 价格主图
        await pg.set_content(COVER_HTML)
        await pg.screenshot(path=os.path.join(OUT, "主图_双档价格_800.png"))
        print("[1] 主图 OK")

        # 2) 实拍效果图：真实电子书 封面/目录/正文
        await pg.set_viewport_size({"width": 1200, "height": 800})
        await pg.goto("file:///" + BOOK.replace("\\", "/"))
        await pg.wait_for_timeout(800)
        await pg.screenshot(path=os.path.join(OUT, "实拍1_封面.png"))
        # 点开封面进正文
        clicked = False
        for sel in ["#cover", ".cover", ".book-cover", "main", "article"]:
            el = await pg.query_selector(sel)
            if el:
                await el.click(); clicked = True; break
        if not clicked:
            await pg.mouse.click(600, 400)
        await pg.wait_for_timeout(800)
        await pg.screenshot(path=os.path.join(OUT, "实拍2_正文.png"))
        await b.close()
    print("[2] 实拍图 OK")

asyncio.run(main())
