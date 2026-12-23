"""服务端在线版。独立内容密钥，浏览器只取单章，不发包、不发密钥。"""
from __future__ import annotations

import argparse
import base64
import html
import json
from pathlib import Path
import re
import secrets

import activation_v2
from commercialize import _extract_data, _is_encrypted_book, split_chapters


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _seal(key, data, aad):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    return base64.b64encode(nonce + AESGCM(key).encrypt(nonce, data, aad)).decode("ascii")


def _open(key, encoded, aad):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(encoded, validate=True)
    try:
        return AESGCM(key).decrypt(raw[:12], raw[12:], aad)
    except InvalidTag:
        raise ValueError("章节校验失败") from None


def _render_data_chapters(source):
    """md2ebook 产物：正文在 const DATA 的 chapters[].notes[].content 里，
    DOM 里的 h1/h2 全是「目录/搜索/关注」等 UI 面板标题（JS 运行时才渲染正文）。
    按 split_chapters 切 DOM 只会切出 UI 碎片、切不到一章正文（P0-2），
    所以这里从 _extract_data 取真实章节逐章渲染成 HTML 片段。

    返回 [章节HTML, ...]；源文件不是 md2ebook 产物（无 DATA）时返回 None，
    交回 build() 走普通 HTML 的标题切割。DATA 在但读不出/结构不对一律
    fail-closed 抛错，绝不退回 UI 碎片切割静默产出错书。
    """
    data = _extract_data(source)
    if data is None:
        # _extract_data 对带 __ENC__/decryptPackage 的书一律返回 None，
        # 但商业版（章节锁）DATA 仍是明文、只是锁定章被 scrub 成占位。
        # 直解析一次 JSON 字面量，让下面的 locked 检查给出准确报错；
        # 全本加密书的 DATA 是解密表达式，没有 JSON 字面量可解析。
        match = re.search(r"const\s+DATA\s*=\s*(?=\{)", source)
        if match:
            try:
                data, _ = json.JSONDecoder().raw_decode(source[match.end():])
            except json.JSONDecodeError:
                data = None
        if data is None:
            if _is_encrypted_book(source):
                raise ValueError("这是全本加密书，正文在密文里，无法生成在线版；请用未加密的明文书")
            if re.search(r"const\s+DATA\s*=", source):
                raise ValueError("DATA 数据块解析失败，无法生成在线版（不是完整的 md2ebook 产物？）")
            return None
    chapters = data.get("chapters")
    if not isinstance(chapters, list) or not chapters:
        raise ValueError("DATA 里没有任何章节，无法生成在线版")
    rendered = []
    for index, chapter in enumerate(chapters, start=1):
        if not isinstance(chapter, dict):
            raise ValueError(f"第 {index} 章结构损坏，无法生成在线版")
        # access 按数组顺序逐章对应；gi 与顺序不一致时 free/paid 会错位
        # （付费章可能被标成免费），宁可停机让卖家核对，也不猜。
        gi = chapter.get("gi")
        if gi is not None and gi != "":
            try:
                gi_number = int(gi)
            except (TypeError, ValueError):
                raise ValueError(f"第 {index} 章章号 gi={gi!r} 不是整数") from None
            if gi_number != index:
                raise ValueError(
                    f"章节顺序与章号不一致：第 {index} 条的 gi={gi_number}，"
                    "逐章权限会错位，请先核对源文件")
        if chapter.get("locked"):
            raise ValueError(
                f"第 {index} 章已被商业化切割锁定，正文不在源文件里；"
                "请用未切割的明文书生成在线版")
        notes = chapter.get("notes")
        if not isinstance(notes, list) or not notes:
            raise ValueError(f"第 {index} 章没有正文（notes 为空）")
        parts = []
        for note in notes:
            if not isinstance(note, dict) or not isinstance(note.get("content"), str):
                raise ValueError(f"第 {index} 章正文结构损坏")
            if "__ebook-locked" in note["content"]:
                raise ValueError(
                    f"第 {index} 章正文已被替换成付费占位；请用未切割的明文书生成在线版")
            when = note.get("time")
            if isinstance(when, str) and when.strip():
                label = when.strip() + (" · 补卡" if note.get("makeup") else "")
                parts.append(f'<div class="t">{html.escape(label)}</div>')
            parts.append(note["content"])
        body = "\n".join(parts)
        if not re.sub(r"<[^>]+>", "", body).strip():
            raise ValueError(f"第 {index} 章正文为空，拒绝生成空章")
        name = chapter.get("name")
        title = name.strip() if isinstance(name, str) and name.strip() else f"第 {index} 章"
        rendered.append(f"<h1>{html.escape(title)}</h1>\n{body}")
    return rendered


def build(source, book, edition, access, key):
    """逐章密封正文，插图须预先内联。逐项显式指定权限。

    md2ebook 产物从 DATA 渲染真实章节（见 _render_data_chapters）；
    普通 HTML（无 DATA）才按正文 h1/h2 切割。
    """
    rendered = _render_data_chapters(source)
    if rendered is None:
        ends = list(re.finditer(r"</body\s*>", source, re.I))
        if not ends:
            raise ValueError("缺少正文结束标记")
        source = source[:ends[-1].start()]
        rendered = [source[start:end]
                    for _, _, start, end in split_chapters(source)]
    if (not book or not edition or not rendered or len(rendered) != len(access)
            or set(access) - {"free", "paid"}):
        raise ValueError(
            f"请逐章指定 free 或 paid（本书共 {len(rendered)} 章，"
            f"收到 {len(access)} 项权限）")
    items = []
    for index, chapter_html in enumerate(rendered, start=1):
        mode = access[index-1]
        aad = _encode(["ebook-v2", book, edition, len(rendered), index, mode])
        chapter_key = secrets.token_bytes(32)
        items.append([mode, _seal(key, chapter_key, b"key:" + aad),
                      _seal(chapter_key, chapter_html.encode(), b"html:" + aad)])
    return _encode(items)


def chapter(root, filename, book, edition, number, key, allowed):
    path = (root / filename).resolve()
    if not filename or not path.is_relative_to(root.resolve()):
        raise ValueError("无效书籍路径")
    items = json.loads(path.read_bytes())
    if type(number) is not int or not 1 <= number <= len(items):
        raise ValueError("无此章节")
    mode, wrapped, ciphertext = items[number-1]
    if mode != "free" and (mode != "paid" or not allowed):
        raise PermissionError("请先兑换")
    aad = _encode(["ebook-v2", book, edition, len(items), number, mode])
    chapter_key = _open(key, wrapped, b"key:" + aad)
    body = _open(chapter_key, ciphertext, b"html:" + aad)
    return {"ok": True, "html": body.decode(), "count": len(items)}


def page(book, title):
    return """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>在线阅读</title>
<style>
body{margin:auto;padding:1rem;max-width:54rem;font:16px/1.7 system-ui;color:#1c2845}
button,input{font:inherit;padding:.35rem;border:1px solid #a9b6ca;border-radius:.4rem}
button{background:#174777;color:white;cursor:pointer}iframe{width:100%%;height:65vh;border:0}
form{display:flex;gap:.4rem;flex-wrap:wrap}#msg{color:#932b15}
</style>
<body data-book="%s"><h1>%s</h1>
<form id="unlock" autocomplete="off">
<input id="order" aria-label="订单号" placeholder="订单号" required>
<input id="code" type="password" aria-label="激活码" maxlength="16" placeholder="16 位激活码">
<button>兑换并阅读</button></form>
<p id="msg" role="status"></p>
<button id="prev">上一章</button> <span id="position"></span> <button id="next">下一章</button>
<button id="close">清空阅读页</button>
<iframe id="chapter" sandbox title="正文"></iframe>
<script>
const el=id=>document.getElementById(id);
let n=1, epoch=0;
function clearPage(){
  epoch++; el('chapter').srcdoc=''; el('code').value=''; el('msg').textContent='';
}
async function request(path,data){
  const resp=await fetch('/api/'+path,{method:'POST',cache:'no-store',
    headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  if(!resp.ok) throw new Error(resp.status===429?'尝试次数过多，请稍后重试':'未获授权或章节校验失败，请核对订单和激活码');
  return resp.json();
}
async function read(number,code){
  clearPage(); const current=epoch;
  const order_ref=el('order').value.trim(), book_key=document.body.dataset.book;
  try {
    if(code) await request('redeem',{order_ref,code});
    const result=await request('chapter',{order_ref,book_key,number});
    if(current!==epoch) return;
    n=number;
    el('position').textContent=n+' / '+result.count;
    el('prev').disabled=n<=1; el('next').disabled=n>=result.count;
    el('chapter').srcdoc='<meta http-equiv="Content-Security-Policy" content="default-src \\'none\\'; img-src data:; style-src \\'unsafe-inline\\'"><style>img{max-width:100%%}body{line-height:1.9}</style>'+result.html;
  } catch(err) {
    if(current===epoch){n=number;el('msg').textContent=err.message;el('prev').disabled=n<=1;}
  }
}
el('unlock').onsubmit=e=>{e.preventDefault();read(n,el('code').value)};
el('next').onclick=()=>read(n+1);el('prev').onclick=()=>read(Math.max(1,n-1));
el('close').onclick=()=>{clearPage();el('order').value='';};
try{const saved=localStorage.getItem('ebook_order:'+document.body.dataset.book);
if(saved&&!el('order').value)el('order').value=saved;}catch(e){}
window.addEventListener('pagehide',clearPage);read(1);
</script></body></html>""" % (html.escape(book, quote=True), html.escape(title))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="生成服务器私有章节包，禁止置于静态目录")
    p.add_argument("source", type=Path)
    p.add_argument("out", type=Path)
    for name in ("book", "edition", "access", "content-key", "activation-key"):
        p.add_argument("--" + name, required=True)
    args = p.parse_args()
    key = activation_v2.load_key(args.content_key)
    if secrets.compare_digest(key, activation_v2.load_key(args.activation_key)):
        p.error("内容和激活密钥必须独立")
    payload = build(args.source.read_text(encoding="utf-8"), args.book, args.edition,
                    args.access.split(","), key)
    with args.out.open("xb") as stream:
        stream.write(payload)
