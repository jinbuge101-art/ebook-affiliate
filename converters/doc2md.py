# -*- coding: utf-8 -*-
"""doc2md.py — Word/PDF/EPUB/RTF/ODT → Markdown（出书工作室 输入转换器）

用法:
  python doc2md.py <input.docx|.pdf|.epub|.rtf|.odt> [--out 输出.md] [--extract-media 图片目录]

说明:
  - docx/epub/rtf/odt 走 pandoc（已装 2.16.2）
  - pdf 文本层用 pdftotext/anydoc 兜底；扫描版无文字层会明确报错提示走 OCR
"""
import argparse, os, shutil, subprocess, sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def win_path(p):
    """MSYS 路径 (/d/...) → Windows 原生路径，Windows 程序(pandoc/pdftotext)必须用原生路径。"""
    if os.name == "nt" and len(p) > 2 and p[0] == "/" and p[2] == "/":
        r = subprocess.run(["cygpath", "-w", p], capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout.strip()
    return p


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"命令失败: {' '.join(cmd[:3])}...\n{r.stderr[-600:]}")
    return r.stdout


def convert(src, out_md, media_dir=None):
    src = win_path(src)
    out_md = win_path(out_md)
    ext = os.path.splitext(src)[1].lower()
    if shutil.which("pandoc") is None:
        raise RuntimeError("未找到 pandoc，请先安装")

    cmd = ["pandoc", src, "-t", "gfm", "--wrap=none"]
    if ext == ".pdf":
        # pandoc 读 pdf 需 pdf 引擎，改用 pdftotext 优先
        pdftotext = shutil.which("pdftotext")
        if pdftotext:
            txt = src + ".tmp.txt"
            subprocess.run([pdftotext, src, txt], check=True)
            text = open(txt, encoding="utf-8", errors="replace").read()
            os.remove(txt)
            if len(text.strip()) < 200:
                raise RuntimeError("PDF 文字层为空（可能是扫描件），请走 OCR 后再转")
            open(out_md, "w", encoding="utf-8").write(text)
            return out_md
    if media_dir:
        os.makedirs(media_dir, exist_ok=True)
        cmd += ["--extract-media", media_dir]
    md = run(cmd)
    open(out_md, "w", encoding="utf-8").write(md)
    return out_md


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--out", default=None)
    ap.add_argument("--extract-media", default=None, help="docx/epub 图片导出目录")
    a = ap.parse_args()

    base = os.path.splitext(os.path.basename(a.input))[0]
    out_md = a.out or os.path.join(os.path.dirname(os.path.abspath(a.input)) or ".", base + ".md")
    convert(a.input, out_md, a.extract_media)
    size = os.path.getsize(out_md)
    print(f"[OK] 已转换: {out_md} ({size//1024} KB)")
    print(f"下一步: python md2ebook.py \"{out_md}\" --title \"{base}\" --buyer 买家ID")


if __name__ == "__main__":
    main()
