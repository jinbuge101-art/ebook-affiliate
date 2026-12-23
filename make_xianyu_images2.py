# -*- coding: utf-8 -*-
"""用有真实内容的样书重新截实拍图"""
import asyncio, os, glob

# 找有真实内容的书
cand = glob.glob("D:/2016AI/workbuddy/10-Projects/ebook-studio/converters/output/book/*.html")
BOOK = cand[0] if cand else None
print("BOOK:", BOOK)
OUT = "D:/2016AI/workbuddy/10-Projects/ebook-studio/闲鱼素材"

async def main():
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 1200, "height": 800}, device_scale_factor=1.5)
        await pg.goto("file:///" + BOOK.replace("\\", "/"))
        await pg.wait_for_timeout(1000)
        await pg.screenshot(path=os.path.join(OUT, "实拍1_封面.png"))
        print("[1] 封面 OK")
        # 翻开进正文
        for sel in ["#cover", ".cover", ".book-cover"]:
            el = await pg.query_selector(sel)
            if el:
                await el.click(); break
        else:
            await pg.mouse.click(600, 400)
        await pg.wait_for_timeout(1000)
        await pg.screenshot(path=os.path.join(OUT, "实拍2_正文.png"))
        print("[2] 正文 OK")
        # 再点下一章看内容丰富的页
        nxt = await pg.query_selector("text=下一章")
        if nxt:
            await nxt.click(); await pg.wait_for_timeout(800)
            await pg.screenshot(path=os.path.join(OUT, "实拍3_章节内容.png"))
            print("[3] 章节内容 OK")
        await b.close()

asyncio.run(main())
