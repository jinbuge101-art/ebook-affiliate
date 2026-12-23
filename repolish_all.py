#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""repolish_all.py — 批量：打磨书稿 → 重出电子书 → 校验

用法:
  python repolish_all.py            # 处理全部（跳过已打磨的？不，全部重做）
  python repolish_all.py --only AI员工
  python repolish_all.py --dry-run
"""
import argparse
import os
import re
import subprocess
import sys

STUDIO = r"D:/2016AI/workbuddy/10-Projects/ebook-studio"
POLISH = os.path.join(STUDIO, "converters", "polish_book.py")
M2E = os.path.join(STUDIO, "md2ebook.py")
PROMO = os.path.join(STUDIO, "promo_config.json")
BOOKDIR = r"D:/2016AI/workbuddy/50-Sandbox/_book_build"
OUTDIR = os.path.join(BOOKDIR, "_polished")

# 书名映射（渲染用，必须已是文件名安全版）
TITLES = {
    "book_AI员工与Agent工程化": "从提示词到员工-一人公司搭 AI 团队的 18 条工程纪律",
    "book_Grok Bot-一人公司 Agent 工程": "Grok Bot 一人公司操作手册-从 101 到百万撤离",
    "book_X自媒体-内容变现": "X 自媒体内容变现实战-从选题到自动分发",
    "book_链上套利-量化交易Bot": "链上套利与量化交易 Bot 实战拆解",
    "book_模型能力与降本用法(GPT-Astra-Gemini)": "GPT-Astra-Gemini 能力与降本用法全解",
    "book_数据型MCP商机": "MCP 从协议到数据型商机",
    "book_变现基建（支付-收款-平台）": "AI 产品变现基建-支付收款与平台",
    "book_AI时代认知-趋势思考": "AI 时代的认知与趋势思考",
    "book_记忆-省Token工程": "记忆与省 Token 工程",
}
# 禁词：只查**模板专属品牌串**，不查单词。
# 2026-09-21 修：此前含单词「套利」→ 会把《链上套利与量化交易 Bot》误判为残留，
# 而该书主题就是链上套利，正文出现完全合法。
BAD = ["共学", "残酷", "INTENSIVE", "链上套利残酷共学", "保留所有权利", "打卡笔记"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    os.makedirs(OUTDIR, exist_ok=True)
    books = [f for f in sorted(os.listdir(BOOKDIR))
             if f.startswith("book_") and f.endswith(".md") and ".polished" not in f]
    if args.only:
        books = [b for b in books if args.only in b]

    print("=== 批量打磨+重出 %d 本 ===\n" % len(books))
    ok_n, rows = 0, []
    for b in books:
        stem = b[:-3]
        title = TITLES.get(stem, stem.replace("book_", ""))
        src = os.path.join(BOOKDIR, b)
        pol = os.path.join(BOOKDIR, stem + ".polished.md")
        if args.dry_run:
            print("  [DRY] %-46s -> %s" % (stem, title))
            continue
        # 1) 打磨
        r1 = subprocess.run([sys.executable, POLISH, src], capture_output=True,
                            text=True, encoding="utf-8", errors="replace")
        if r1.returncode != 0 or not os.path.exists(pol):
            print("  [FAIL] 打磨 %s: %s" % (stem, (r1.stderr or "")[-200:]))
            continue
        # 2) 重出
        r2 = subprocess.run([sys.executable, M2E, pol, "--title", title,
                             "--author", "一人AI共创 · 阿进（Jin）",
                             "--promo", PROMO, "--out", OUTDIR],
                            capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
        if r2.returncode != 0:
            print("  [FAIL] 渲染 %s: %s" % (stem, (r2.stderr or "")[-200:]))
            continue
        # 3) 找产物并校验
        html = [f for f in os.listdir(OUTDIR) if f.startswith(title[:20]) and f.endswith(".html")]
        if not html:
            print("  [FAIL] 未找到产物: %s" % title)
            continue
        hp = os.path.join(OUTDIR, sorted(html)[-1])
        txt = open(hp, encoding="utf-8", errors="replace").read()
        leaks = [w for w in BAD if w in txt]
        hooks = sum(txt.lower().count(k) for k in ("gumroad", "公众号", "一人圈", "轮子雷达"))
        size_kb = len(txt.encode("utf-8")) // 1024
        if leaks:
            print("  [WARN] %-40s 残留:%s" % (title[:40], leaks))
        else:
            ok_n += 1
        rows.append((title, size_kb, hooks, "OK" if not leaks else "LEAK"))
        print("  [OK] %-44s %4dKB 钩子%-3d %s" % (title[:44], size_kb, hooks,
                                                  "" if not leaks else leaks))

    if args.dry_run:
        return
    print("\n=== 汇总 ===")
    print("%-52s %8s %6s %s" % ("书名", "大小", "钩子", "状态"))
    for t, kb, h, st in rows:
        print("%-52s %7dKB %5d %s" % (t[:52], kb, h, st))
    print("\n成功 %d 本 | 失败 %d 本" % (ok_n, len(books) - ok_n))


if __name__ == "__main__":
    main()
