# -*- coding: utf-8 -*-
"""chat2book.py — 微信聊天记录 MD → 书稿 MD（出书工作室 ①b）

输入格式（wechat-text-links-export 导出）:
  **21:23** | **发送者**
  > 消息内容

处理:
  1. 去噪：图片/系统消息/表情占位行
  2. 同一人连发消息合并成段
  3. 按每章约 50 条切章，章名=时间范围
  4. 输出书稿 MD → 直接喂 md2ebook.py

用法:
  python chat2book.py <聊天记录.md> --title 书名 [--per-chapter 50] [--out 书稿.md]
"""
import argparse, os, re

MSG_RE = re.compile(r"^\*\*(\d{1,2}:\d{2})\*\*\s*\|\s*\*\*(.+?)\*\*\s*$")
NOISE_RE = re.compile(r"📷|🎤|📹|\*图片\*|\*语音\*|\*视频\*|系统消息")


def parse(md_text):
    """返回 [(time, sender, [lines])]"""
    msgs = []
    cur = None
    for line in md_text.splitlines():
        m = MSG_RE.match(line.strip())
        if m:
            if cur:
                msgs.append(cur)
            cur = [m.group(1), m.group(2), []]
            continue
        if cur is not None and line.strip().startswith(">"):
            text = line.strip()[1:].strip()
            if text and not NOISE_RE.search(text):
                cur[2].append(text)
        elif cur is not None and line.strip() and not line.startswith("#") and not line.startswith("**时间"):
            # 非引用续行（少见格式），跳过
            pass
    if cur:
        msgs.append(cur)
    # 合并同人连发
    merged = []
    for t, s, lines in msgs:
        if not lines:
            continue
        if merged and merged[-1][1] == s:
            merged[-1][2].extend(lines)
        else:
            merged.append([t, s, list(lines)])
    return merged


def build_chapters(msgs, per_chapter=50):
    chapters = []
    for i in range(0, len(msgs), per_chapter):
        chunk = msgs[i:i + per_chapter]
        t0, t1 = chunk[0][0], chunk[-1][0]
        title = f"第 {len(chapters)+1} 篇（{t0}–{t1}）"
        body_lines = []
        for t, s, lines in chunk:
            body_lines.append(f"**{s}**（{t}）\n\n" + "\n\n".join(lines))
        chapters.append({"title": title, "content": "\n\n---\n\n".join(body_lines)})
    return chapters


def to_md(title, header, chapters):
    parts = [f"# {title}\n"]
    if header:
        parts.append(header + "\n")
    for ch in chapters:
        parts.append(f"## {ch['title']}\n\n{ch['content']}\n")
    return "\n".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--title", default=None)
    ap.add_argument("--per-chapter", type=int, default=50)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    raw = open(a.input, encoding="utf-8").read()
    # 提取头部信息（群名、时间范围、统计）
    header_lines = []
    for line in raw.splitlines():
        if line.startswith("#") or line.startswith("**时间范围") or line.startswith("**消息总数"):
            header_lines.append(line.strip("# ").strip())
        if line.strip() == "---":
            break
    header = "  \n".join(header_lines[1:]) if len(header_lines) > 1 else ""

    msgs = parse(raw)
    if not msgs:
        raise SystemExit("未解析到任何消息，请确认输入是微信导出格式")
    chapters = build_chapters(msgs, a.per_chapter)

    title = a.title or (header_lines[0] if header_lines else os.path.basename(a.input))
    out = a.out or os.path.splitext(a.input)[0] + "_书稿.md"
    md = to_md(title, header, chapters)
    open(out, "w", encoding="utf-8").write(md)
    print(f"[OK] {len(msgs)}条消息 → {len(chapters)}章")
    print(f"书稿: {out}")
    print(f"下一步: python md2ebook.py \"{out}\" --title \"{title}\" --buyer 买家ID")


if __name__ == "__main__":
    main()
