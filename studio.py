# -*- coding: utf-8 -*-
"""
# 出书工作室 ebook-studio · 一键总控

用法：`python studio.py <来源类型> <文件/目录> --title 书名 [--buyer 买家ID]`

来源类型：
  md      Markdown 直接出书
  doc     Word/PDF/EPUB 转书（pandoc）
  audio   音频/视频 转书（Whisper转录+AI清洗）
  chat    微信群聊记录 转书（去噪合并切章）
  gzh     公众号文章合集 转书（去样板头+导读）

可选增强（逗号分隔）：
  ai      AI摘要+导读+复习卡（本地 qwen3-14b，需锁）
  tts     听书版（edge-tts，走代理）
  epub    EPUB 输出
  pdf     PDF 输出
  tweets  公众号连载推文
  cards   小红书卡片
  lock    商业化激活码锁书（需 --buyer）

示例：
  python studio.py md 客户书稿.md --title "实战手册" --buyer 客户A --enhance ai,lock,epub
"""
import argparse, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONV = os.path.join(HERE, "converters")
PY_MAIN = r"C:\Users\admin\AppData\Local\Programs\Python\Python310\python.exe"
PY_TTS = r"C:\Users\admin\.workbuddy\binaries\python\versions\3.13.12\python.exe"


def run(py, script, *args):
    print(f"\n=== {os.path.basename(script)} {' '.join(args[:4])}... ===")
    r = subprocess.run([py, os.path.join(CONV, script), *args], encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print(f"[WARN] {script} 退出码 {r.returncode}")
    return r.returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source", choices=["md", "doc", "audio", "chat", "gzh"])
    ap.add_argument("src")
    ap.add_argument("--title", required=True)
    ap.add_argument("--buyer", default="散客")
    ap.add_argument("--enhance", default="")
    a = ap.parse_args()
    wants = set(a.enhance.split(",")) if a.enhance else set()

    # 1) 来源 → 书稿 MD
    if a.source == "md":
        md = a.src
    elif a.source == "doc":
        md = os.path.join(os.getcwd(), f"{a.title}_转换.md")
        run(PY_MAIN, "doc2md.py", a.src, "--out", md)
    elif a.source == "audio":
        run(PY_MAIN, "audio2book.py", a.src, "--title", a.title, "--buyer", a.buyer)
        print("[NOTE] audio2book 已直接出书，此处 md 取其提纯版")
        md = ""  # audio 走自己的完整链路
    elif a.source == "chat":
        md = os.path.join(os.getcwd(), f"{a.title}_书稿.md")
        run(PY_MAIN, "chat2book.py", a.src, "--title", a.title, "--out", md)
    elif a.source == "gzh":
        md = os.path.join(os.getcwd(), f"{a.title}_书稿.md")
        run(PY_MAIN, "gzh2book.py", a.src, "--title", a.title, "--out", md)

    # 2) 增强
    if md:
        if "ai" in wants:
            enhanced = re.sub(r"\.md$", "_AI增强.md", md)
            run(PY_MAIN, "ai_enhance.py", md, "--out", enhanced)
            if os.path.exists(enhanced):
                md = enhanced
        if "tts" in wants:
            run(PY_TTS, "tts2book.py", md, "--title", a.title)
        if "epub" in wants:
            run(PY_MAIN, "exporters.py", "epub", md, "--title", a.title)
        if "pdf" in wants:
            run(PY_MAIN, "exporters.py", "pdf", md, "--title", a.title)
        if "tweets" in wants:
            run(PY_MAIN, "exporters.py", "tweets", md, "--title", a.title)
        if "cards" in wants:
            run(PY_MAIN, "exporters.py", "cards", md, "--title", a.title)
        # 3) 出 HTML 电子书（核心交付）
        book_args = [os.path.join(HERE, "md2ebook.py"), md, "--title", a.title, "--buyer", a.buyer]
        subprocess.run([PY_MAIN, *book_args], encoding="utf-8", errors="replace")
        if "lock" in wants:
            print("[NOTE] 对最新 HTML 商业版包装请手动跑 commercialize.py（需指定 HTML 文件）")

    print("\n[完成] 出书工作室全流程结束")


if __name__ == "__main__":
    main()
