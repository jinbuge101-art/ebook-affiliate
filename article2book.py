#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""article2book —— 任意一篇文章 → HTML 电子书（一条命令）

用法：
    python article2book.py 文章.md --title "书名" --author "作者" --out 我的书.html
    python article2book.py 文章.md --title "书名" --lock 3        # 锁最后 3 章
    python article2book.py 文章.md --title "书名" --commercial     # 出商业版

它做四件事：
  1. 清洗：去掉 YAML frontmatter、导航栏、推荐列表、页脚、图片空行等网页噪声
  2. 分章：识别 8 种小节标题写法（## / 01 / 一、/ 路径一｜/ 案例一：/ （一）/ 第N条 / 第N章）
  3. 出书：调 md2ebook.py 生成单文件 HTML
  4. 可选商业化：调 commercialize.py 加激活门 + 章节加密锁

设计原则：不猜。清洗掉的每一段都会在 --report 里列出来，方便人工复核。
"""
import argparse
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = HERE  # article2book.py 与 md2ebook.py 同在 ebook-studio 根目录
MD2EBOOK = os.path.join(ROOT, "md2ebook.py")
COMMERCIALIZE = os.path.join(ROOT, "converters", "commercialize.py")

# ---------- 噪声识别 ----------

# 整行直接丢弃
JUNK_LINE = [
    re.compile(r"^\s*\|?\s*[-—]{3,}\s*\|?\s*$"),            # 表格分隔线/分隔符
    re.compile(r"^\s*(上一篇|下一篇|相关阅读|推荐阅读|猜你喜欢)\s*[:：]?\s*$"),
    re.compile(r"^\s*(点赞|在看|分享|收藏|转发)\s*$"),
    re.compile(r"^\s*\[?收起全部章节\]?\s*$"),
    re.compile(r"^\s*暂无课程总结\s*$"),
]

# 含这些片段的行整行丢弃（网页 UI 噪声）
JUNK_CONTAINS = [
    "spm_id_from=",
    "share_medium=",
    "share_source=",
    "bbid=",
    "spm_id_from",
    "登录后你可以",
    "未经作者授权",
    "发消息",
    "自动连播",
    "接下来播放",
    "关闭课程总结",
    "展开全部",
    "点击查看大图",
    "扫码关注",
    "长按识别",
]

# 行内清洗：markdown 链接只留文字
RE_MD_LINK = re.compile(r"\[([^\]\n]{1,80})\]\((?:https?:)?//[^)\s]{1,300}\)")
# 裸 URL
RE_BARE_URL = re.compile(r"(?:https?:)?//[^\s)\]]{10,}")
# 连续空格（网页抓取常见）
RE_MULTI_SPACE = re.compile(r"[ \t]{3,}")
# 图片
RE_IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")

# ---------- 分章模式 ----------

PAT_L1 = [
    re.compile(r"^(\d{2})\s+(\S.{2,60})$"),
    re.compile(r"^(0?\d{1,2})[、.．]\s*(\S.{2,60})$"),
    re.compile(r"^第([一二三四五六七八九十百]+)[章节部分篇]\s*(\S.{0,60})$"),
    re.compile(r"^(前言|序言|引言|结语|后记|附录|尾声)\s*$"),
]
PAT_L2 = [
    re.compile(r"^(路径[一二三四五六七八九十]+)[｜|:：]\s*(\S.{2,60})$"),
    re.compile(r"^(案例[一二三四五六七八九十\d]+)[｜|:：]\s*(\S.{2,60})$"),
    re.compile(r"^(第[一二三四五六七八九十百\d]+条)\s*(\S.{2,60})$"),
    re.compile(r"^[（(]([一二三四五六七八九十]+)[)）]\s*(\S.{2,60})$"),
    re.compile(r"^(步骤[一二三四五六七八九十\d]+)[｜|:：]\s*(\S.{2,60})$"),
]


def strip_frontmatter(text):
    """去掉 YAML frontmatter，但把 title/author 抽出来备用。"""
    meta = {}
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end > 0:
            head = text[3:end]
            for line in head.split("\n"):
                if ":" in line:
                    k, _, v = line.partition(":")
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k in ("title", "author", "source_url", "created"):
                        meta[k] = v
            text = text[end + 4:]
    return text.lstrip("\n"), meta


def clean_text(text):
    """清洗网页噪声，返回 (正文, 丢弃统计)。"""
    stats = {"frontmatter": 0, "junk_line": 0, "junk_contains": 0, "blank_collapsed": 0}
    out = []
    prev_blank = False
    for raw in text.split("\n"):
        line = raw.rstrip()
        s = line.strip()

        # 空行压缩
        if not s:
            if prev_blank:
                stats["blank_collapsed"] += 1
                continue
            out.append("")
            prev_blank = True
            continue
        prev_blank = False

        # 超长行（网页抓取常把整页塞进一行）先按 markdown 链接切成碎片，
        # 逐片判断是不是噪声，保留正文碎片。
        if len(s) > 300:
            pieces = re.split(r"(?=\[)", line)
            kept = []
            for pc in pieces:
                pcs = pc.strip()
                if not pcs:
                    continue
                if any(k in pcs for k in JUNK_CONTAINS):
                    continue
                if re.fullmatch(r"\[[^\]]{0,40}\]\([^)]*\)\s*", pcs):
                    continue  # 纯链接
                kept.append(pcs)
            line = " ".join(kept)
            if not line.strip():
                stats["junk_contains"] += 1
                continue

        # 整行丢弃
        if any(p.match(s) for p in JUNK_LINE):
            stats["junk_line"] += 1
            continue
        if any(k in line for k in JUNK_CONTAINS):
            stats["junk_contains"] += 1
            continue

        # 行内清洗
        line = RE_MD_LINK.sub(r"\1", line)
        line = RE_IMG.sub("", line)
        line = RE_BARE_URL.sub("", line)
        line = RE_MULTI_SPACE.sub(" ", line).rstrip()

        if not line.strip():
            stats["junk_line"] += 1
            continue
        out.append(line)

    return "\n".join(out), stats


def is_heading(line, pats):
    s = line.strip()
    if not s or len(s) > 70:
        return None
    if s.startswith(("#", ">", "-", "*", "|", "`", "!", "【")):
        return None
    if s[-1] in "。，,；;：:":
        return None
    for p in pats:
        if p.match(s):
            return s
    return None


def add_heading_marks(text):
    """给纯文本小节标题补 ## / ###。

    必须跳过代码块：报告里的 ``` 围栏内经常有 `1. xxx` / `2. xxx` 这类编号，
    会被误判成小节标题，把一章切成七八个假章。
    """
    out = []
    stats = {"l1": 0, "l2": 0, "fence_skip": 0}
    in_fence = False
    for ln in text.split("\n"):
        if re.match(r"^\s*```", ln):
            in_fence = not in_fence
            out.append(ln)
            continue
        if in_fence:
            # md2ebook 按 `^#` 认章节，代码块里的 bash 注释 `# 前置：...` 会被
            # 当成新章，把一章切成七八个假章。转义成 \# 让渲染仍是 #，但不被认标题。
            if re.match(r"^#{1,6}\s", ln):
                out.append("\\" + ln)
                stats["fence_skip"] += 1
            else:
                out.append(ln)
            continue
        if re.match(r"^#{1,6}\s", ln):
            # 代码块里的 `# 注释` 和正文标题长得一样。判断依据：真标题带书名号、
            # 中文冒号或足够长的中文描述；bash 注释常是 `# 前置：Python 3.11+ , uv`。
            # 简单可靠的做法是——围栏内一律不当标题。
            out.append(ln)
            continue
        h1 = is_heading(ln, PAT_L1)
        if h1:
            out.extend(["", "## " + h1, ""])
            stats["l1"] += 1
            continue
        h2 = is_heading(ln, PAT_L2)
        if h2:
            out.extend(["", "### " + h2, ""])
            stats["l2"] += 1
            continue
        out.append(ln)
    res = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return res, stats


def ensure_title(text, title):
    """保证第一行是 # 书名，md2ebook 靠它定书名。"""
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        if ln.startswith("# "):
            return text  # 已有
        if ln.startswith("## "):
            # 第一个标题是二级，说明缺书名
            lines.insert(i, "# " + title)
            lines.insert(i + 1, "")
            return "\n".join(lines)
        break
    # 完全没标题
    return "# " + title + "\n\n" + text


def run(cmd, label):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    ok = r.returncode == 0
    out = (r.stdout or "") + (r.stderr or "")
    print(("[OK] " if ok else "[FAIL] ") + label)
    for ln in out.strip().split("\n")[-8:]:
        if ln.strip():
            print("    " + ln)
    if not ok:
        sys.exit(1)
    return out


def main():
    ap = argparse.ArgumentParser(description="任意文章 → HTML 电子书")
    ap.add_argument("src", help="源文章（.md / .txt / .html）")
    ap.add_argument("--title", default="", help="书名（默认取 frontmatter 或首个标题）")
    ap.add_argument("--author", default="", help="作者")
    ap.add_argument("--out", default="", help="输出 HTML 路径")
    ap.add_argument("--lock", type=int, default=0, help="锁最后 N 章（需配 --secret）")
    ap.add_argument("--lock-titles", default="", help="按章节名锁，分号分隔")
    ap.add_argument("--secret", default="", help="商业化密钥")
    ap.add_argument("--buyer", default="reader", help="买家 ID")
    ap.add_argument("--commercial", action="store_true", help="出商业版（需 --secret）")
    ap.add_argument("--report", action="store_true", help="打印清洗报告")
    ap.add_argument("--keep-md", action="store_true", help="保留中间 Markdown")
    args = ap.parse_args()

    if not os.path.exists(args.src):
        sys.exit("找不到文件: " + args.src)

    raw = open(args.src, encoding="utf-8", errors="replace").read()
    text, meta = strip_frontmatter(raw)
    title = args.title or meta.get("title", "")
    author = args.author or meta.get("author", "")

    text, cstats = clean_text(text)
    text, hstats = add_heading_marks(text)
    if title:
        text = ensure_title(text, title)

    heads = [l for l in text.split("\n") if re.match(r"^#{1,2} ", l)]
    # 书名兜底：命令行没给、frontmatter 也没有时，取第一个 # 标题。
    # 否则商业版会把书名写成「未命名」，订单/激活码都挂不上真书名。
    if not title:
        for h in heads:
            if h.startswith("# "):
                title = h[2:].strip()
                break
        if not title and heads:
            title = heads[0].lstrip("#").strip()
    print("=" * 60)
    print("源文件 : %s (%.1f KB)" % (os.path.basename(args.src), len(raw) / 1024))
    print("清洗后 : %.1f KB / %d 个标题" % (len(text) / 1024, len(heads)))
    print("丢弃   : 空行折叠 %d / 噪声行 %d / UI片段 %d" % (
        cstats["blank_collapsed"], cstats["junk_line"], cstats["junk_contains"]))
    print("补标题 : 一级 %d / 二级 %d" % (hstats["l1"], hstats["l2"]))
    print("=" * 60)
    if args.report:
        print("标题清单:")
        for h in heads[:40]:
            print("   " + h)
        print()

    # 落中间文件
    base = os.path.splitext(args.src)[0]
    mid = base + "_book.md"
    open(mid, "w", encoding="utf-8").write(text)

    out_html = args.out or (base + "_电子书.html")
    cmd = [sys.executable, "-X", "utf8", MD2EBOOK, mid]
    if title:
        cmd += ["--title", title]
    if author:
        cmd += ["--author", author]
    cmd += ["--out", out_html]
    run(cmd, "出书")

    if args.commercial:
        if not args.secret:
            sys.exit("--commercial 需要 --secret")
        paid = out_html.replace(".html", "_商业版.html")
        cmd2 = [sys.executable, "-X", "utf8", COMMERCIALIZE, out_html,
                "--buyer", args.buyer, "--book", title or "未命名",
                "--secret", args.secret, "--out", paid]
        if args.lock_titles:
            cmd2 += ["--lock-titles", args.lock_titles, "--drm-cut"]
        elif args.lock > 0:
            # 锁最后 N 章：先列章再算号
            r = subprocess.run(
                [sys.executable, "-X", "utf8", COMMERCIALIZE, out_html,
                 "--buyer", args.buyer, "--book", title or "x",
                 "--secret", "x", "--list-chapters"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            nums = re.findall(r"^(\d+)\s+\d+\s+", r.stdout or "", re.M)
            if nums:
                pick = nums[-args.lock:]
                cmd2 += ["--lock-chapters", ",".join(pick), "--drm-cut"]
            else:
                print("[WARN] 没解析出章号，跳过锁章")
        run(cmd2, "商业版")

    if not args.keep_md and os.path.exists(mid):
        os.remove(mid)

    final = out_html
    if args.commercial:
        final = out_html.replace(".html", "_商业版.html")
    print()
    print("成品: %s (%.1f KB)" % (final, os.path.getsize(final) / 1024))
    print("双击即可打开。")


if __name__ == "__main__":
    main()
