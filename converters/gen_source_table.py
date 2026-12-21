#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gen_source_table.py — 生成「逐章来源表」（合规必需）

背景（2026-09-22）：
  9 本赠品电子书都是他人公开文章的转述/再创作。仅靠一句总声明不够，
  合规上需要**逐章列明**：原文标题 / 作者 / 平台 / 发表日期 / 原文链接。

数据来源：精读 HTML 里的 byline + 原文外链（实测可提取），
         外加装订时的目录名（含日期与主题）。

用法:
  python gen_source_table.py --book "AI员工与Agent工程化"        # 单本
  python gen_source_table.py --all                                # 全部
  python gen_source_table.py --selftest
"""
import argparse
import glob
import os
import re
import sys

WB = r"D:/2016AI/workbuddy"
PROJ = os.path.join(WB, "06-Projects")
OUTDIR = os.path.join(WB, "50-Sandbox", "_book_build")
CLUSTERS = os.path.join(WB, "50-Sandbox", "_clusters.json")


def clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", s).strip()


def probe_source(html_path):
    """从一个精读 HTML 里提取来源四要素。"""
    try:
        s = open(html_path, encoding="utf-8", errors="replace").read()
    except Exception:
        return None
    out = {"author": "", "date": "", "stat": "", "url": "", "title": ""}

    m = re.search(r"<title>(.*?)</title>", s, re.S)
    if m:
        out["title"] = clean(m.group(1))[:90]

    m = re.search(r'class="byline"[^>]*>(.*?)</div>', s, re.S)
    if m:
        b = clean(m.group(1))
        # 形如: @slash1sol (slash1s) · 2026-09-03 · 426K 浏览 · 276 收藏
        a = re.search(r"@([A-Za-z0-9_]{3,20})", b)
        if a:
            out["author"] = "@" + a.group(1)
        d = re.search(r"(20\d{2}-\d{2}-\d{2})", b)
        if d:
            out["date"] = d.group(1)
        st = re.search(r"(\d+(?:\.\d+)?[KkMm万]?\s*(?:浏览|阅读))", b)
        if st:
            out["stat"] = st.group(1)

    # 原文外链（优先 x.com / github / 非工具站）
    links = re.findall(r'href="(https?://[^"]{12,140})"', s)
    for L in links:
        if any(k in L for k in ("w3.org", "schema.org", "fonts.", "cdn.")):
            continue
        out["url"] = L
        break
    return out


def platform_of(url):
    if not url:
        return "—"
    if "x.com" in url or "twitter.com" in url:
        return "X / Twitter"
    if "github.com" in url:
        return "GitHub"
    if "medium.com" in url:
        return "Medium"
    if "mp.weixin.qq.com" in url:
        return "微信公众号"
    if "youtube.com" in url or "youtu.be" in url:
        return "YouTube"
    if "openai.com" in url:
        return "OpenAI"
    try:
        return url.split("/")[2]
    except Exception:
        return "—"


def gen_for(cluster):
    """为某个簇生成来源表。**必须用 _clusters.json 的精确清单**，
    不能用「目录名模糊匹配 + fallback 全量」—— 实测那样会给每本书都生成 74 条（全库）。"""
    import json
    if not os.path.exists(CLUSTERS):
        return None, 0
    allc = json.load(open(CLUSTERS, encoding="utf-8"))
    dirs = allc.get(cluster)
    if not dirs:
        # 容错：允许用前缀匹配簇名
        for k, v in allc.items():
            if k.startswith(cluster[:6]):
                dirs = v
                break
    if not dirs:
        return None, 0

    rows = []
    for d in dirs:
        idx = os.path.join(PROJ, d, "index.html")
        if not os.path.exists(idx):
            continue
        info = probe_source(idx)
        if not info:
            continue
        rows.append((d, info))

    if not rows:
        return None, 0

    L = ["", "---", "", "# 附录C 逐章来源表", "",
         "> 本书各章均为对下列**公开文章**的转述、摘编与再创作。",
         "> 原文著作权归各自作者所有。如你是原作者并认为本书内容不妥，",
         "> 请通过公众号「一人AI共创」联系，我们将在 48 小时内核实处理。", "",
         "| # | 章（原文标题） | 作者 | 平台 | 发表日期 | 原文链接 |",
         "|---|---|---|---|---|---|"]
    for i, (d, info) in enumerate(rows, 1):
        title = info["title"] or d.replace("_精读_html", "")
        author = info["author"] or "—"
        plat = platform_of(info["url"])
        date = info["date"] or "—"
        url = info["url"] or "—"
        if url != "—":
            url = "[原文](%s)" % url
        L.append("| %d | %s | %s | %s | %s | %s |"
                 % (i, title[:60], author, plat, date, url))
    L.append("")
    L.append("> 完整清单共 %d 条；本书为非卖品，免费赠送、不单独售卖、不授权转载。" % len(rows))
    return "\n".join(L), len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        idx = os.path.join(PROJ, "2026-09-19_1450_300Agents_AGENTS约束工程_精读_html", "index.html")
        info = probe_source(idx)
        ok = bool(info and info["author"] and info["url"])
        print("=== gen_source_table --selftest ===")
        print("  样本:", os.path.basename(os.path.dirname(idx)))
        print("  提取:", info)
        print("  [%s] 作者与链接均可提取" % ("PASS" if ok else "FAIL"))
        print("=== selftest %s ===" % ("通过" if ok else "失败"))
        return 0 if ok else 1

    if not a.book and not a.all:
        print("需要 --book <名称> 或 --all")
        return 2

    import json
    clusters = list(json.load(open(CLUSTERS, encoding="utf-8")).keys()) if os.path.exists(CLUSTERS) else []
    targets = clusters if a.all else [a.book]
    done = 0
    for c in targets:
        if "废件" in c:
            continue
        frag, n = gen_for(c)
        if not frag:
            print("  [SKIP] %s（未匹配到源目录）" % c[:40])
            continue
        # 追加到对应 book md
        books = [b for b in glob.glob(os.path.join(OUTDIR, "book_*.md"))
                 if c.split("/")[0][:6] in os.path.basename(b) and ".polished." not in b]
        if not books:
            print("  [SKIP] %s（无书名匹配）" % c[:40])
            continue
        p = books[0]
        body = open(p, encoding="utf-8").read()
        body = re.sub(r"\n---\n\n# 附录C 逐章来源表.*$", "", body, flags=re.S)
        open(p, "w", encoding="utf-8").write(body + "\n" + frag + "\n")
        print("  [OK] %-42s 来源表 %d 条" % (c[:40], n))
        done += 1
    print("\n完成 %d 本" % done)
    return 0


if __name__ == "__main__":
    sys.exit(main())
