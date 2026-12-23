"""把公众号/网页文章转成 md2ebook 能正确分章的 Markdown。

问题：公众号导出正文里的小节标题是纯文本（「01 先把…说清楚」「路径一｜技术产品型」），
没有 # 标记，md2ebook 只认出 3 章。

本脚本自动识别 6 种小节标题模式，补上 ## / ###。
"""
import re, sys, os

# 一级小节：01 / 一、 / 第一节
PAT_L1 = [
    re.compile(r"^(\d{2})\s+(\S.{2,60})$"),                  # 01 先把…
    re.compile(r"^(0?\d{1,2})[、.．]\s*(\S.{2,60})$"),        # 一、xxx / 1、xxx
    re.compile(r"^第([一二三四五六七八九十]+)[章节部分]\s*(\S.{0,60})$"),
]
# 二级小节：路径一｜xxx / 案例一：xxx / （一）xxx
PAT_L2 = [
    re.compile(r"^(路径[一二三四五六七八九十]+)[｜|:：]\s*(\S.{2,60})$"),
    re.compile(r"^(案例[一二三四五六七八九十]+)[｜|:：]\s*(\S.{2,60})$"),
    re.compile(r"^(第[一二三四五六七八九十]+条)\s*(\S.{2,60})$"),
    re.compile(r"^[（(]([一二三四五六七八九十]+)[)）]\s*(\S.{2,60})$"),
]


def is_heading(line, pats):
    s = line.strip()
    if not s or len(s) > 70:
        return None
    if s.startswith(("#", ">", "-", "*", "|", "`", "!")):
        return None
    # 结尾是句号/逗号的多半是正文
    if s[-1] in "。，,；;：:":
        return None
    for p in pats:
        if p.match(s):
            return s
    return None


def convert(text):
    lines = text.split("\n")
    out = []
    stats = {"l1": 0, "l2": 0}
    for i, ln in enumerate(lines):
        # 跳过已有的 markdown 标题
        if re.match(r"^#{1,6}\s", ln):
            out.append(ln)
            continue
        h1 = is_heading(ln, PAT_L1)
        if h1:
            out.append("")
            out.append("## " + h1)
            out.append("")
            stats["l1"] += 1
            continue
        h2 = is_heading(ln, PAT_L2)
        if h2:
            out.append("")
            out.append("### " + h2)
            out.append("")
            stats["l2"] += 1
            continue
        out.append(ln)
    # 压缩多余空行
    res = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return res, stats


if __name__ == "__main__":
    src = sys.argv[1]
    dst = sys.argv[2] if len(sys.argv) > 2 else src.replace(".md", "_book.md")
    t = open(src, encoding="utf-8").read()
    res, st = convert(t)
    open(dst, "w", encoding="utf-8").write(res)
    heads = [l for l in res.split("\n") if re.match(r"^#{2,3} ", l)]
    print("写入: %s" % dst)
    print("新增一级小节 %d 个 / 二级小节 %d 个" % (st["l1"], st["l2"]))
    print("总标题数: %d" % len(heads))
    for h in heads[:25]:
        print("   ", h)
