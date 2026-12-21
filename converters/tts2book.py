# -*- coding: utf-8 -*-
"""tts2book.py — 书稿 MD → 听书版（出书工作室 ③）

用 edge-tts 把书稿按章节朗读成 mp3，并生成一个 HTML 听书播放器页面
（章节列表 + 单 audio 播放器 + 自动连播）。

用法:
  python tts2book.py <书稿MD> --title 书名 [--out-dir 输出目录] [--voice zh-CN-XiaoxiaoNeural]
"""
import argparse, asyncio, os, re, sys

VOICE_DEFAULT = "zh-CN-XiaoxiaoNeural"


def md_to_text(md_text):
    """去掉 markdown 语法，保留纯文本。"""
    t = re.sub(r"```.*?```", "", md_text, flags=re.S)      # 代码块
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)              # 图片
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)          # 链接留文字
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)                    # 标题井号
    t = re.sub(r"(?m)^>\s*", "", t)                         # 引用
    t = re.sub(r"(?m)^[-*+]\s+", "", t)                     # 列表
    t = re.sub(r"\*\*|__|`|\*", "", t)                      # 强调符
    t = re.sub(r"(?m)^---+\s*$", "", t)                     # 分隔线
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def split_chapters(md_text):
    parts = re.split(r"(?m)^#\s+(.+)$", md_text)
    chapters = []
    for i in range(1, len(parts) - 1, 2):
        chapters.append((parts[i].strip(), parts[i + 1]))
    return chapters


async def synth(text, out_mp3, voice, proxy=None):
    import edge_tts
    kwargs = {}
    if proxy:
        kwargs["proxy"] = proxy
    comm = edge_tts.Communicate(text, voice, **kwargs)
    await comm.save(out_mp3)


def build_player(title, tracks, out_dir):
    """tracks: [(章名, mp3文件名), ...]"""
    items = "\n".join(
        f'<li onclick="play({i})" id="li{i}">{i+1}. {n}</li>'
        for i, (n, _) in enumerate(tracks))
    srcs = ",".join(f'"{f}"' for _, f in tracks)
    names_js = ",".join('"%s"' % n.replace('"', '\\"') for n, _ in tracks)
    html = f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>🎧 {title}</title>
<style>
body{{font-family:system-ui,'Microsoft YaHei',sans-serif;max-width:640px;margin:0 auto;padding:20px;background:#faf7f2;color:#333}}
h1{{font-size:1.4em}}
ul{{list-style:none;padding:0}}
li{{padding:12px 14px;margin:6px 0;background:#fff;border-radius:10px;cursor:pointer;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
li.active{{background:#e8f4ea;font-weight:bold}}
.player{{position:sticky;bottom:0;background:#fff;padding:14px;border-radius:12px;box-shadow:0 -2px 10px rgba(0,0,0,.1);margin-top:20px}}
audio{{width:100%}}
#now{{font-size:.9em;color:#666;margin-bottom:6px}}
</style></head><body>
<h1>🎧 {title}</h1>
<ul>{items}</ul>
<div class="player">
<div id="now">未播放</div>
<audio id="au" controls onended="next()"></audio>
</div>
<script>
var srcs=[{srcs}];
var names=[{names_js}];
var cur=-1;
var au=document.getElementById('au');
function play(i){{cur=i;au.src=srcs[i];au.play();
 document.querySelectorAll('li').forEach(function(x){{x.classList.remove('active')}});
 document.getElementById('li'+i).classList.add('active');
 document.getElementById('now').textContent='▶ '+names[i];}}
function next(){{if(cur+1<srcs.length)play(cur+1);}}
</script>
</body></html>"""
    p = os.path.join(out_dir, "听书播放器.html")
    open(p, "w", encoding="utf-8").write(html)
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--title", default="听书")
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--voice", default=VOICE_DEFAULT)
    ap.add_argument("--proxy", default=os.environ.get("EB_PROXY", ""),
                    help="edge-tts 连微软可能需要代理；不填则直连。国内可用 EB_PROXY 指定")
    a = ap.parse_args()

    md = open(a.src, encoding="utf-8").read()
    chapters = split_chapters(md)
    if not chapters:  # 无章节就当单章
        chapters = [(a.title, md)]

    out_dir = a.out_dir or os.path.join(os.path.dirname(os.path.abspath(a.src)), "听书版")
    os.makedirs(out_dir, exist_ok=True)

    tracks = []
    for i, (name, body) in enumerate(chapters, 1):
        text = md_to_text(body)
        if len(text) < 20:
            continue
        fn = f"chapter_{i:02d}.mp3"
        print(f"[{i}/{len(chapters)}] 合成: {name[:30]} ({len(text)}字)")
        asyncio.run(synth(text, os.path.join(out_dir, fn), a.voice, a.proxy))
        tracks.append((name, fn))

    player = build_player(a.title, tracks, out_dir)
    print(f"[OK] 共 {len(tracks)} 章音频，播放器: {player}")


if __name__ == "__main__":
    main()
