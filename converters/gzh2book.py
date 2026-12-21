# -*- coding: utf-8 -*-
"""gzh2book.py — 公众号文章 MD 合集 → 书稿 MD（出书工作室 ①c）

采集入口：公众号文章先用 gzh-article-collection 技能采集入库，
本工具把采集好的 MD（一个目录多篇）合成一本书。

处理:
  1. 按文件名日期排序（YYYY-MM-DD_ 前缀）
  2. 去掉采集样板头（> **品牌** ｜ 作者：... / 读完约 X 分钟 / 双交付行）
  3. 每篇文章作为一章，章名取文章一级标题
  4. 自动生成全书导读页

用法:
  python gzh2book.py <目录或MD列表> --title 书名 [--out 输出.md]
"""
import argparse, glob, os, re, sys

_HERE = os.path.dirname(os.path.abspath(__file__))

NOISE_PATTERNS = [
    r"^>\s*\*\*.*\*\*\s*｜\s*作者.*$",      # > **品牌** ｜ 作者：阿进...
    r"^>\s*读完约.*$",                       # > 读完约 8 分钟...
    r"^>\s*双交付.*$",                       # > 双交付：MD 版...
    r"^---\s*$",                             # 分隔线（样板头后紧跟的）
]
_noise_re = [re.compile(p) for p in NOISE_PATTERNS]


def clean_article(md_text):
    """去掉采集样板头和多余分隔线，保留正文。样板头可能出现在标题之后，全文过滤。"""
    lines = md_text.splitlines()
    out = []
    for ln in lines:
        stripped = ln.strip()
        if any(r.match(stripped) for r in _noise_re):
            continue
        out.append(ln)
    # 压缩连续 3+ 空行为 2 个
    text = "\n".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def parse_date(fname):
    m = re.search(r"(\d{4}-\d{2}-\d{2})", fname)
    return m.group(1) if m else "9999-99-99"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src", help="目录（扫全部 *.md）或逗号分隔的 MD 文件列表")
    ap.add_argument("--title", default="公众号合集")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    src = a.src.replace("/", os.sep).replace("\\", os.sep)
    if os.path.isdir(src):
        files = sorted(glob.glob(os.path.join(src, "*.md")), key=lambda f: parse_date(os.path.basename(f)))
    else:
        files = [f.strip() for f in a.src.split(",") if f.strip()]

    if not files:
        print("[ERR] 没找到 MD 文件"); sys.exit(1)

    chapters = []
    for f in files:
        raw = open(f, encoding="utf-8").read()
        body = clean_article(raw)
        m = re.search(r"^#\s+(.+)$", body, re.M)
        chap_title = m.group(1).strip() if m else os.path.splitext(os.path.basename(f))[0]
        # 一级标题已用作章名，从正文删除避免重复
        body_wo_h1 = re.sub(r"^#\s+.+\n?", "", body, count=1, flags=re.M)
        d = parse_date(os.path.basename(f))
        chapters.append((chap_title, d, body_wo_h1))

    # 组装全书 MD：导读页 + 各章
    parts = [f"# {a.title}\n"]
    parts.append("## 全书导读\n")
    parts.append(f"本书收录 **{len(chapters)} 篇**文章：\n")
    for i, (t, d, _) in enumerate(chapters, 1):
        parts.append(f"{i}. **{t}**（{d}）")
    parts.append("")
    for i, (t, d, body) in enumerate(chapters, 1):
        parts.append(f"\n---\n\n# 第{i}篇 · {t}\n")
        parts.append(body)
        parts.append("")

    out_md = a.out or os.path.join(os.getcwd(), f"{a.title}_书稿.md")
    open(out_md, "w", encoding="utf-8").write("\n".join(parts))
    print(f"[OK] 书稿已生成: {out_md}")
    print(f"[OK] 收录 {len(chapters)} 篇: " + " / ".join(t for t, _, _ in chapters))


if __name__ == "__main__":
    main()
