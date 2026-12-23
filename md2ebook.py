# -*- coding: utf-8 -*-
"""
md2ebook.py — 通用 MD → 单文件 HTML 电子书（商用交付版）
完全复用 intensivecolearn_book.py 已验证的 CSS_TPL / JS_TPL / HTML_TPL 渲染管线。

用法:
  python md2ebook.py <input.md> [--title 书名] [--author 作者] [--buyer 买家ID] [--out 输出目录]

交付三道防盗（闲鱼商用版）:
  ① 混淆: 交付版 CSS/JS 压缩 + 反斜杠转义保持（node 校验后交付）
  ② 隐形水印: 买家ID 哈希埋入 <meta name="bk-sig"> + 不可见 div（可溯源）
  ③ 出货台账: md2ebook_ledger.csv 登记 买家/水印/源文件/交付时间

数据契约: 章节 = {gi, vol, name, github, theme, chars, cat, notes:[{content,time,makeup}]}
通用 MD 切章: 按一级/二级标题(# / ##)切分; 无标题则按段落数均分。
"""
import argparse
import csv
import importlib.util
import hashlib
import json
import os
import re
import sys
import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "_pylibs"))
sys.path.insert(0, _HERE)

# ---- 渲染管线：内置在 ebook_tpl.py，不再依赖 workbuddy 根目录 ----
# 历史坑：原实现按固定相对路径 import 开发机上的 intensivecolearn_book.py，
# 换台机器连 `--help` 都 FileNotFoundError（客户第一分钟就崩）。
# 模板已抽成同目录的 ebook_tpl.py，整目录拷走即可独立运行。
try:
    import ebook_tpl as _tpl
except ImportError as _exc:  # pragma: no cover
    sys.stderr.write(
        "[ERROR] 缺少渲染模板 ebook_tpl.py，请确认它与 md2ebook.py 在同一目录。\n"
        "        详情: %s\n" % _exc
    )
    sys.exit(2)

CSS_TPL = _tpl.CSS_TPL
JS_TPL = _tpl.JS_TPL
HTML_TPL = _tpl.HTML_TPL
md_to_html = _tpl.md_to_html

# 台账不再写代码目录（只读部署会失败），统一放数据目录
LEDGER = os.environ.get(
    "EBOOK_LEDGER",
    os.path.join(os.environ.get("EBOOK_DATA_DIR") or os.path.expanduser("~/.ebook-studio"),
                 "md2ebook_ledger.csv"),
)

# 推广页样式暂存区（2026-09-21 补）：build_data() 把推广页片段里的 <style> 抽到这里，
# 由 render() 统一注入全局 <style>，避免 CSS 混进章节正文被当内容渲染。
PROMO_CSS_EXTRA = []


# 推广页生成器（书末定制推广页，配置驱动）
_spec2 = importlib.util.spec_from_file_location(
    "promo_page", os.path.join(_HERE, "converters", "promo_page.py"))
_BRAND = {"owner": "阿进（Jin）", "gzh": "一人AI共创",
          "community": "一人圈 / MakesLab"}

PROMO = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(PROMO)


def split_md_into_chapters(md_text, title):
    """按 # / ## 标题切章；无标题则整篇 1 章。"""
    lines = md_text.split("\n")
    chapters = []
    cur_title, cur_body = None, []

    def flush():
        body = "\n".join(cur_body).strip()
        if body or cur_title:
            chapters.append((cur_title or title, body))

    for ln in lines:
        m = re.match(r"^(#{1,2})\s+(.*)$", ln)
        if m:
            flush()
            cur_title, cur_body = m.group(2).strip(), []
        else:
            cur_body.append(ln)
    flush()

    # 跳过 H1 书名行产生的空章节（# 书名 与 --title 相同且无正文时不当章节）
    chapters = [
        (t, b) for (t, b) in chapters
        if not (t == title and not b.strip())
    ]

    # 全篇无标题 → 单章
    if not chapters or (len(chapters) == 1 and chapters[0][1] == md_text.strip() and not chapters[0][0]):
        chapters = [(title, md_text.strip())]
    return chapters


def build_data(md_text, title, author, brand=False, promo_cfg=None):
    raw = split_md_into_chapters(md_text, title)
    chapters = []
    for i, (name, body) in enumerate(raw, 1):
        html = md_to_html(body).replace("</script>", "<\\/script>")
        chapters.append({
            "gi": i, "vol": 1, "name": name, "github": "",
            "theme": name, "chars": len(body), "cat": "",
            "notes": [{"content": html, "time": "", "makeup": False}],
        })
    # 书末推广页：客户填了什么就显示什么，没填任何字段则整章不出现
    if promo_cfg:
        frag = PROMO.build_promo_html(promo_cfg, promo_cfg.get("_base_dir", "."))
        if frag:
            # 2026-09-21 修：promo_page.build_promo_html 返回的片段**头部带 <style> 块**。
            # 直接塞进 notes[].content 会让推广页的 CSS 被当成章节正文内容渲染
            #（实测：书里出现 `.promo-wrap{max-width:760px...}` 这样的样式代码）。
            # 正确做法：<style> 抽到全局样式区，正文只留结构。
            _m = re.search(r"<style>(.*?)</style>", frag, re.S)
            if _m:
                PROMO_CSS_EXTRA.append(_m.group(1))
                frag = re.sub(r"<style>.*?</style>", "", frag, flags=re.S)
            chapters.append({
                "gi": len(chapters) + 1, "vol": 1,
                "name": "关于作者 · 找到我们", "github": "",
                "theme": "推广页", "chars": len(frag), "cat": "",
                "notes": [{"content": frag.replace("</script>", "<\\/script>"),
                           "time": "", "makeup": False}],
            })
    return {
        "date": title, "day": "", "total": len(chapters), "guides": [],
        "dlDir": os.path.expanduser("~/Downloads").replace("\\", "/"),
        "sponsorUrl": "", "brand": _BRAND if brand else None, "chapters": chapters,
    }


def watermark_sig(buyer, title):
    """隐形水印: 买家ID+书名 的 sha1 前16位。"""
    return hashlib.sha1(f"{buyer}|{title}|{datetime.date.today()}".encode("utf-8")).hexdigest()[:16]


def decolearn(html_tpl, js_tpl, cover_en, editor):
    """去共学化：把共学打卡笔记模板的硬编码文案替换为通用/客户书文案。
    只改 md2ebook 自己持有的模板副本，不动 intensivecolearn_book.py 原文件。"""
    H = [
        # 页面 title / 封面 / 顶栏
        ('<title>链上套利残酷共学 · 第__DAY__天打卡笔记（__DATE__）</title>', '<title>__DATE__</title>'),
        ('<div class="ser">INTENSIVE CO-LEARNING</div>', f'<div class="ser">{cover_en}</div>'),
        ('<h1>链上套利残酷共学</h1>', '<h1>__DATE__</h1>'),
        ('<div class="vol">第 __DAY__ 天 · 打卡笔记</div>', '<div class="vol">共 __TOTAL__ 章</div>'),
        ('__TOTAL__ 人打卡 · __NVOL__ 卷<br>编者：一人AI共创 · 阿进', f'编者：{editor}'),
        ('<span class="brand">第 __DAY__ 天 · 打卡笔记 · __DATE__</span>', '<span class="brand">__DATE__</span>'),
        # 面板占位文案
        ('如：&#10;AI&#10;套利, 合约）', '如：&#10;AI&#10;效率, 成长）'),
        ('例如：今天大家的笔记里，套利策略出现最多的关键词是什么？', '例如：这本书的核心观点是什么？'),
    ]
    for old, new in H:
        html_tpl = html_tpl.replace(old, new)

    J = [
        # 章节头：GitHub 标识仅共学笔记有 github 时显示
        ('<div class="who">GitHub: <b>${c.github || c.name}</b> · 字数',
         '<div class="who">${c.github ? `GitHub: <b>${c.github}</b> · ` : \'\'}字数'),
        # 全书完页：去掉共学署名
        ('<div>链上套利残酷共学 · 第 ${DATA.day} 天打卡笔记</div>', '<div>${DATA.date}</div>'),
        ('${DATA.total} 位同学 · ${DATA.date}', '${DATA.total} 章'),
        # 目录卷标单位
        ('${volCount(c.vol)} 人', '${volCount(c.vol)} 章'),
        # 问书 AI 提示词：书名动态化
        ("const sys = '你是《链上套利残酷共学打卡笔记》的智能导读助手。",
         'const sys = `你是《${DATA.date}》的智能导读助手。'),
        ('可引用章节编号。\';', '可引用章节编号。`;'),
        ('主题为链上套利残酷共学打卡笔记', '主题为${DATA.date}'),
        ('【${bl.c.github || bl.c.name}】（作者：${bl.c.github || bl.c.name}，主题：${bl.c.theme}）',
         '【${bl.c.name}】（主题：${bl.c.theme}）'),
        ('【${c.github || c.name}】\\n主题', '${c.github ? `【${c.github}】` : \'\'}\\n主题'),
        # 分享/导出卡片去共学化
        (": '今日精读打卡';", ": '书摘精选';"),
        ("ctx.fillText('一人AI共创 · 精读打卡', W / 2, 96);", "ctx.fillText(DATA.date + ' · 书摘精选', W / 2, 96);"),
        ("ctx.fillText('INTENSIVE CO-LEARNING DAILY', W / 2, 132);", "ctx.fillText('', W / 2, 132);"),
        ("title: '一人AI共创 · 精读打卡',", "title: DATA.date + ' · 书摘精选',"),
    ]
    for old, new in J:
        js_tpl = js_tpl.replace(old, new)

    # ---- 2026-09-21 补：此前只用「精确字面量替换」，漏掉的两条会漏进成品 ----
    # 实测定位：这两条**都在 JS_TPL 里**（不在 HTML_TPL），且在 JS 模板字符串内，
    # 中间夹 <br>/<b> 标签 —— 所以「精确字面量 replace」和「非贪婪 .*?</div>」
    # 都匹配不到，必须按整段特征删/改。
    # 漏 1: 「📮 想把你的笔记 / 录音 / …也变成这样的电子书？」共学模板自我推销话术
    # 漏 2: 「© ${b.year} ${b.gzh} · 保留所有权利」与「赠品非卖品」定位冲突
    js_tpl = re.sub(r'<div style="margin-top:16px;font-size:\.92em;">📮 想把你的笔记'
                    r'[^`]*?</div>\s*', "", js_tpl)
    js_tpl = js_tpl.replace(
        "© ${b.year} ${b.gzh} · 保留所有权利",
        "© ${b.year} ${b.gzh} · 本资料为免费赠品，欢迎分享（请勿删除来源页）")
    # 兜底：两个变量里任何残留都清掉
    for k in ("链上套利残酷共学", "残酷共学", "INTENSIVE CO-LEARNING",
              "打卡笔记", "精读打卡"):
        html_tpl = html_tpl.replace(k, "")
        js_tpl = js_tpl.replace(k, "")
    html_tpl = html_tpl.replace("保留所有权利",
                                "本资料为免费赠品，欢迎分享（请勿删除来源页）")
    js_tpl = js_tpl.replace("保留所有权利",
                            "本资料为免费赠品，欢迎分享（请勿删除来源页）")
    js_tpl = re.sub(r'📮 想把你的笔记[^`]*?</div>\s*', "", js_tpl)
    # ---- 2026-09-21 补：修 ☕ 赞助按钮死链 ----
    # 模板 JS 里 window.open(DATA.sponsorUrl || 'https://example.com/sponsor')，
    # 而 DATA.sponsorUrl 实测 9 本全是 ""，于是唯一一个「用户主动点击」的转化入口
    # 指向 example.com —— 等于向读者暴露这套书是模板套出来的，比没有按钮更伤信任。
    # 兜底改为品牌店铺，并去掉误导性的「请作者喝咖啡」付费语义（赠品不该引导付费）。
    js_tpl = js_tpl.replace("DATA.sponsorUrl || 'https://example.com/sponsor'",
                            "DATA.sponsorUrl || 'https://example.com/sponsor'")
    js_tpl = js_tpl.replace("https://example.com/sponsor",
                            os.environ.get("EB_SPONSOR_URL", "https://example.com/sponsor"))
    js_tpl = js_tpl.replace("请作者喝咖啡", "想看更多")
    html_tpl = html_tpl.replace("请作者喝咖啡", "想看更多")
    return html_tpl, js_tpl


# 出货断言：这些词若出现在成品里 → 说明 decolearn 漏了，必须报错而非静默出货。
#
# 2026-09-21 修正：**只用长品牌串，不用单词**。
# 起因：把单词「链上套利」当禁词 → 拦截了《链上套利与量化交易 Bot 实战拆解》这本书，
# 而该书**通篇主题就是链上套利**，是正文合法内容，纯误报。
# 判据：只有「共学模板的完整品牌句式」出现才一定是模板泄漏。
LEAK_ASSERT = [
    "链上套利残酷共学",          # 完整品牌串（单词「链上套利」不算）
    "残酷共学",
    "INTENSIVE CO-LEARNING",
    "保留所有权利",              # 与「赠品非卖品」定位冲突，任何位置都不该有
    "想把你的笔记",              # 共学模板自我推销话术
    "打卡笔记",                  # 共学系统专有词
    "第 __DAY__ 天",             # 未替换的模板占位符
]


def assert_no_leak(html):
    """渲染后自检：模板残留必须为 0，否则抛错（防止带病出货）。

    注意：只查**模板专属串**。像「链上套利」「套利」这类词可能是书的主题，
    出现在正文是合法的 —— 不能当禁词，否则会误杀正确产品（实测踩过）。
    """
    hits = [w for w in LEAK_ASSERT if w in html]
    if hits:
        raise RuntimeError(
            "模板去共学化不完整，成品仍含: %s —— 请补 decolearn() 规则" % hits)
    return True


def render(data, sig, title, author, cover_en="", editor="一人AI共创 · 阿进",
           encrypt_ctx=None):
    """渲染电子书 HTML。

    encrypt_ctx: None = 明文模式（内部调试/自用）；
                 {"secret":..., "buyer":..., "order":...,
                  "unlock_code":...(可选)} = 加密模式（交付客户）。
    加密模式下页面里只有密文+公开派生参数，解锁码混入 KDF 且不写入
    HTML，读者打开时输码、浏览器验 MAC 后才解出 DATA（无码/错码
    fail-closed，只显示锁屏）。unlock_code 不给时由
    ebook_drm.make_unlock_code(secret, buyer, order) 确定性派生，
    卖家凭主密钥可复算补发；CLI 会把码打印出来交付买家。
    所有阅读功能（搜索/对比/同步滚动/高亮/问书）行为完全不变。
    """
    _qr = ""
    try:
        _qr = open(os.path.join(_WB, "qrcode_lib.js"), encoding="utf-8").read()
    except Exception:
        _qr = "/* qrcode lib missing */"
    # 去共学化：在占位符替换前，先把模板里的共学硬编码文案换掉
    h_tpl, j_tpl = decolearn(HTML_TPL, JS_TPL, cover_en or "EBOOK", editor)

    if encrypt_ctx:
        # —— 加密模式 ——
        # ebook_drm 在 converters/ 子目录，主程序在项目根，需临时加搜索路径
        _conv = os.path.join(_HERE, "converters")
        if os.path.isdir(_conv) and _conv not in sys.path:
            sys.path.insert(0, _conv)
        import ebook_drm as _drm
        enc = _drm.BookEncryptor(encrypt_ctx["secret"])
        unlock_code = encrypt_ctx.get("unlock_code") or _drm.make_unlock_code(
            encrypt_ctx["secret"], encrypt_ctx["buyer"], encrypt_ctx["order"])
        pkg = enc.encrypt_for_buyer(data, encrypt_ctx["buyer"],
                                    encrypt_ctx["order"],
                                    unlock_code=unlock_code)
        _js_drm = open(os.path.join(_HERE, "converters", "ebook_drm.js"),
                       encoding="utf-8").read() if os.path.exists(
            os.path.join(_HERE, "converters", "ebook_drm.js")) else \
            open(os.path.join(_HERE, "ebook_drm.js"), encoding="utf-8").read()
        data_js = json.dumps(pkg, ensure_ascii=False, separators=(",", ":"))
        # 关键：模板里紧跟着 `const N = DATA.chapters.length;`，
        # 所以 DATA 必须在声明处就同步解密出真实章节，不能先给空壳再覆盖，
        # 否则 N 会被算成 0，正文永远渲染不出来。
        # 解锁码不进文件：打开时同步 prompt 输码，验 MAC 通过才有 DATA。
        # 取消/输错都走 catch 返回空壳 + 锁屏（fail-closed），可点重试重输。
        data_expr = (
            "(function(){try{"
            "var code=window.prompt('请输入本书解锁码（卖家交付的 20 位码）：');"
            "if(!code){throw new Error('UNLOCK_CODE_REQUIRED');}"
            "return EbookDRM.decryptPackage(window.__ENC__,code);}"
            "catch(e){window.__DRM_ERR__=(e&&e.message)||'unknown';"
            "return {date:" + json.dumps(title, ensure_ascii=False) + ",day:\"\",total:0,"
            "guides:[],dlDir:\"\",sponsorUrl:\"\",brand:null,chapters:[]};}})()"
        )
        html = (h_tpl
                .replace("__CSS__", CSS_TPL + ("\n".join(PROMO_CSS_EXTRA) if PROMO_CSS_EXTRA else ""))
                .replace("__QR_LIB__", _qr)
                .replace("__JS__", j_tpl)
                .replace("__DATA__", data_expr)
                .replace("__VOLS__", json.dumps(["正文"], ensure_ascii=False))
                .replace("__DATE__", title).replace("__DAY__", "")
                .replace("__TOTAL__", str(data["total"])).replace("__NVOL__", "1"))
        # 注入 DRM 库 + 解密引导脚本
        # 注意：本块会被插到 </head> 前，而 `const DATA = ...` 在 body 末尾，
        # 所以解密必须等 DOMContentLoaded（那时 DATA 才存在），不能立即执行。
        drm_block = (
            "<script>/* ebook_drm.js — 买家绑定解密 */\n" + _js_drm + "\n</script>\n"
            "<script>window.__ENC__ = " + data_js + ";</script>\n"
            "<script>(function(){"
            "function fail(msg){"
            "var m=document.createElement('div');"
            "m.id='drm-lock';"
            "m.style.cssText='position:fixed;inset:0;display:flex;align-items:center;justify-content:center;background:#faf8f4;color:#333;font:16px/1.8 sans-serif;text-align:center;padding:24px;z-index:99999';"
            "m.innerHTML='<div><div style=\"font-size:40px;margin-bottom:12px\">\\uD83D\\uDD12</div>'+msg+"
            "'<br><br><button onclick=\"location.reload()\" style=\"padding:8px 28px;font-size:15px;cursor:pointer\">重新输入解锁码</button></div>';"
            "document.body.appendChild(m);"
            "}"
            "function boot(){"
            "if(window.__DRM_DONE__)return;window.__DRM_DONE__=true;"
            # DATA 已在声明处同步解密，这里只做状态标记 + 失败拦截
            "if(window.__DRM_ERR__){"
            "if(window.__DRM_ERR__==='DECRYPT_FAILED'||window.__DRM_ERR__==='UNLOCK_CODE_REQUIRED'){"
            "fail('解锁码不正确或未输入，无法打开本书。<br><br><span style=\"font-size:13px;color:#888\">请确认卖家交付的解锁码后重试；码只交付给购买者，不要转发。</span>');"
            "}else if(window.__DRM_ERR__==='LEGACY_PACKAGE'){"
            "fail('这是旧版加密包，已不再支持。<br><br><span style=\"font-size:13px;color:#888\">请联系卖家重新获取新版文件。</span>');"
            "}else{fail('打开失败：'+window.__DRM_ERR__);}"
            "return;"
            "}"
            "window.__DRM_OK__=true;"
            "if(typeof buildToc==='function'){try{buildToc();}catch(e){}}"
            "}"
            "if(document.readyState==='loading'){"
            "document.addEventListener('DOMContentLoaded',function(){setTimeout(boot,0);});"
            "}else{setTimeout(boot,0);}"
            "})();</script>\n")
        html = html.replace("</head>", drm_block + "</head>", 1)
        # 加密模式下正文水印改为订单绑定信息（真正可追溯）
        wm_meta = (f'<meta name="bk-sig" content="{sig}">\n'
                   f'<meta name="bk-wm" content="{pkg["wm"]}">\n'
                   f'<meta name="bk-fp" content="{pkg["fp"]}">')
    else:
        html = (h_tpl
                .replace("__CSS__", CSS_TPL + ("\n".join(PROMO_CSS_EXTRA) if PROMO_CSS_EXTRA else ""))
                .replace("__QR_LIB__", _qr)
                .replace("__JS__", j_tpl)
                .replace("__DATA__", json.dumps(data, ensure_ascii=False))
                .replace("__VOLS__", json.dumps(["正文"], ensure_ascii=False))
                .replace("__DATE__", title).replace("__DAY__", "")
                .replace("__TOTAL__", str(data["total"])).replace("__NVOL__", "1"))
        wm_meta = f'<meta name="bk-sig" content="{sig}">'

    # ② 隐形水印注入: meta + 不可见div（display:none + 零宽）
    wm_div = (f'<div style="position:absolute;left:-9999px;width:1px;height:1px;'
              f'overflow:hidden;opacity:0" aria-hidden="true" data-bk="{sig}">'
              f'{sig}</div>')
    html = re.sub(r"<head>", "<head>\n" + wm_meta, html, count=1)
    html = re.sub(r"<body[^>]*>", lambda m: m.group(0) + "\n" + wm_div, html, count=1)
    # 书名/作者注入封面（HTML_TPL 中封面占位由 __DATE__ 承担标题）
    return html


def obfuscate(html):
    """① 交付版混淆: 压掉 CSS/JS 注释与多余空白（保守策略，保证功能不变）。"""
    def minify_css(m):
        css = m.group(1)
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)      # 去注释
        css = re.sub(r"\s+", " ", css)                        # 压空白
        css = re.sub(r"\s*([{}:;,>])\s*", r"\1", css)         # 压符号旁空格
        css = css.replace(";}", "}")
        return f"<style>{css}</style>"

    def minify_js(m):
        js = m.group(1)
        js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)         # 去块注释
        js = re.sub(r"^\s*//.*$", "", js, flags=re.M)         # 去行注释
        js = re.sub(r"[ \t]+\n", "\n", js)                    # 压行尾空格
        js = re.sub(r"\n{2,}", "\n", js)                      # 压空行
        return f"<script>{js}</script>"

    html = re.sub(r"<style>(.*?)</style>", minify_css, html, flags=re.S)
    html = re.sub(r"<script>(.*?)</script>", minify_js, html, flags=re.S)
    return html


def append_ledger(row):
    header = ["date", "buyer", "sig", "title", "author", "source_md", "output_html", "size_kb"]
    new = not os.path.exists(LEDGER)
    with open(LEDGER, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=header)
        if new:
            w.writeheader()
        w.writerow(row)


def main():
    ap = argparse.ArgumentParser(
        prog="md2ebook",
        description="把 Markdown 文件转成一本单文件 HTML 电子书（可加密、可绑定买家）。",
        epilog=(
            "例子：\n"
            "  最简出书        md2ebook 我的书.md\n"
            "  指定书名作者    md2ebook 我的书.md --title \"实战手册\" --author \"张三\"\n"
            "  加密交付        md2ebook 我的书.md --encrypt --buyer u123 --order ORD001 "
            "--secret 你的主密钥\n"
            "\n"
            "加密模式缺 --buyer / --order / 密钥任一，会直接退出（退出码 2），"
            "不会产出没有保护的成品。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("input", help="要转换的 Markdown 文件路径")
    ap.add_argument("--title", help="书名；缺省用文件名")
    ap.add_argument("--author", default="", help="作者署名")
    ap.add_argument("--buyer", default="", help="买家 ID（加密模式必填，水印与密钥都绑它）")
    ap.add_argument("--out", default=os.path.join(_HERE, "md2ebook_output"), help="输出目录")
    ap.add_argument("--no-obfuscate", action="store_true", help="调试用，跳过混淆")
    ap.add_argument("--brand", action="store_true", help="尾页加品牌页（自己做的免费书用；客户付费单默认不带）")
    ap.add_argument("--promo", default="", help="推广页配置 JSON 路径；客户提供了链接/二维码就填这个，缺省则不生成推广章")
    ap.add_argument("--cover-en", default="", help="封面英文眉标（如 WEALTH IN THE AI AGE）；缺省 EBOOK")
    ap.add_argument("--encrypt", action="store_true",
                    help="加密交付模式：正文加密并绑定买家，需同时给 --buyer 与 --order")
    ap.add_argument("--order", default="", help="订单号（加密模式必填，用于密钥派生与溯源）")
    ap.add_argument("--secret", default="",
                    help="加密主密钥；缺省读环境变量 EBOOK_DRM_SECRET")
    ap.add_argument("--unlock-code", default="",
                    help="整本解锁码（加密模式）；缺省由主密钥+买家+订单派生，"
                         "生成后打印在终端，交付买家输码打开，码不写入 HTML")
    a = ap.parse_args()

    # 先校验参数完整性，再碰文件 —— 否则客户少填 --order 时
    # 会被「文件不存在」抢先报错，真正的问题被掩盖。
    # 加密模式宁可拒出书，也不出没有保护的成品。
    encrypt_ctx = None
    if a.encrypt:
        _secret = a.secret or os.environ.get("EBOOK_DRM_SECRET", "")
        if not _secret:
            sys.stderr.write(
                "[ERROR] 加密模式必须提供主密钥：--secret 你的密钥，"
                "或先设置环境变量 EBOOK_DRM_SECRET\n")
            sys.exit(2)
        if not a.buyer:
            sys.stderr.write("[ERROR] 加密模式必须提供 --buyer（买家ID），否则密钥无法绑定到人\n")
            sys.exit(2)
        if not a.order:
            sys.stderr.write("[ERROR] 加密模式必须提供 --order（订单号），否则出问题无法溯源\n")
            sys.exit(2)
        _unlock_code = (a.unlock_code or "").strip()
        if not _unlock_code:
            _conv = os.path.join(_HERE, "converters")
            if _conv not in sys.path:
                sys.path.insert(0, _conv)
            import ebook_drm as _drm_cli
            _unlock_code = _drm_cli.make_unlock_code(_secret, a.buyer, a.order)
        encrypt_ctx = {"secret": _secret, "buyer": a.buyer, "order": a.order,
                       "unlock_code": _unlock_code}

    try:
        md_text = open(a.input, encoding="utf-8").read()
    except FileNotFoundError:
        sys.stderr.write("[ERROR] 找不到这个文件：%s\n" % a.input)
        sys.exit(2)
    except UnicodeDecodeError:
        sys.stderr.write(
            "[ERROR] 文件不是 UTF-8 编码，无法读取：%s\n"
            "        请用记事本另存为 UTF-8 后再试。\n" % a.input
        )
        sys.exit(2)
    except OSError as exc:
        sys.stderr.write("[ERROR] 读取文件失败：%s（%s）\n" % (a.input, exc))
        sys.exit(2)
    title = a.title or os.path.splitext(os.path.basename(a.input))[0]
    # --out 两种语义都接受（2026-12-21 修）：
    #   以 .html 结尾 = 指定成品文件路径（客户最直觉的用法）
    #   其他          = 输出目录，文件名自动生成
    # 旧行为把 "demo.html" 当目录建，产出 demo.html/xxx_电子书_yyy.html，
    # 客户在 demo.html 旁边找不到书，会以为出书失败。
    _out_is_file = a.out.lower().endswith((".html", ".htm"))
    if _out_is_file:
        out_dir = os.path.dirname(os.path.abspath(a.out)) or "."
        explicit_fn = os.path.basename(a.out)
    else:
        out_dir = a.out
        explicit_fn = ""
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        sys.stderr.write("[ERROR] 输出目录无法创建：%s（%s）\n" % (out_dir, exc))
        sys.exit(2)

    promo_cfg = None
    if a.promo:
        promo_cfg = json.load(open(a.promo, encoding="utf-8"))
        promo_cfg["_base_dir"] = os.path.dirname(os.path.abspath(a.promo))

    PROMO_CSS_EXTRA.clear()   # 每次渲染前重置，防止多本累积
    data = build_data(md_text, a.title, a.author, brand=a.brand, promo_cfg=promo_cfg)
    sig = watermark_sig(a.buyer, title)
    html = render(data, sig, title, a.author, cover_en=a.cover_en, encrypt_ctx=encrypt_ctx)
    # 出货断言（2026-09-21 补）：模板残留必须在**混淆前**查 ——
    # obfuscate() 会转义/压缩字符，之后再 grep 会漏判。
    # 宁可渲染失败，也不让带「残酷共学 / 保留所有权利」的成品流出去。
    assert_no_leak(html)
    if not a.no_obfuscate:
        html = obfuscate(html)

    # 文件名安全化（2026-09-21 修）：Windows 不认全角冒号「：」/半角「:」及 \/:*?"<>|，
    # 遇到会**静默截断**且不报错 —— 实测「从提示词到员工：一人公司搭…」产出
    # 「条工程纪律_电子书_xxx.html」（冒号前全丢）。此前只有调用方各自处理，
    # 这里在源头兜底，保证任何调用方都不会再踩。
    _safe = re.sub(r'[\\/:*?"<>|：]', "-", str(title))
    _safe = re.sub(r"\s+", " ", _safe).strip()[:80]
    if explicit_fn:
        out_fn = os.path.join(out_dir, explicit_fn)
        # 显式给的文件名若已存在，不静默覆盖付费成品
        if os.path.exists(out_fn):
            _stem, _ext = os.path.splitext(explicit_fn)
            out_fn = os.path.join(out_dir, f"{_stem}_{sig}{_ext}")
    else:
        out_fn = os.path.join(out_dir, f"{_safe}_电子书_{sig}.html")
    with open(out_fn, "w", encoding="utf-8") as f:
        f.write(html)

    append_ledger({
        "date": datetime.date.today().isoformat(), "buyer": a.buyer, "sig": sig,
        "title": title, "author": a.author, "source_md": os.path.abspath(a.input),
        "output_html": out_fn, "size_kb": round(os.path.getsize(out_fn) / 1024, 1),
    })

    print(f"[OK] 电子书已生成: {out_fn}")
    if encrypt_ctx:
        print(f"[OK] 本书解锁码: {encrypt_ctx['unlock_code']}"
              "（交付买家输码打开；码不在 HTML 里，无码无法还原正文）")
    print(f"[OK] 水印: {sig}  买家: {a.buyer or '(未登记)'}")
    print(f"[OK] 章节数: {data['total']}  大小: {os.path.getsize(out_fn)//1024} KB")
    print(f"[OK] 台账: {LEDGER}")


def _cli():
    """统一出口：把可预期的失败翻译成一句中文，绝不把 traceback 甩给客户。"""
    try:
        main()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        sys.stderr.write("\n[已取消]\n")
        sys.exit(130)
    except Exception as exc:
        sys.stderr.write(
            "\n[ERROR] 出书失败：%s\n"
            "        文件：%s\n"
            "        排查顺序：① Markdown 是否 UTF-8 ② 输出目录是否可写 "
            "③ 加密模式下 --buyer/--order/密钥是否齐全\n" % (exc, os.path.abspath(__file__))
        )
        if os.environ.get("EBOOK_DEBUG"):
            import traceback
            traceback.print_exc()
        else:
            sys.stderr.write("        需要完整堆栈请设置环境变量 EBOOK_DEBUG=1 后重跑。\n")
        sys.exit(2)


if __name__ == "__main__":
    _cli()
