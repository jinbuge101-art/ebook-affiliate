# -*- coding: utf-8 -*-
"""exporters.py — 多格式输出（出书工作室 ⑤）

子命令:
  epub   书稿MD → EPUB（pandoc，带元数据）
  pdf    书稿MD → PDF（pandoc→HTML→wkhtmltopdf，中文友好）
  tweets 书稿MD → 公众号连载推文（按章拆成 N 篇，每篇带钩子标题+导语）
  cards  书稿MD → 小红书图文卡片（每章一张 HTML 卡，9:16 风格）

用法:
  python exporters.py epub <书稿MD> --title 书名 --author 作者
  python exporters.py pdf  <书稿MD> --title 书名
  python exporters.py tweets <书稿MD> --hook "钩子风格：提问式"
  python exporters.py cards <书稿MD> --out-dir 卡片目录
"""
import argparse, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))


def win(p):
    if re.match(r"^/[a-zA-Z]/", p):
        return p[1] + ":" + p[2:]
    return p


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("[ERR]", (r.stderr or "")[:500]); sys.exit(1)
    return r.stdout


def split_chapters(md_text):
    parts = re.split(r"(?m)^#\s+(.+)$", md_text)
    return [(parts[i].strip(), parts[i + 1]) for i in range(1, len(parts) - 1, 2)]


def strip_md(t):
    t = re.sub(r"```.*?```", "", t, flags=re.S)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^>\s*", "", t)
    t = re.sub(r"\*\*|`", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


# ---------- epub ----------
def do_epub(a):
    out = a.out or re.sub(r"\.md$", ".epub", a.src)
    cmd = ["pandoc", win(a.src), "-o", win(out),
           "--metadata", f"title={a.title}",
           "--metadata", f"author={a.author}",
           "--toc"]
    run(cmd)
    print(f"[OK] EPUB: {out}")


# ---------- pdf ----------
def do_pdf(a):
    tmp_html = os.path.join(os.path.dirname(os.path.abspath(a.src)) or ".", "_tmp_pdf.html")
    run(["pandoc", win(a.src), "-s", "--metadata", f"title={a.title}", "-o", win(tmp_html)])
    out = a.out or re.sub(r"\.md$", ".pdf", a.src)
    wk = r"C:\Program Files\wkhtmltopdf\bin\wkhtmltopdf.exe"
    if not os.path.exists(wk):
        wk = "wkhtmltopdf"
    run([wk, "--enable-local-file-access", "--encoding", "utf-8", win(tmp_html), win(out)])
    os.remove(tmp_html)
    print(f"[OK] PDF: {out}")


# ---------- tweets（公众号连载拆分） ----------
def do_tweets(a):
    chapters = split_chapters(open(a.src, encoding="utf-8").read())
    out_dir = a.out or os.path.join(os.path.dirname(os.path.abspath(a.src)) or ".", "连载推文")
    os.makedirs(out_dir, exist_ok=True)
    for i, (title, body) in enumerate(chapters, 1):
        body = strip_md(body)
        lead = body[:120].replace("\n", " ")
        post = f"""# {i}. {title}

> 连载 {i}/{len(chapters)} ｜ {a.hook}

{lead}……

---

{body}

---
*本文连载自《{a.title}》，关注不迷路。*
"""
        safe_title = re.sub(r'[\\/:*?"<>|]', '_', title)[:30]
        p = os.path.join(out_dir, f"第{i}篇_{safe_title}.md")
        open(p, "w", encoding="utf-8").write(post)
    print(f"[OK] 共 {len(chapters)} 篇推文 → {out_dir}")


# ---------- cards（小红书卡片） ----------
def do_cards(a):
    chapters = split_chapters(open(a.src, encoding="utf-8").read())
    out_dir = a.out or os.path.join(os.path.dirname(os.path.abspath(a.src)) or ".", "小红书卡片")
    os.makedirs(out_dir, exist_ok=True)
    tpl = """<!DOCTYPE html><html><head><meta charset="utf-8">
<style>
body{{margin:0}}.card{{width:1080px;height:1440px;background:linear-gradient(160deg,#fdf6ec,#f3e8d8);
font-family:'Microsoft YaHei',sans-serif;padding:90px;box-sizing:border-box;display:flex;flex-direction:column}}
h1{{font-size:64px;line-height:1.3;color:#2b2118;margin:0 0 40px}}
.body{{font-size:34px;line-height:1.9;color:#4a3f33;flex:1;overflow:hidden}}
.tag{{font-size:28px;color:#b08d57;margin-top:30px}}
.no{{font-size:24px;color:#c9a86a;letter-spacing:4px;margin-bottom:24px}}
</style></head><body><div class="card">
<div class="no">{no} / {total}</div>
<h1>{title}</h1>
<div class="body">{body}</div>
<div class="tag">《{book}》 · 一人AI共创</div>
</div></body></html>"""
    for i, (title, body) in enumerate(chapters, 1):
        text = strip_md(body)[:600]
        html = tpl.format(no=i, total=len(chapters), title=title,
                          body=text.replace("\n", "<br>"), book=a.title)
        p = os.path.join(out_dir, f"卡片{i:02d}.html")
        open(p, "w", encoding="utf-8").write(html)
    print(f"[OK] 共 {len(chapters)} 张卡片 → {out_dir}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["epub", "pdf", "tweets", "cards"])
    ap.add_argument("src")
    ap.add_argument("--title", default="电子书")
    ap.add_argument("--author", default="一人AI共创")
    ap.add_argument("--hook", default="提问式开头")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    {"epub": do_epub, "pdf": do_pdf, "tweets": do_tweets, "cards": do_cards}[a.mode](a)


if __name__ == "__main__":
    main()
