# -*- coding: utf-8 -*-
"""audio2book.py — 音频/视频 → 电子书（出书工作室 ①a）

复用 media-transcriber 转录流水线（Whisper+AI清洗），产出提纯版 MD 后
直接调 md2ebook.py 出书。

用法:
  python audio2book.py <音频/视频文件或链接> --title 书名 --buyer 买家ID [--voice]
    --voice  附加 TTS 听书版（③，需先跑 tts_book.py 生成）

依赖: media-transcriber/venv（Whisper）；转录完成后用主 Python 出书。
"""
import argparse, glob, os, re, subprocess, sys

_HERE = os.path.dirname(os.path.abspath(__file__))          # ebook-studio/converters
_STUDIO = os.path.dirname(_HERE)                            # ebook-studio
_WB = os.path.normpath(os.path.join(_STUDIO, "..", ".."))   # workbuddy 根
_MT = os.path.join(_WB, "下载器", "media-transcriber")
_MT_VENV_PY = os.path.join(_MT, "venv", "Scripts", "python.exe")
_TRANSCRIBE = os.path.join(_MT, "scripts", "transcribe.py")
_PY_MAIN = sys.executable  # 出书用主解释器


def transcribe(src, out_dir):
    cmd = [_MT_VENV_PY, _TRANSCRIBE, src, "--clean", "--screenshots", "0", "-o", out_dir]
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    print(f"[转录] {' '.join(cmd[:3])} ...", flush=True)
    r = subprocess.run(cmd, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"转录失败 rc={r.returncode}")
    return r.returncode


def find_latest_purified(out_dir):
    """找输出目录里最新的 _提纯版.md，退回逐字稿 md"""
    cand = sorted(glob.glob(os.path.join(out_dir, "**", "*提纯版.md"), recursive=True),
                  key=os.path.getmtime, reverse=True)
    if not cand:
        cand = sorted(glob.glob(os.path.join(out_dir, "**", "*.md"), recursive=True),
                      key=os.path.getmtime, reverse=True)
        cand = [c for c in cand if not os.path.basename(c).startswith("_")]
    return cand[0] if cand else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help="音频/视频文件路径或链接")
    ap.add_argument("--title", default=None)
    ap.add_argument("--buyer", default="")
    ap.add_argument("--out", default=os.path.join(_HERE, "output"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    transcribe(a.input, a.out)
    md = find_latest_purified(a.out)
    if not md:
        raise RuntimeError("转录完成但未找到 MD 产出")
    print(f"[转录OK] {md}")

    title = a.title or os.path.basename(md).replace("_提纯版.md", "").replace(".md", "")[:40]
    r = subprocess.run([_PY_MAIN, os.path.join(_STUDIO, "md2ebook.py"), md,
                        "--title", title, "--buyer", a.buyer,
                        "--out", os.path.join(a.out, "book")])
    if r.returncode != 0:
        raise RuntimeError("出书失败")
    print(f"\n[完成] 书稿MD: {md}")


if __name__ == "__main__":
    main()
