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
from commercialize import split_chapters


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


def build(source, book, edition, access, key):
    """仅采集正文标题及其后的章节，插图须预先内联。逐项显式指定权限。"""
    ends = list(re.finditer(r"</body\s*>", source, re.I))
    if not ends:
        raise ValueError("缺少正文结束标记")
    source = source[:ends[-1].start()]
    chapters = split_chapters(source)
    if (not book or not edition or not chapters or len(chapters) != len(access)
            or set(access) - {"free", "paid"}):
        raise ValueError("请逐章指定 free 或 paid")
    items = []
    for index, _, start, end in chapters:
        mode = access[index-1]
        aad = _encode(["ebook-v2", book, edition, len(chapters), index, mode])
        chapter_key = secrets.token_bytes(32)
        items.append([mode, _seal(key, chapter_key, b"key:" + aad),
                      _seal(chapter_key, source[start:end].encode(), b"html:" + aad)])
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
