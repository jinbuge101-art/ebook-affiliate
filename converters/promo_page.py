# -*- coding: utf-8 -*-
"""推广页生成器：读 promo.json 配置 → 输出书末推广页 HTML 片段。
设计原则：
  1. 配置驱动：客户填什么显示什么，没填的字段自动不渲染（连空位都没有）
  2. 图片 base64 内嵌：二维码/头像直接打进 HTML，保持电子书单文件可携带
  3. 二维码字段支持两种写法：文件路径（自动转 base64）或现成的 data:URL/https URL
用法：
  python promo_page.py promo.json          # 打印 HTML 片段
  python promo_page.py promo.json --out x.html   # 存独立预览页（带完整壳）
配置字段见同目录 promo.example.json，全部可选（至少留一个才有内容）。
"""
import json, os, sys, base64, html as htmllib

BRAND_FALLBACK = {
    "brand": "一人AI共创",
    "tagline": "一个人，用 AI + 自动化，干出一个团队的活",
}

def _img_to_data_uri(path_or_url, base_dir):
    """路径→base64 data URI；已是 URL 则原样返回；不存在返回 None"""
    if not path_or_url:
        return None
    v = str(path_or_url).strip()
    if v.startswith(("http://", "https://", "data:")):
        return v
    p = v if os.path.isabs(v) else os.path.join(base_dir, v)
    if not os.path.exists(p):
        return None
    mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "gif": "image/gif", "webp": "image/webp"}
    ext = os.path.splitext(p)[1].lower().lstrip(".")
    data = base64.b64encode(open(p, "rb").read()).decode()
    return f"data:{mime.get(ext, 'image/png')};base64,{data}"

def _esc(s):
    return htmllib.escape(str(s), quote=True)

def build_promo_html(cfg, base_dir="."):
    """返回推广页正文 HTML 片段（不含 <html> 壳）。无任何可显示字段时返回 ''"""
    brand = cfg.get("brand") or BRAND_FALLBACK["brand"]
    tagline = cfg.get("tagline") or BRAND_FALLBACK["tagline"]

    # ---- 收集可显示项 ----
    blocks = []

    avatar = _img_to_data_uri(cfg.get("avatar"), base_dir)
    intro = cfg.get("intro", "").strip()

    # 卡片网格：每项 = (图标, 标题, 描述, 链接, 二维码图)
    cards = []
    for item in cfg.get("cards", []):
        title = _esc(item.get("title", ""))
        desc = _esc(item.get("desc", ""))
        icon = _esc(item.get("icon", "🔗"))
        link = item.get("link", "")
        qr = _img_to_data_uri(item.get("qr"), base_dir)
        if not (title or desc or qr):
            continue
        cards.append((icon, title, desc, link, qr))

    # 二维码专区（大图居中，适合群二维码/公众号码）
    qr_main = _img_to_data_uri(cfg.get("qr_main"), base_dir)
    qr_main_label = cfg.get("qr_main_label", "").strip()

    cta_text = cfg.get("cta", "").strip()
    footer = cfg.get("footer", "").strip()

    if not any([cards, qr_main, intro, cta_text]):
        return ""  # 客户什么都没提供 → 整页不显示

    # ---- 渲染 ----
    css = """
    .promo-wrap{max-width:760px;margin:0 auto;padding:8px 4px 20px;font-size:15px;line-height:1.8}
    .promo-head{text-align:center;padding:26px 16px 18px;border-radius:14px;
      background:linear-gradient(135deg,#4c1d95 0%,#7c3aed 55%,#a78bfa 100%);color:#fff;margin-bottom:18px}
    .promo-head .avatar{width:74px;height:74px;border-radius:50%;border:3px solid rgba(255,255,255,.85);
      object-fit:cover;margin-bottom:10px;box-shadow:0 4px 14px rgba(0,0,0,.3)}
    .promo-head h2{margin:6px 0 4px;font-size:21px;letter-spacing:1px}
    .promo-head .tag{opacity:.92;font-size:13.5px}
    .promo-intro{padding:2px 6px 12px;color:#444}
    .promo-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px;margin:8px 0 16px}
    .promo-card{border:1px solid #e5e0f5;border-radius:12px;padding:14px;background:#faf9ff;
      display:flex;flex-direction:column;gap:6px;text-decoration:none;color:inherit;transition:.15s}
    a.promo-card:hover{border-color:#a78bfa;box-shadow:0 3px 12px rgba(124,58,237,.15);transform:translateY(-2px)}
    .promo-card .ic{font-size:22px}
    .promo-card .t{font-weight:700;color:#5b21b6}
    .promo-card .d{font-size:12.5px;color:#666}
    .promo-card .mini-qr{width:96px;height:96px;align-self:center;border-radius:8px;border:1px solid #eee;background:#fff;padding:4px}
    .promo-qr-main{text-align:center;margin:14px 0}
    .promo-qr-main img{width:min(240px,60%);border-radius:12px;border:1px solid #e5e0f5;padding:10px;background:#fff}
    .promo-qr-main .lb{font-size:13px;color:#777;margin-top:6px}
    .promo-cta{text-align:center;margin:16px 0 6px}
    .promo-cta .btn{display:inline-block;padding:10px 34px;border-radius:999px;font-size:15px;font-weight:700;
      color:#fff;background:linear-gradient(135deg,#7c3aed,#a855f7);text-decoration:none;box-shadow:0 4px 14px rgba(124,58,237,.35)}
    .promo-footer{text-align:center;font-size:12px;color:#999;margin-top:14px}
    """

    out = [f"<style>{css}</style>", '<div class="promo-wrap">']
    out.append('<div class="promo-head">')
    if avatar:
        out.append(f'<img class="avatar" src="{avatar}" alt="avatar">')
    out.append(f"<h2>{_esc(brand)}</h2>")
    if tagline:
        out.append(f'<div class="tag">{_esc(tagline)}</div>')
    out.append("</div>")

    if intro:
        out.append(f'<div class="promo-intro">{_esc(intro)}</div>')

    if cards:
        out.append('<div class="promo-cards">')
        for icon, title, desc, link, qr in cards:
            inner = [f'<span class="ic">{icon}</span>']
            if title:
                inner.append(f'<span class="t">{title}</span>')
            if desc:
                inner.append(f'<span class="d">{desc}</span>')
            if qr:
                inner.append(f'<img class="mini-qr" src="{qr}" alt="qr">')
            body = "".join(inner)
            if link:
                out.append(f'<a class="promo-card" href="{_esc(link)}" target="_blank">{body}</a>')
            else:
                out.append(f'<div class="promo-card">{body}</div>')
        out.append("</div>")

    if qr_main:
        out.append('<div class="promo-qr-main">')
        out.append(f'<img src="{qr_main}" alt="qr">')
        if qr_main_label:
            out.append(f'<div class="lb">{_esc(qr_main_label)}</div>')
        out.append("</div>")

    if cta_text:
        cta_link = cfg.get("cta_link", "")
        if cta_link:
            out.append(f'<div class="promo-cta"><a class="btn" href="{_esc(cta_link)}" target="_blank">{_esc(cta_text)}</a></div>')
        else:
            out.append(f'<div class="promo-cta"><span class="btn" style="cursor:default">{_esc(cta_text)}</span></div>')

    if footer:
        out.append(f'<div class="promo-footer">{_esc(footer)}</div>')
    out.append("</div>")
    return "\n".join(out)

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python promo_page.py promo.json [--out 预览.html]"); sys.exit(1)
    cfg_path = sys.argv[1]
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    base_dir = os.path.dirname(os.path.abspath(cfg_path))
    frag = build_promo_html(cfg, base_dir)
    if not frag:
        print("[WARN] 配置里没有任何可显示字段，推广页将为空（不插入书籍）")
        sys.exit(0)
    out_arg = None
    if "--out" in sys.argv:
        out_arg = sys.argv[sys.argv.index("--out") + 1]
    if out_arg:
        page = f'<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>推广页预览</title><style>body{{background:#f4f2fb;margin:0;padding:24px 12px}}</style></head><body>{frag}</body></html>'
        with open(out_arg, "w", encoding="utf-8") as f:
            f.write(page)
        print(f"[OK] 预览页已生成: {out_arg}")
    else:
        print(frag)
