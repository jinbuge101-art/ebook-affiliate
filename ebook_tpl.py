# -*- coding: utf-8 -*-
"""内置渲染管线（CSS / JS / HTML 三套模板 + markdown 转换）。

这些模板原先放在 workbuddy 根目录的 intensivecolearn_book.py 里，
导致 md2ebook.py 换一台机器就 FileNotFoundError（连 --help 都崩）。
内置进来后，ebook-studio 可以整目录拷走独立运行。

模板本身是字符串常量，不含业务逻辑；不要在这里写 import 或函数。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "_pylibs"))

try:
    import markdown
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "缺少依赖 markdown。请先运行：pip install markdown\n"
        "（若已装虚拟环境，请确认用的是该环境的 python）"
    ) from exc

MD = markdown.Markdown(extensions=["fenced_code", "tables", "nl2br", "sane_lists"],
                       output_format="html5")


def md_to_html(text):
    """Markdown → HTML。复用同一个 Markdown 实例并 reset，保持与原管线一致。"""
    MD.reset()
    return MD.convert(text)


CSS_TPL = """
  :root { --fs:100%; }
  body[data-theme="paper"] { --paper:#faf8f4; --ink:#2b2b2b; --sub:#8a8a8a; --line:#e8e4dd; --accent:#8b5a2b; --card:#f1ece2; --codebg:#efe9df; --codeink:#7a3d10; }
  body[data-theme="sepia"] { --paper:#f4efe3; --ink:#3d3831; --sub:#8b7f6a; --line:#e3dbc9; --accent:#9a5b1d; --card:#ece4d2; --codebg:#e6ddc9; --codeink:#7a3d10; }
  body[data-theme="night"] { --paper:#1e1e1e; --ink:#d6d6d6; --sub:#8a8a8a; --line:#3a3a3a; --accent:#d4a96a; --card:#2a2a2a; --codebg:#333333; --codeink:#e8b46a; }
  body[data-font="serif"] { font-family:"Georgia","Songti SC","STSong","Noto Serif SC",serif; }
  body[data-font="kai"]   { font-family:"Kaiti SC","STKaiti","KaiTi","楷体",serif; }
  body[data-font="sans"]  { font-family:"PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif; }
  * { box-sizing:border-box; margin:0; padding:0; }
  a { color:inherit; text-decoration:none; }
  html { scroll-behavior:smooth; }
  body { background:var(--paper); color:var(--ink); font-size:var(--fs); line-height:1.9; transition:background .3s,color .3s; }
  body::after { content:""; position:fixed; inset:0; pointer-events:none; z-index:5; opacity:.04; mix-blend-mode:multiply;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='2'/%3E%3C/filter%3E%3Crect width='120' height='120' filter='url(%23n)'/%3E%3C/svg%3E"); }
  body[data-theme="night"]::after { opacity:.02; mix-blend-mode:screen; }
  body[data-immersive="on"] #topbar, body[data-immersive="on"] #bottombar, body[data-immersive="on"] #drawerBtn { opacity:0; pointer-events:none; }
  body[data-immersive="on"].hover-top #topbar, body[data-immersive="on"].hover-bottom #bottombar { opacity:1; pointer-events:auto; }

  /* ===== 封面 ===== */
  #cover { position:fixed; inset:0; z-index:100; display:flex; flex-direction:column; align-items:center; justify-content:center;
    background:linear-gradient(160deg,var(--paper) 0%,var(--card) 100%); cursor:pointer; transition:opacity .6s; }
  #cover.hide { opacity:0; pointer-events:none; }
  #cover .book { width:min(420px,86vw); padding:52px 44px; border-radius:4px 14px 14px 4px; text-align:center; position:relative;
    background:linear-gradient(135deg,var(--card),var(--paper)); border:1px solid var(--line);
    box-shadow:0 24px 60px rgba(0,0,0,.18), inset 6px 0 12px rgba(0,0,0,.05); }
  #cover .book::before { content:""; position:absolute; left:10px; top:8px; bottom:8px; width:3px; border-radius:2px;
    background:linear-gradient(180deg,transparent,rgba(139,90,43,.35),transparent); }
  #cover .ser { letter-spacing:6px; color:var(--sub); font-size:.85em; margin-bottom:16px; }
  #cover h1 { font-size:2em; letter-spacing:4px; margin-bottom:8px; }
  #cover .vol { display:inline-block; margin:14px 0 6px; padding:4px 18px; border:1px solid var(--accent); color:var(--accent);
    border-radius:20px; font-size:.9em; letter-spacing:2px; }
  #cover .meta { color:var(--sub); font-size:.85em; margin-top:10px; line-height:2; }
  #cover .open { margin-top:26px; color:var(--accent); font-size:.95em; letter-spacing:3px; animation:pulse 2s infinite; }
  @keyframes pulse { 0%,100%{opacity:.5} 50%{opacity:1} }

  /* ===== 顶栏 ===== */
  #topbar { position:fixed; top:0; left:0; right:0; z-index:90; background:color-mix(in srgb,var(--paper) 88%,transparent);
    backdrop-filter:blur(8px); border-bottom:1px solid var(--line); transition:opacity .3s; }
  #progress { height:3px; background:transparent; }
  #progress i { display:block; height:100%; width:0%; background:var(--accent); transition:width .3s; }
  #tools { display:flex; align-items:center; gap:6px; padding:7px 14px; flex-wrap:nowrap; overflow-x:auto; scrollbar-width:none; }
  #tools::-webkit-scrollbar { display:none; }
  #tools .brand { font-size:.85em; letter-spacing:1px; color:var(--sub); margin-right:auto; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .tbtn { border:1px solid var(--line); background:var(--card); color:var(--ink); border-radius:6px; padding:3px 9px;
    font-size:.78em; cursor:pointer; font-family:inherit; transition:all .2s; }
  .tbtn:hover { border-color:var(--accent); color:var(--accent); }
  .tbtn.on { border-color:var(--accent); color:var(--accent); background:color-mix(in srgb,var(--accent) 12%,var(--paper)); }
  body.no-scroll { overflow:hidden; }

  /* ===== 目录抽屉 ===== */
  #drawerBtn { position:fixed; left:16px; bottom:76px; z-index:60; width:38px; height:38px; border-radius:50%;
    border:1px solid var(--line); background:var(--card); color:var(--ink); font-size:1.05em; cursor:pointer;
    box-shadow:0 4px 14px rgba(0,0,0,.1); transition:all .2s; font-family:inherit; }
  #drawerBtn:hover { border-color:var(--accent); color:var(--accent); transform:scale(1.06); }
  #drawer { position:fixed; top:0; bottom:0; right:0; width:min(340px,86vw); z-index:92; background:var(--paper);
    border-left:1px solid var(--line); transform:translateX(105%); transition:transform .32s cubic-bezier(.4,0,.2,1);
    display:flex; flex-direction:column; box-shadow:-10px 0 30px rgba(0,0,0,.08); }
  #drawer.open { transform:none; }
  #drawer .dh { padding:18px 20px 12px; border-bottom:1px solid var(--line); display:flex; align-items:center; }
  #drawer .dh h2 { font-size:1em; letter-spacing:4px; color:var(--accent); margin-right:auto; }
  #drawer .dh button { border:none; background:none; color:var(--sub); font-size:1.3em; cursor:pointer; font-family:inherit; }
  #drawer .db { flex:1; overflow-y:auto; padding:10px 14px 40px; font-size:.85em; }
  #drawer .vlabel { margin:14px 0 5px; color:var(--accent); font-size:.78em; letter-spacing:2px; cursor:pointer; user-select:none; }
  #drawer .clabel { margin:8px 0 3px; padding-left:10px; color:var(--sub); font-size:.72em; letter-spacing:1px;
    border-left:3px solid var(--accent); cursor:pointer; user-select:none; }
  #drawer .ditem { display:grid; grid-template-columns:auto 1fr auto; align-items:center; gap:8px; width:100%; text-align:left; background:none; border:none; border-left:2px solid transparent;
    color:var(--ink); padding:6px 10px; border-radius:4px; cursor:pointer; font-family:inherit; font-size:.88em; }
  #drawer .ditem:hover { background:var(--card); }
  #drawer .ditem.cur { border-left-color:var(--accent); color:var(--accent); background:var(--card); }
  #drawer .ditem .gi { flex-shrink:0; color:var(--sub); font-size:.8em; letter-spacing:1px; }
  #drawer .ditem .th { min-width:0; line-height:1.5; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
  #drawer .ditem .author { flex-shrink:0; font-size:.85em; }
  #mask { position:fixed; inset:0; z-index:91; background:rgba(0,0,0,.35); opacity:0; pointer-events:none; transition:opacity .3s; }
  #mask.show { opacity:1; pointer-events:auto; }
  /* ===== 搜索面板 ===== */
  #searchPanel { position:fixed; top:0; right:0; bottom:0; width:min(430px,92vw); z-index:93; background:var(--paper);
    border-left:1px solid var(--line); display:flex; flex-direction:column; transform:translateX(100%); transition:transform .3s;
    box-shadow:-8px 0 24px rgba(0,0,0,.15); }
  #searchPanel.show { transform:translateX(0); }
  #searchPanel .sp-head { display:flex; align-items:center; gap:8px; padding:12px 16px; border-bottom:1px solid var(--line); }
  #searchPanel .sp-head h2 { font-size:1em; letter-spacing:2px; color:var(--accent); flex-shrink:0; }
  #searchPanel #spInput { flex:1; min-width:0; padding:8px 12px; border:1px solid var(--line); border-radius:8px;
    background:var(--card); color:var(--ink); font-size:.95em; font-family:inherit; outline:none; }
  #searchPanel #spInput:focus { border-color:var(--accent); }
  #searchPanel .sp-head button { border:none; background:none; color:var(--sub); font-size:1.2em; cursor:pointer; font-family:inherit; }
  #searchPanel .sp-body { flex:1; overflow-y:auto; padding:8px 10px 30px; }
  #searchPanel .sp-body .empty { color:var(--sub); text-align:center; padding:30px 0; font-size:.9em; }
  #searchPanel .sp-item { display:flex; gap:10px; align-items:flex-start; width:100%; text-align:left; background:none; border:none; border-left:2px solid transparent;
    padding:8px 10px; border-radius:6px; cursor:pointer; font-family:inherit; color:var(--ink); }
  #searchPanel .sp-item .ck { flex-shrink:0; margin-top:3px; cursor:pointer; display:flex; }
  #searchPanel .sp-item .ck input { width:16px; height:16px; accent-color:var(--accent); cursor:pointer; }
  #searchPanel .sp-item .spc { flex:1; min-width:0; }
  #searchPanel .sp-item:hover { background:var(--card); }
  #searchPanel .sp-item .r1 { font-size:.8em; color:var(--sub); margin-bottom:2px; }
  #searchPanel .sp-item .r1 b { color:var(--accent); }
  #searchPanel .sp-item .r2 { font-size:.88em; line-height:1.5; }
  #searchPanel .sp-item .r2 mark { background:transparent; color:var(--accent); font-weight:700; }
  #searchPanel .sp-item .r3 { font-size:.75em; color:var(--sub); margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  #searchPanel .sp-foot { padding:8px 16px; border-top:1px solid var(--line); color:var(--sub); font-size:.8em; display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  #searchPanel .sp-foot b { color:var(--accent); }
  #searchPanel .sp-batch { display:inline-flex; gap:4px; }
  #searchPanel .sp-batch button { border:1px solid var(--line); background:var(--card); color:var(--sub); border-radius:10px;
    padding:1px 8px; font-size:.78em; cursor:pointer; font-family:inherit; }
  #searchPanel .sp-batch button:hover { border-color:var(--accent); color:var(--accent); }
  #searchPanel #cmpBtn { border:1px solid var(--accent); background:var(--accent); color:#fff; border-radius:12px;
    padding:3px 12px; font-size:.85em; cursor:pointer; font-family:inherit; margin-left:auto; }
  #searchPanel #cmpBtn:disabled { opacity:.4; cursor:not-allowed; border-color:var(--line); background:var(--card); color:var(--sub); }
  #searchPanel .sp-foot #cmpBtn:hover { background:color-mix(in srgb,var(--accent) 12%,var(--paper)); }
  #searchPanel .sp-foot #cmpBtn:disabled { opacity:.4; cursor:default; }
  /* 对比视图 */
  #cmpView { position:fixed; inset:0; z-index:94; background:var(--paper); display:flex; flex-direction:column; }
  #cmpView.hidden { display:none; }
  #cmpView .cv-head { display:flex; align-items:center; gap:12px; padding:14px 22px; border-bottom:1px solid var(--line); }
  #cmpView .cv-head h2 { font-size:1.05em; letter-spacing:3px; color:var(--accent); flex-shrink:0; }
  #cmpView .cv-head span { color:var(--sub); font-size:.85em; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  #cmpView .cv-head .cv-export { border:1px solid var(--accent); background:var(--paper); color:var(--accent); border-radius:14px;
    padding:4px 14px; cursor:pointer; font-family:inherit; font-size:.82em; flex-shrink:0; }
  #cmpView .cv-head .cv-export:hover { background:color-mix(in srgb,var(--accent) 12%,var(--paper)); }
  #cmpView .cv-head #cmpClose { margin-left:auto; border:1px solid var(--line); background:var(--card); color:var(--ink);
    border-radius:6px; padding:4px 14px; cursor:pointer; font-family:inherit; }
  #cmpView .cv-body { flex:1; overflow:auto; display:grid; grid-template-columns:repeat(auto-fit,minmax(300px,1fr));
    gap:18px; padding:22px; align-items:start; }
  #cmpView .cmp-card { border:1px solid var(--line); border-radius:10px; padding:18px 20px; background:var(--card);
    max-height:calc(100vh - 110px); overflow-y:auto; font-size:.92em; line-height:1.85; }
  #cmpView .cmp-card h3 { font-size:1em; letter-spacing:1px; margin-bottom:8px; }
  #cmpView .cmp-card .cmp-open { margin-left:8px; border:1px solid var(--accent); color:var(--accent); background:transparent;
    border-radius:10px; padding:2px 10px; cursor:pointer; font-family:inherit; font-size:.72em; vertical-align:middle; }
  #cmpView .cmp-card .cmp-open:hover { background:color-mix(in srgb,var(--accent) 12%,var(--paper)); }
  #cmpView .cmp-card .cmp-meta { font-size:.78em; color:var(--sub); margin-bottom:12px; line-height:1.8; }
  #cmpView .cmp-card .cmp-meta .cat { display:inline-block; border:1px solid var(--accent); color:var(--accent);
    border-radius:10px; padding:0 8px; margin-right:6px; }
  #cmpView .cmp-card .note { margin-bottom:12px; }
  #cmpView .cmp-card .note .t { font-size:.72em; color:var(--sub); margin-bottom:2px; }
  #cmpView .cmp-card .note .body { word-break:break-word; }
  #cmpView .cmp-card .note .body pre { white-space:pre-wrap; background:var(--codebg); padding:8px 10px; border-radius:6px; overflow-x:auto; }
  #cmpView .cv-head #cmpSync.cmp-on { background:var(--accent); color:var(--paper); }
  /* ===== 导出位置提示 toast ===== */
  #dlToast { position:fixed; left:50%; bottom:76px; transform:translateX(-50%); z-index:100; max-width:min(560px,92vw);
    background:var(--card); border:1px solid var(--accent); border-radius:12px; padding:10px 16px;
    display:flex; gap:10px; align-items:center; box-shadow:0 6px 24px rgba(0,0,0,.14); font-size:.85em; }
  #dlToast.hidden { display:none; }
  /* ===== 关注输入框（多行 textarea） ===== */
  #kvPanel .sp-head { flex-wrap:wrap; gap:8px; }
  #kvPanel #kvInput { width:100%; min-height:76px; resize:vertical; font:inherit; font-size:.95em; line-height:1.6;
    border:1px solid var(--line); border-radius:10px; padding:8px 10px; background:var(--card); color:var(--ink); outline:none; }
  #kvPanel #kvInput:focus { border-color:var(--accent); }
  /* ===== 目录搜索 ===== */
  #drawer .dbf { padding:10px 14px 0; }
  /* 目录抽屉内悬浮 到顶/到底 箭头 */
  #dgoBar { position:absolute; right:10px; bottom:22px; z-index:95; display:flex; flex-direction:column; gap:6px; }
  #dgoBar button { width:34px; height:34px; border-radius:50%; border:1px solid var(--line); background:var(--card);
                   color:var(--accent); font-size:13px; cursor:pointer; box-shadow:0 2px 8px rgba(0,0,0,.15); opacity:.9; }
  #dgoBar button:hover { opacity:1; transform:scale(1.06); }
  #dgoBar button:disabled { opacity:.3; cursor:default; transform:none; }
  #drawer .dbf input { width:100%; font:inherit; font-size:.92em; border:1px solid var(--line); border-radius:10px;
    padding:7px 10px; background:var(--card); color:var(--ink); outline:none; }
  #drawer .dbf input:focus { border-color:var(--accent); }
  /* ===== 代码块复制按钮 ===== */
  pre { position:relative; }
  .cpy-code { position:absolute; top:6px; right:6px; z-index:2; border:1px solid var(--line); background:var(--card);
    color:var(--sub); border-radius:8px; padding:3px 9px; font-size:.72em; cursor:pointer; opacity:0; transition:opacity .2s; font-family:inherit; }
  pre:hover .cpy-code { opacity:1; }
  .cpy-code:hover { color:var(--accent); border-color:var(--accent); }
  /* ===== 分享卡片弹层 ===== */
  #shareModal { position:fixed; inset:0; z-index:96; background:rgba(0,0,0,.45); display:flex; align-items:center; justify-content:center; }
  #shareModal.hidden { display:none; }
  #shareBox { background:var(--card); border-radius:16px; padding:16px; width:min(560px,94vw); max-height:92vh; overflow:auto; box-shadow:0 12px 40px rgba(0,0,0,.25); }
  #shareCanvas { width:100%; border-radius:10px; background:#F4EFE3; }
  #shareActs { display:flex; gap:10px; margin-top:12px; flex-wrap:wrap; }
  #shareActs button { flex:1; min-width:120px; border:none; border-radius:10px; padding:10px 0; background:var(--accent); color:var(--paper); cursor:pointer; font-size:.9em; font-family:inherit; }
  #dlToast #dlMsg { word-break:break-all; color:var(--ink); }
  #dlToast #dlCopyPath { flex:0 0 auto; border:1px solid var(--accent); color:var(--accent); background:transparent;
    border-radius:8px; padding:4px 10px; cursor:pointer; font-size:.85em; }
  #dlToast #dlCopyPath:hover { background:var(--accent); color:var(--paper); }
  /* ===== 关注词面板 ===== */
  #kvPanel { position:fixed; top:52px; right:0; bottom:0; width:min(430px,92vw); z-index:93; background:var(--paper);
    border-left:1px solid var(--line); display:flex; flex-direction:column; transform:translateX(100%); transition:transform .3s;
    box-shadow:-8px 0 24px rgba(0,0,0,.15); }
  #kvPanel.show { transform:translateX(0); }
  #kvPanel .kv-tip { font-size:.8em; color:var(--sub); line-height:1.7; background:var(--card); border:1px dashed var(--line);
    border-radius:8px; padding:10px 12px; margin:4px 2px 12px; }
  #kvPanel .kv-chips { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:14px; }
  #kvPanel .kv-chip { display:inline-flex; align-items:center; gap:6px; border:1px solid var(--accent); color:var(--accent);
    background:color-mix(in srgb,var(--accent) 8%,var(--paper)); border-radius:14px; padding:3px 8px 3px 12px; font-size:.85em; }
  #kvPanel .kv-chip button { border:none; background:none; color:var(--accent); cursor:pointer; font-size:1em; padding:0 2px; font-family:inherit; }
  #kvPanel .kv-empty { color:var(--sub); font-size:.82em; margin-bottom:10px; }
  #kvPanel .kv-actions { display:flex; gap:10px; }
  #kvPanel .kv-actions button { border:1px solid var(--accent); background:var(--paper); color:var(--accent); border-radius:12px;
    padding:6px 16px; font-size:.9em; cursor:pointer; font-family:inherit; flex:1; }
  #kvPanel .kv-actions button:hover { background:color-mix(in srgb,var(--accent) 12%,var(--paper)); }
  #kvPanel .kv-actions button.kv-on { background:var(--accent); color:#fff; }
  #kvPanel .kv-actions button.kv-off { background:var(--paper); color:var(--accent); }
  #kvPanel .kv-actions button:disabled { opacity:.4; cursor:not-allowed; }
  mark.kw { background:rgba(255,193,7,.35); color:inherit; border-bottom:1px solid rgba(224,168,0,.7); border-radius:2px;
    padding:0 1px; box-decoration-break:clone; -webkit-box-decoration-break:clone; }
  /* ===== 问书（AI 答疑）面板 ===== */
  #qaPanel { position:fixed; top:52px; right:0; bottom:0; width:min(480px,94vw); z-index:94; background:var(--paper);
    border-left:1px solid var(--line); display:flex; flex-direction:column; transform:translateX(100%); transition:transform .3s;
    box-shadow:-8px 0 24px rgba(0,0,0,.15); }
  #qaPanel.show { transform:translateX(0); }
  #qaPanel .qa-sub { font-size:.78em; color:var(--sub); margin-left:auto; margin-right:8px; }
  #qaPanel .qa-tip { font-size:.8em; color:var(--sub); line-height:1.7; background:var(--card); border:1px dashed var(--line);
    border-radius:8px; padding:10px 12px; margin:4px 2px 12px; }
  #qaPanel #qaInput { width:100%; min-height:72px; resize:vertical; font:inherit; font-size:.95em; line-height:1.6;
    border:1px solid var(--line); border-radius:10px; padding:8px 10px; background:var(--card); color:var(--ink); outline:none; }
  #qaPanel #qaInput:focus { border-color:var(--accent); }
  #qaPanel .qa-actions { display:flex; align-items:center; gap:10px; margin:10px 0 14px; flex-wrap:wrap; }
  #qaPanel #qaAsk { border:none; background:var(--accent); color:#fff; border-radius:12px; padding:7px 20px;
    font-size:.92em; cursor:pointer; font-family:inherit; }
  #qaPanel #qaAsk:disabled { opacity:.5; cursor:not-allowed; }
  #qaPanel .qa-key-line { font-size:.78em; color:var(--sub); display:inline-flex; align-items:center; gap:4px; }
  #qaPanel #qaKey { font-size:.82em; padding:4px 8px; border:1px solid var(--line); border-radius:8px; background:var(--card); color:var(--ink); outline:none; }
  #qaPanel #qaKey:focus { border-color:var(--accent); }
  #qaPanel .qa-mini { font-size:.78em; border:1px solid var(--line); background:var(--card); color:var(--ink); border-radius:8px; padding:3px 10px; cursor:pointer; font-family:inherit; }
  #qaPanel .qa-mini:hover { border-color:var(--accent); color:var(--accent); }
  #qaPanel .qa-ans { flex:1; overflow-y:auto; font-size:.9em; line-height:1.8; }
  #qaPanel .qa-ans .qa-q { color:var(--sub); font-size:.85em; margin-bottom:6px; }
  #qaPanel .qa-ans .qa-a { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; white-space:pre-wrap; word-break:break-word; }
  #qaPanel .qa-ans .qa-a.error { border-color:#d33; color:#c33; }
  #qaPanel .qa-ans .qa-load { color:var(--sub); font-size:.85em; padding:8px 2px; }
  /* 速览视图 */
  #kvView { position:fixed; inset:0; z-index:94; background:var(--paper); display:flex; flex-direction:column; }
  #kvView.hidden { display:none; }
  #kvView .kv-body { flex:1; overflow-y:auto; padding:22px 26px 60px; max-width:860px; width:100%; margin:0 auto; }
  #kvView .kv-sec { margin-bottom:26px; }
  #kvView .kv-sec h3 { font-size:1.05em; color:var(--accent); letter-spacing:1px; margin-bottom:4px; border-bottom:1px solid var(--line); padding-bottom:8px; }
  #kvView .kv-sec .kv-n { font-size:.78em; color:var(--sub); margin-bottom:12px; }
  #kvView .kvd-item { border:1px solid var(--line); border-left:3px solid var(--accent); border-radius:8px; background:var(--card);
    padding:10px 14px; margin-bottom:10px; cursor:pointer; display:flex; gap:10px; align-items:flex-start; }
  #kvView .kvd-item:hover { border-color:var(--accent); }
  #kvView .kvd-item .kvd-cb { margin-top:4px; accent-color:var(--accent); flex:0 0 auto; cursor:pointer; }
  #kvView .kvd-item .kvd-body { flex:1 1 auto; display:block; }
  #kvView .kvd-item .kvd-meta { font-size:.76em; color:var(--sub); margin-bottom:4px; display:block; }
  #kvView .kvd-item .kvd-meta b { color:var(--accent); }
  #kvView .kvd-item .kvd-ctx { font-size:.9em; line-height:1.9; word-break:break-word; display:block; }
  #kvView .kvd-item .kvd-ctx mark.kw { background:rgba(255,214,0,.4); color:var(--ink); font-weight:700; padding:0 1px; border-radius:2px; }
  mark.kw { background:rgba(255,214,0,.4); color:var(--ink); font-weight:700; padding:0 1px; border-radius:2px; box-shadow:0 1px 0 rgba(224,168,0,.6); }  /* 关注词高亮：黄色荧光底，比划线(mark.hl)更实 */
  /* ===== 章节类别徽标 ===== */
  .chapter h2 .cat-badge { display:inline-block; font-size:.5em; font-weight:400; color:var(--accent);
    border:1px solid var(--accent); border-radius:12px; padding:2px 10px; margin-left:12px; letter-spacing:2px; vertical-align:middle; }
  .chapter .ch-actions { margin:2px 0 10px; display:flex; gap:8px; }
  .chapter .ch-act { border:1px solid var(--line); background:var(--card); color:var(--sub); border-radius:12px;
    padding:2px 12px; font-size:.75em; cursor:pointer; font-family:inherit; transition:all .2s; }
  .chapter .ch-act:hover { border-color:var(--accent); color:var(--accent); }
  .chapter .ch-act.done { border-color:var(--accent); color:var(--accent); background:color-mix(in srgb,var(--accent) 12%,var(--paper)); }
  mark.hl { background:rgba(255,214,0,.35); color:inherit; padding:0 1px; border-radius:2px; }
  .vol-guide { background:var(--card); border:1px solid var(--line); border-left:4px solid var(--accent);
    border-radius:10px; padding:18px 22px; margin:26px 0 34px; font-size:.95em; line-height:1.9; }
  .vol-guide h3 { font-size:1em; letter-spacing:3px; color:var(--accent); margin-bottom:10px; }
  .vol-guide p { color:var(--ink); }

  /* ===== 翻阅模式 ===== */
  #pageview { padding:96px 18vw 60px; min-height:100vh; display:none; }
  body[data-mode="page"] #pageview { display:block; }
  body[data-mode="page"] #scrollview { display:none; }
  .page { max-width:720px; margin:0 auto; padding:40px 30px; background:var(--paper); border-radius:2px;
    box-shadow:0 1px 3px rgba(0,0,0,.04); animation:fadeUp .5s ease; }
  @keyframes fadeUp { from { opacity:0; transform:translateY(14px); } to { opacity:1; transform:none; } }
  .page.leave { animation:fadeOut .35s ease forwards; }
  @keyframes fadeOut { to { opacity:0; transform:translateY(-10px); } }
  #clickL,#clickR { position:fixed; top:0; bottom:0; width:10vw; z-index:40; cursor:pointer; }
  #clickL { left:0; } #clickR { right:0; }
  #clickL::after,#clickR::after { content:""; position:absolute; top:50%; width:10px; height:10px; border-top:2px solid var(--sub); border-left:2px solid var(--sub); opacity:0; transition:opacity .2s; }
  #clickL::after { left:2vw; transform:rotate(-45deg); }
  #clickR::after { right:2vw; transform:rotate(135deg); }
  #clickL:hover::after,#clickR:hover::after { opacity:.6; }

  /* ===== 悬浮回顶/到底箭头（翻阅+滚动通用，Obsidian 式位置记忆） ===== */
  #goBar { position:fixed; right:20px; bottom:92px; z-index:88; display:none; flex-direction:column; gap:8px; }
  #goBar button { width:42px; height:42px; border-radius:50%; border:1px solid var(--line); background:var(--card); color:var(--accent);
    font-size:17px; cursor:pointer; box-shadow:0 2px 10px rgba(0,0,0,.12); opacity:.85; transition:.2s; line-height:1; }
  #goBar button:hover { opacity:1; transform:scale(1.06); }
  #goBar button:disabled { opacity:.28; cursor:default; transform:none; }
  .cmp-nav { margin-left:8px; white-space:nowrap; }
  .cmp-nav button { border:1px solid var(--line); background:var(--card); color:var(--sub); width:27px; height:27px; border-radius:7px;
    cursor:pointer; font-size:13px; line-height:1; margin-left:4px; transition:.2s; }
  .cmp-nav button:hover { color:var(--accent); border-color:var(--accent); }

  /* ===== 滚动模式 ===== */
  #scrollview { display:flex; max-width:1200px; margin:0 auto; padding-top:90px; }
  body[data-mode="scroll"] #scrollview { display:flex; }
  nav.toc { position:sticky; top:90px; align-self:flex-start; width:230px; flex-shrink:0; height:calc(100vh - 110px);
    overflow-y:auto; padding:10px 12px 40px 20px; border-right:1px solid var(--line); font-size:.82em; }
  nav.toc h2 { font-size:.9em; letter-spacing:2px; margin-bottom:10px; color:var(--accent); }
  nav.toc .vlabel { margin:12px 0 4px; color:var(--sub); font-size:.78em; letter-spacing:1px; cursor:pointer; user-select:none; }
  nav.toc .clabel { margin:6px 0 2px; padding-left:10px; color:var(--sub); font-size:.7em; letter-spacing:1px;
    border-left:3px solid var(--accent); cursor:pointer; user-select:none; }
  nav.toc a { display:grid; grid-template-columns:auto 1fr auto; align-items:center; gap:8px; color:var(--ink); text-decoration:none; padding:4px 8px; border-radius:4px;
    border-left:2px solid transparent; font-size:.86em; }
  nav.toc a:hover { background:var(--card); }
  nav.toc a.cur { border-left-color:var(--accent); color:var(--accent); background:var(--card); }
  nav.toc a .gi { color:var(--sub); font-size:.8em; letter-spacing:1px; }
  nav.toc a .th { min-width:0; line-height:1.5; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
  nav.toc a .author { font-size:.85em; }
  main.scroll-main { flex:1; min-width:0; padding:10px 46px 140px; }
  .vol-head { margin:30px 0 6px; font-size:1.3em; color:var(--accent); border-bottom:2px solid var(--accent); padding-bottom:6px; letter-spacing:2px; }
  .skeleton { color:var(--sub); font-style:italic; padding:26px 0; text-align:center; }

  /* ===== 章节 ===== */
  article.chapter { margin:30px 0 50px; }
  .page article.chapter { margin:0; }
  article.chapter h2 { font-size:1.5em; margin-bottom:4px; }
  article.chapter h2 .gi { color:var(--sub); font-weight:normal; font-size:.72em; margin-right:12px; letter-spacing:2px; }
  .who { color:var(--sub); font-size:.9em; margin-bottom:8px; }
  .who b { color:var(--ink); }
  .theme { background:var(--card); border-left:3px solid var(--accent); padding:6px 14px; margin:8px 0 18px; font-size:.95em; border-radius:0 6px 6px 0; }
  .ch-end { text-align:center; color:var(--sub); font-size:.8em; letter-spacing:6px; margin:30px 0 10px; }
  .note { margin:16px 0 6px; }
  .note .t { color:var(--sub); font-size:.78em; margin-bottom:6px; letter-spacing:1px; }
  .note .body { word-break:break-word; }
  .note .body > p:first-of-type::first-letter { float:left; font-size:3.1em; line-height:.82; padding:4px 8px 0 0; color:var(--accent); font-weight:700; }
  .note .body p { margin:8px 0; }
  .note .body strong { font-weight:700; color:var(--ink); background:linear-gradient(transparent 62%, color-mix(in srgb,var(--accent) 30%,transparent) 62%); padding:0 2px; }
  .note .body em { font-style:italic; }
  .note .body h1,.note .body h2,.note .body h3,.note .body h4 { font-weight:700; margin:18px 0 6px; line-height:1.5; color:var(--ink); }
  .note .body h1 { font-size:1.22em; border-bottom:1px solid var(--line); padding-bottom:4px; }
  .note .body h2 { font-size:1.14em; } .note .body h3 { font-size:1.06em; } .note .body h4 { font-size:1em; }
  .note .body ul,.note .body ol { margin:6px 0 6px 26px; }
  .note .body li { margin:3px 0; } .note .body li::marker { color:var(--accent); }
  .note .body code { font-family:"Consolas","SF Mono",monospace; font-size:.86em; background:var(--codebg); border-radius:4px; padding:1px 5px; color:var(--codeink); }
  .note .body pre { background:#2b2b2b; color:#e8e8e8; padding:14px 18px; border-radius:8px; overflow-x:auto; margin:10px 0; font-size:.84em; line-height:1.6; }
  .note .body pre code { background:none; color:inherit; padding:0; font-size:inherit; }
  .note .body blockquote { border-left:3px solid var(--accent); background:var(--card); padding:8px 16px; margin:10px 0; border-radius:0 6px 6px 0; }
  .note .body blockquote p { margin:4px 0; }
  .note .body table { border-collapse:collapse; margin:10px 0; width:100%; font-size:.9em; }
  .note .body th { background:var(--card); font-weight:700; }
  .note .body th,.note .body td { border:1px solid var(--line); padding:6px 12px; text-align:left; }
  .note .body tr:nth-child(even) { background:color-mix(in srgb,var(--card) 50%,transparent); }
  .note .body hr { border:none; border-top:1px dashed var(--line); margin:16px 0; }
  .note .body a { color:var(--accent); text-decoration:underline; }
  .note .body img { max-width:100%; border-radius:6px; }

  /* ===== 底栏 ===== */
  #bottombar { position:fixed; left:0; right:0; bottom:0; z-index:90; display:flex; align-items:center; justify-content:center; gap:16px;
    padding:8px 16px; background:color-mix(in srgb,var(--paper) 90%,transparent); backdrop-filter:blur(8px); border-top:1px solid var(--line); font-size:.8em; color:var(--sub); transition:opacity .3s; }
  #bottombar .pos { min-width:190px; text-align:center; }
  #bottombar .navbtn { border:1px solid var(--line); background:var(--card); color:var(--ink); border-radius:6px; padding:3px 16px; cursor:pointer; font-family:inherit; font-size:.85em; }
  #bottombar .navbtn:hover:not(:disabled) { border-color:var(--accent); color:var(--accent); }
  #bottombar .navbtn:disabled { opacity:.3; cursor:default; }

  /* ===== 书末页 ===== */
  .the-end { text-align:center; padding:70px 20px; }
  .the-end .fin { font-size:2.4em; letter-spacing:12px; color:var(--accent); margin-bottom:20px; }
  .the-end .brand { font-size:.9em; color:var(--sub); line-height:2.2; margin-top:30px; }
  .the-end .brand b { color:var(--ink); }

  /* ===== 打印 ===== */
  @media print {
    #cover,#topbar,#bottombar,#clickL,#clickR,#drawer,#drawerBtn,#mask,body::after { display:none !important; }
    body { background:#fff !important; }
    #pageview { padding:0; display:block !important; }
    .page { box-shadow:none; max-width:none; padding:0; margin:0 0 30px; break-after:page; animation:none !important; }
    #scrollview { display:block !important; padding-top:0; }
    nav.toc { display:none !important; }
    main.scroll-main { padding:0; }
    .skeleton { display:none; }
    .note .body pre { white-space:pre-wrap; }
  }
  @media (max-width:900px) {
    #pageview { padding:96px 4vw 70px; }
    #clickL,#clickR { width:7vw; }
    #scrollview { flex-direction:column; padding-top:100px; }
    nav.toc { width:100%; height:auto; position:static; border-right:none; border-bottom:1px solid var(--line); max-height:200px; }
    main.scroll-main { padding:10px 18px 130px; }
    /* M1 移动端：对比视图窄屏单列堆叠（auto-fit 退化），头部换行不挤 */
    #cmpView .cv-head { flex-wrap:wrap; gap:8px; padding:10px 12px; }
    #cmpView .cv-head h2 { width:100%; }
    #cmpView .cv-body { grid-template-columns:1fr; padding:12px; gap:12px; }
    #cmpView .cmp-card { max-height:56vh; }
  }
"""

JS_TPL = """
const DATA = __DATA__;
const VOL_NAMES = __VOLS__;
const N = DATA.chapters.length;
const $ = s => document.querySelector(s);

/* ---- 持久状态 ---- */
const store = {
  get(k, d) { try { const v = localStorage.getItem('icl_' + k); return v === null ? d : JSON.parse(v); } catch(e){ return d; } },
  set(k, v) { try { localStorage.setItem('icl_' + k, JSON.stringify(v)); } catch(e){} }
};
const state = { mode: 'page', chapter: Math.min(store.get('chapter',0), N-1),
                theme: store.get('theme','paper'), fs: store.get('fs',0), font: store.get('font','serif') };
/* 默认打开 = 翻阅（单页渲染，10+ 天内容滚动卡）；用户手动切滚动仅本次会话有效 */

/* ---- 主题 / 字号 / 字体 ---- */
function applyTheme(t) { document.body.dataset.theme = t; document.querySelectorAll('.tbtn.theme').forEach(b => b.classList.toggle('on', b.dataset.t === t)); }
function applyFs(d) { state.fs = Math.max(-6, Math.min(6, state.fs + d)); document.documentElement.style.setProperty('--fs', (100 + state.fs*6) + '%'); updateFsBtns(); }
function updateFsBtns() { $('#fsm').disabled = state.fs <= -6; $('#fsp').disabled = state.fs >= 6; }
function applyFont(f) { state.font = f; document.body.dataset.font = f; document.querySelectorAll('.tbtn.font').forEach(b => b.classList.toggle('on', b.dataset.f === f)); }

/* ---- 章节 HTML ---- */
function mins(c) { return Math.max(1, Math.round(c.chars / 300)); }
function volGuideHTML(volIdx) {
  const g = DATA.guides && DATA.guides[volIdx];
  if (!g) return '';
  return `<div class="vol-guide"><h3>${VOL_NAMES[volIdx]} · 导读</h3><p>${g}</p></div>`;
}
function chapterHTML(c) {
  const notes = c.notes.map(n => `<div class="note"><div class="t">${n.time}${n.makeup?' · 补卡':''}</div><div class="body">${n.content}</div></div>`).join('');
  return `<article class="chapter" id="ch-${c.gi}">
    <h2><span class="gi">第 ${c.gi} 章</span>${c.name}${c.cat?`<span class="cat-badge">${c.cat}</span>`:''}</h2>
    <div class="ch-actions"><button class="ch-act" data-copy="${c.gi}" title="复制本篇全文">📋 复制</button><button class="ch-act" data-export="${c.gi}" title="导出本篇为 Markdown">⬇ 导出</button></div>
    <div class="who">GitHub: <b>${c.github || c.name}</b> · 字数 ${c.chars} · 约 ${mins(c)} 分钟</div>
    <div class="theme">主题：${c.theme}</div>${notes}
    <div class="ch-end">— 第 ${c.gi} 章 完 —</div></article>`;
}
function theEndHTML() {
  const b = DATA.brand;
  const brandBlock = b ? `
    <div class="brand" style="margin-top:26px;padding-top:22px;border-top:1px dashed var(--line);text-align:center;line-height:2;">
      <div style="color:var(--sub);font-size:.85em;letter-spacing:2px;margin-bottom:10px;">—— 本 书 ——</div>
      <div style="font-size:1.05em;">由 <b>${b.owner}</b> 与 AI 共同整理制作</div>
      <div style="color:var(--sub);font-size:.9em;margin-top:8px;">一个人 + AI + 自动化 = 一个团队的产出</div>
      <div style="margin-top:16px;font-size:.92em;">📮 想把你的笔记 / 录音 / 聊天记录 / 文章也变成这样的电子书？<br>微信搜索公众号「<b>${b.gzh}</b>」联系 <b>${b.owner}</b></div>
      <div style="color:var(--sub);font-size:.82em;margin-top:14px;">社群：${b.community} ｜ 海外：${b.overseas}<br>© ${b.year} ${b.gzh} · 保留所有权利</div>
    </div>` : '';
  return `<article class="chapter the-end" id="the-end">
    <div class="fin">全 书 完</div>
    <div>链上套利残酷共学 · 第 ${DATA.day} 天打卡笔记</div>
    <div style="color:var(--sub);font-size:.9em;margin-top:10px;">${DATA.total} 位同学 · ${DATA.date}</div>${brandBlock}</article>`;
}

/* ---- 目录(抽屉 + 侧栏共用) ---- */
function buildToc() {
  const render = (box, cls, itemCls) => {
    let html = '', lastVol = 0, lastCat = '';
    const volCount = v => DATA.chapters.filter(x => x.vol === v).length;
    DATA.chapters.forEach((c,i) => {
      if (c.vol !== lastVol) { html += `<div class="vlabel" data-fold="v${c.vol}">▾ ${VOL_NAMES[c.vol-1]} · ${volCount(c.vol)} 人</div>`; lastVol = c.vol; lastCat = ''; }
      if (c.cat && c.cat !== lastCat) { html += `<div class="clabel" data-fold="v${c.vol}:${c.cat}">▾ ${c.cat}</div>`; lastCat = c.cat; }
      html += `<a href="#ch-${c.gi}" class="${itemCls||''}" data-i="${i}" title="${c.theme}">
        <span class="gi">${String(c.gi).padStart(2,'0')}</span><span class="th">${c.theme}</span><span class="author">【${c.name}】</span></a>`;
    });
    box.innerHTML = html;
  };
  render($('#tocbody'), 'a', '');
  render($('#dlist'), 'a', 'ditem');
  // 卷/类可折叠
  document.querySelectorAll('#drawer .vlabel, #drawer .clabel, nav.toc .vlabel, nav.toc .clabel').forEach(h => {
    h.addEventListener('click', () => {
      const folded = h.dataset.folded === '1';
      h.dataset.folded = folded ? '0' : '1';
      h.firstChild.textContent = (folded ? '▾ ' : '▸ ') + h.textContent.replace(/^[▾▸]\\s*/, '');
      const stopCls = h.classList.contains('vlabel') ? ['vlabel'] : ['vlabel', 'clabel'];
      let el = h.nextElementSibling;
      while (el && !stopCls.some(c => el.classList.contains(c))) {
        el.style.display = folded ? '' : 'none'; el = el.nextElementSibling;
      }
    });
  });
  const items = [...document.querySelectorAll('#tocbody a, #dlist a')];
  const drawerItems = [...document.querySelectorAll('#dlist a')];
  const click = (a) => {
    const i = +a.dataset.i;
    closeDrawer();
    if (state.mode === 'page') showChapter(i, true);
    else { ensureScroll(i); document.getElementById('ch-' + DATA.chapters[i].gi).scrollIntoView({behavior:'smooth'}); }
  };
  items.forEach(a => a.addEventListener('click', e => { e.preventDefault(); click(a); }));
  return { items, drawerItems };
}
let tocHandle = null;

/* ---- 抽屉 ---- */
function openDrawer() { $('#drawer').classList.add('open'); $('#mask').classList.add('show'); }
function closeDrawer() { $('#drawer').classList.remove('open'); $('#mask').classList.remove('show'); }
$('#drawerBtn').addEventListener('click', openDrawer);
$('#mask').addEventListener('click', closeDrawer);
$('#drawerClose').addEventListener('click', closeDrawer);

/* 目录抽屉：到顶/到底箭头（dlist 内部滚动） */
const dlist = $('#dlist'), dgoTop = $('#dgoTop'), dgoBot = $('#dgoBot');
function updDGo() {
  if (!dgoTop) return;
  const el = dlist;
  const max = el.scrollHeight - el.clientHeight;
  dgoTop.disabled = el.scrollTop < 10;
  dgoBot.disabled = el.scrollTop > max - 10;
}
dgoTop.addEventListener('click', () => { dlist.scrollTo({ top: 0, behavior: 'instant' }); updDGo(); });
dgoBot.addEventListener('click', () => { dlist.scrollTo({ top: dlist.scrollHeight, behavior: 'instant' }); updDGo(); });
dlist.addEventListener('scroll', updDGo, { passive: true });
openDrawer = () => { $('#drawer').classList.add('open'); $('#mask').classList.add('show'); setTimeout(updDGo, 60); };

/* ---- 翻阅模式 ---- */
let cur = state.chapter, animating = false;
const volFirst = i => i === 0 || DATA.chapters[i - 1].vol !== DATA.chapters[i].vol;
function showChapter(i, animate) {
  if (animating) return;
  i = Math.max(0, Math.min(N, i));   // N = 结束页（全书完），N-1 正常显示最后一章
  if (i === cur && document.querySelector('.page')) { updateChrome(); return; }
  cur = i; if (i < N) { state.chapter = i; store.set('chapter', i); }
  const wrap = $('#pageview');
  const old = wrap.querySelector('.page');
  const el = document.createElement('div');
  el.className = 'page';
  el.innerHTML = (i < N && volFirst(i) ? volGuideHTML(DATA.chapters[i].vol - 1) : '') + (i === N ? theEndHTML() : chapterHTML(DATA.chapters[i]));
  if (old && animate) {
    animating = true;
    old.classList.add('leave');
    setTimeout(() => old.remove(), 350);
    wrap.appendChild(el);
    setTimeout(() => { animating = false; }, 400);
  } else { if (old) old.remove(); wrap.appendChild(el); }
  if (typeof __rescanLocks === 'function') { __rescanLocks(); }
  restoreHls();
  highlightChapter(i);
  window.scrollTo({top:0});
  updateChrome();
}
function pageNext() { showChapter(cur + 1, true); }
function pagePrev() { showChapter(cur - 1, true); }

/* ---- 滚动模式 ---- */
function buildScroll() {
  const main = $('#scrollmain');
  let last = 0, html = '';
  DATA.chapters.forEach((c,i) => {
    if (c.vol !== last) { html += `<div class="vol-head">${VOL_NAMES[c.vol-1]}</div>`; last = c.vol; }
    html += `<div id="holder-${i}"><div class="skeleton">—— 第 ${c.gi} 章 · ${c.name} ——</div></div>`;
  });
  html += '<div class="the-end" id="holder-end" style="display:none"></div>';
  main.innerHTML = html;
  for (let j = 0; j < 4 && j < N; j++) renderScroll(j);
  const io = new IntersectionObserver(entries => {
    entries.forEach(en => { if (en.isIntersecting && en.target.id && en.target.id.startsWith('holder-')) {
      const i = +en.target.id.slice(7); renderScroll(i); io.unobserve(en.target); } });
  }, { rootMargin:'600px 0px' });
  document.querySelectorAll('[id^="holder-"]').forEach(el => io.observe(el));
  const io2 = new IntersectionObserver(entries => {
    entries.forEach(en => {
      const id = en.target.id;
      if (!id) return;
      if (id === 'the-end') { updateChrome(); return; }
      if (!id.startsWith('ch-')) return;
      if (en.isIntersecting) {
        const gi = +id.slice(3);
        const idx = DATA.chapters.findIndex(c => c.gi === gi);
        setCur(idx); updateChrome();
      }
    });
  }, { rootMargin:'-40% 0px -55% 0px' });
  setTimeout(() => document.querySelectorAll('#scrollmain article.chapter, #scrollmain .the-end').forEach(el => io2.observe(el)), 100);
}
function renderScroll(i) {
  const c = DATA.chapters[i];
  if (c._html) return;
  c._html = (volFirst(i) ? volGuideHTML(c.vol - 1) : '') + chapterHTML(c);
  const holder = document.getElementById('holder-' + i);
  if (holder) { const frag = document.createElement('div'); frag.innerHTML = c._html; holder.replaceWith(...frag.children); }
  if (typeof __rescanLocks === 'function') { __rescanLocks(); }
  restoreHls();
  highlightChapter(i);
}
function ensureScroll(i) { for (let j = 0; j <= i; j++) renderScroll(j); }

/* ---- 模式 ---- */
function setCur(i) { cur = i; state.chapter = i; store.set('chapter', i); }
function setMode(m) {
  state.mode = m; store.set('mode', m);
  document.body.dataset.mode = m;
  document.querySelectorAll('.tbtn.mode').forEach(b => b.classList.toggle('on', b.dataset.m === m));
  if (m === 'scroll') {
    buildScroll();
    const sp = store.get('scrollPos', null);
    setTimeout(() => {
      if (sp && sp.gi) {
        const idx = DATA.chapters.findIndex(c => c.gi === sp.gi);
        if (idx >= 0) ensureScroll(idx);
        window.scrollTo(0, sp.y || 0);
        if (idx >= 0) document.getElementById('ch-' + sp.gi)?.scrollIntoView({ behavior:'auto', block:'start' });
      } else if (state.chapter) {
        ensureScroll(state.chapter); document.getElementById('ch-' + DATA.chapters[state.chapter].gi)?.scrollIntoView({behavior:'auto'});
      }
      goBarVisible();
    }, 60);
  }
  else { showChapter(state.chapter, false); }
  updateChrome();
}

/* ---- 进度 / 底栏 ---- */
function updateChrome() {
  const pct = state.mode === 'page' ? (cur === N ? 100 : (cur + 1) / N * 100) : scrollPct();
  $('#progress i').style.width = pct + '%';
  const pos = state.chapter;
  $('#pos').textContent = state.mode === 'page'
    ? (cur === N ? `全书完 · 共 ${N} 章` : `第 ${cur+1} 章 / 共 ${N} 章 · ${Math.round((cur+1)/N*100)}%`)
    : `第 ${pos+1} 章 / 共 ${N} 章 · ${Math.round(pct)}%`;
  const c = state.mode === 'page' ? cur : pos;
  $('#prev').disabled = c <= 0;
  $('#next').disabled = c >= N;
  if (state.mode === 'page') {
    tocHandle.items.forEach(a => a.classList.toggle('cur', +a.dataset.i === cur));
    tocHandle.drawerItems.forEach(a => a.classList.toggle('cur', +a.dataset.i === cur));
  }
}
function scrollPct() {
  const el = $('#scrollmain'); if (!el) return 0;
  const max = el.scrollHeight - window.innerHeight;
  return max > 0 ? Math.min(100, window.scrollY / max * 100) : 0;
}
window.addEventListener('scroll', () => { if (state.mode === 'scroll') updateChrome(); }, {passive:true});

/* ---- 悬浮回顶/到底箭头 + Obsidian 式滚动位置记忆 ---- */
const goBar = $('#goBar'), goTop = $('#goTop'), goBottom = $('#goBottom');
function goBarVisible() {
  if (!goBar) return;
  const max = document.documentElement.scrollHeight - window.innerHeight;
  goBar.style.display = max > 300 ? 'flex' : 'none';
  goTop.disabled = window.scrollY < 80;
  goBottom.disabled = window.scrollY > max - 80;
}
function saveScrollPos() {
  if (state.mode !== 'scroll') return;
  let gi = cur + 1;
  const els = [...document.querySelectorAll('#scrollmain article.chapter')].filter(el => el.offsetParent !== null);
  const mid = window.innerHeight * 0.45;
  for (const el of els) { const r = el.getBoundingClientRect(); if (r.top <= mid && r.bottom >= mid) { gi = +el.id.slice(3); break; } }
  store.set('scrollPos', { gi, y: window.scrollY });
}
let _spT = null;
window.addEventListener('scroll', () => {
  goBarVisible();
  if (state.mode === 'scroll') { clearTimeout(_spT); _spT = setTimeout(saveScrollPos, 400); }
}, {passive:true});
window.addEventListener('resize', goBarVisible);
if (goTop) goTop.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'instant' }));          // instant 覆盖 html{scroll-behavior:smooth}
if (goBottom) goBottom.addEventListener('click', () => window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'instant' }));

/* ---- 键盘 / 点击 ---- */
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { closeDrawer(); return; }
  if (e.key === 'i' || e.key === 'I') { toggleImmersive(); return; }
  if (state.mode !== 'page') return;
  if (e.key === 'ArrowRight' || e.key === 'PageDown' || e.key === ' ') { e.preventDefault(); pageNext(); }
  else if (e.key === 'ArrowLeft' || e.key === 'PageUp') { e.preventDefault(); pagePrev(); }
  else if (e.key === 'Home') showChapter(0, true);
  else if (e.key === 'End') showChapter(N-1, true);
});
$('#clickL').addEventListener('click', pagePrev);
$('#clickR').addEventListener('click', pageNext);
$('#prev').addEventListener('click', () => {
  const i = (state.mode === 'page' ? cur : state.chapter) - 1;
  if (i < 0) return;
  if (state.mode === 'page') showChapter(i, true);
  else { ensureScroll(i); document.getElementById('ch-' + DATA.chapters[i].gi).scrollIntoView({behavior:'smooth'}); setCur(i); updateChrome(); }
});
$('#next').addEventListener('click', () => {
  const i = (state.mode === 'page' ? cur : state.chapter) + 1;
  if (i >= N) return;
  if (state.mode === 'page') showChapter(i, true);
  else { ensureScroll(i); document.getElementById('ch-' + DATA.chapters[i].gi).scrollIntoView({behavior:'smooth'}); setCur(i); updateChrome(); }
});

/* ---- 搜索 ---- */
const sp = { open: false };
const spInput = $('#spInput'), spList = $('#spList'), spCount = $('#spCount'), spPanel = $('#searchPanel');
const stripTags = s => s.replace(/<[^>]*>/g, '').replace(/&amp;/g,'&').replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&quot;/g,'"').replace(/&#39;/g,"'");
const searchIndex = DATA.chapters.map(c => ({
  i: c.gi - 1, name: c.name, github: c.github || '', cat: c.cat || '', theme: c.theme,
  text: c.notes.map(n => stripTags(n.content)).join('\\n')
}));
function openSearch() { closeKv(); spPanel.classList.add('show'); document.body.classList.add('no-scroll'); sp.open = true; spInput.value=''; spInput.focus(); renderHistory(); }
function closeSearch() { spPanel.classList.remove('show'); document.body.classList.remove('no-scroll'); sp.open = false; }
const getSq = () => { try { return store.get('sq') || []; } catch(e) { return []; } };
const saveSq = q => { const h = getSq().filter(x => x !== q); h.unshift(q); store.set('sq', h.slice(0, 10)); };
function renderHistory() {
  const h = getSq();
  if (!h.length) { spList.innerHTML = `<div class="empty">输入关键词，搜索作者 / 主题 / 笔记内容</div>`; spCount.textContent = ''; return; }
  const esc = s => s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;');
  spList.innerHTML = h.map(q => `<button class="sp-item" data-q="${esc(q)}"><div class="r1">🕘 最近搜索</div><div class="r2">${esc(q)}</div></button>`).join('');
  spCount.textContent = '';
}
let lastQ = '';
function doSearch() {
  const q = spInput.value.trim().toLowerCase();
  if (!q) { renderHistory(); return; }
  if (q !== lastQ) spSel.clear();      // 换词搜索 → 重置勾选（旧选择不累计）
  lastQ = q;
  saveSq(spInput.value.trim());
  const hits = [];
  searchIndex.forEach(e => {
    let score = 0, frag = '';
    if (e.name.toLowerCase().includes(q)) score += 100;
    if (e.github.toLowerCase().includes(q)) score += 100;
    if (e.cat.toLowerCase().includes(q)) score += 50;
    if (e.theme.toLowerCase().includes(q)) { score += 50; frag = e.theme; }
    const ti = e.text.toLowerCase().indexOf(q);
    if (ti >= 0) { score += 10; const s = Math.max(0, ti - 28); frag = (s>0?'…':'') + e.text.slice(s, ti + q.length + 36) + '…'; }
    if (score > 0) hits.push({ ...e, score, frag });
  });
  hits.sort((a, b) => b.score - a.score);
  spList.innerHTML = hits.slice(0, 40).map(h => {
    const esc = s => s.replace(/&/g,'&amp;').replace(/</g,'&lt;');
    const hi = s => esc(s).replace(new RegExp('(' + q.replace(/[.*+?^${}()|[\\]\\\\]/g,'\\\\$&') + ')', 'gi'), '<mark>$1</mark>');
    const ck = spSel.has(h.i) ? ' checked' : '';
    return `<div class="sp-item" data-i="${h.i}">
      <label class="ck" title="勾选后对比阅读"><input type="checkbox" data-i="${h.i}"${ck}></label>
      <div class="spc">
        <div class="r1">第 ${h.i+1} 章 · <b>${esc(h.name)}</b>${h.cat?` · ${esc(h.cat)}`:''}</div>
        <div class="r2">${hi(h.frag || h.theme)}</div>
        <div class="r3">${esc(h.theme)}</div>
      </div></div>`;
  }).join('') || `<div class="empty">没有找到「${esc(q)}」</div>`;
  spCount.innerHTML = hits.length ? `<span class="sp-sum">共 <b>${hits.length}</b> 条结果</span>
    <span class="sp-batch"><button data-batch="all">全选</button><button data-batch="invert">反选</button><button data-batch="first5">前 5</button><button data-batch="last5">后 5</button></span>
    <button id="cmpBtn" disabled>☑ 对比 0 篇</button>` : '';
  bindCmpBtn(); syncCks(); updateCmpBtn();
}
function syncCks() {
  document.querySelectorAll('#spList .sp-item input[type=checkbox]').forEach(c => { c.checked = spSel.has(+c.dataset.i); });
}
document.addEventListener('click', ev => {
  const b = ev.target.closest('[data-batch]'); if (!b) return;
  const items = [...spList.querySelectorAll('.sp-item')].map(el => +el.dataset.i).filter(Number.isFinite);
  const act = b.dataset.batch;
  if (act === 'all') items.forEach(i => spSel.add(i));
  else if (act === 'invert') items.forEach(i => spSel.has(i) ? spSel.delete(i) : spSel.add(i));
  else if (act === 'first5') { spSel.clear(); items.slice(0, 5).forEach(i => spSel.add(i)); }
  else if (act === 'last5') { spSel.clear(); items.slice(-5).forEach(i => spSel.add(i)); }
  syncCks(); updateCmpBtn();
});
const spSel = new Set();
function updateCmpBtn() {
  const b = document.getElementById('cmpBtn');
  if (!b) return;
  b.disabled = spSel.size < 2;
  b.textContent = `☑ 对比 ${spSel.size} 篇`;
}
function bindCmpBtn() {
  const b = document.getElementById('cmpBtn');
  if (b) b.addEventListener('click', openCmp);
}
function openCmp() {
  if (spSel.size < 2) return;
  if (spSel.size > 10) { const a = [...spSel]; spSel.clear(); a.slice(-10).forEach(i => spSel.add(i)); syncCks(); updateCmpBtn(); }
  closeSearch();
  const sel = [...spSel].map(i => DATA.chapters[i]).filter(Boolean);
  document.getElementById('cmpTitle').textContent = `同屏对比 ${sel.length} 篇 · 点【阅读全文】跳转`;
  document.getElementById('cmpBody').innerHTML = sel.map(c => `
    <div class="cmp-card" data-i="${c.gi - 1}">
      <h3>第 ${c.gi} 章 · ${c.name}${c.cat?` <span class="cat">${c.cat}</span>`:''} <span class="cmp-nav"><button class="cmp-gup" data-i="${c.gi - 1}" title="滚到本篇顶部">▲</button><button class="cmp-gdn" data-i="${c.gi - 1}" title="滚到本篇底部">▼</button></span> <button class="cmp-open" data-i="${c.gi - 1}" title="跳转到该章完整阅读">阅读全文 →</button></h3>
      <div class="cmp-meta">主题：${c.theme}</div>
      ${c.notes.map(n => `<div class="note"><div class="t">${n.time}${n.makeup?' · 补卡':''}</div><div class="body">${n.content}</div></div>`).join('')}
    </div>`).join('');
  document.getElementById('cmpView').classList.remove('hidden');
  document.body.classList.add('no-scroll');
  const eb = document.getElementById('cmpExport');
  eb.style.display = 'inline-block';
  eb.onclick = () => {
    const md = sel.map(c => chapterText(c.gi)).join('\\\n\\\n---\\\n\\\n');
    const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `对比合集_${DATA.date}_${sel.length}篇.md`;
    document.body.appendChild(a); a.click(); dlToast(a.download);
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
    eb.textContent = '✓ 已导出合集'; setTimeout(() => { eb.textContent = '⬇ 导出合集'; }, 1500);
  };
}
function closeCmp() {
  document.getElementById('cmpView').classList.add('hidden');
  document.body.classList.remove('no-scroll');
}
$('#cmpClose').addEventListener('click', closeCmp);
/* ===== 对比视图同步滚动 ===== */
let cmpSyncOn = false, cmpSyncing = false;
document.getElementById('cmpSync').addEventListener('click', () => {
  cmpSyncOn = !cmpSyncOn;
  const b = document.getElementById('cmpSync');
  b.textContent = cmpSyncOn ? '🔗 同步中' : '🔗 同步';
  b.classList.toggle('cmp-on', cmpSyncOn);
});
/* scroll 不冒泡 → 用捕获阶段监听 #cmpBody 内所有卡片滚动 */
document.getElementById('cmpBody').addEventListener('scroll', ev => {
  if (!cmpSyncOn || cmpSyncing) return;
  const card = ev.target && ev.target.closest ? ev.target.closest('.cmp-card') : null;
  if (!card) return;
  const max = card.scrollHeight - card.clientHeight;
  if (max <= 0) return;
  const ratio = card.scrollTop / max;
  cmpSyncing = true;
  [...document.querySelectorAll('#cmpBody .cmp-card')].forEach(c => {
    if (c === card) return;
    const m = c.scrollHeight - c.clientHeight;
    c.scrollTop = m > 0 ? ratio * m : 0;
  });
  requestAnimationFrame(() => { cmpSyncing = false; });
}, true);
let lastSelAt = 0;
document.addEventListener('click', ev => {
  const s = getSelection();
  if (s && !s.isCollapsed && ev.target.closest('a')) { ev.preventDefault(); ev.stopPropagation(); }   // 选中态点链接不跳转（划线优先）
}, true);
document.getElementById('cmpBody').addEventListener('click', ev => {
  const up = ev.target.closest('.cmp-gup'), dn = ev.target.closest('.cmp-gdn');
  if (up || dn) {
    const card = ev.target.closest('.cmp-card'); if (!card) return;
    card.scrollTo({ top: up ? 0 : card.scrollHeight, behavior: 'smooth' });
    return;
  }
  const btn = ev.target.closest('.cmp-open'); if (!btn) return;   // 只有点【阅读全文】按钮才跳转，点卡片其他位置不关框
  closeCmp();
  gotoChapter(+btn.dataset.i);
});
/* ================= 关注词：一键高亮 + 上下文速览 ================= */
const esc = s => String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
const getKws = () => { try { return store.get('kws') || []; } catch(e) { return []; } };
const setKws = k => store.set('kws', k);
const kwOn = () => { try { return store.get('kwOn') !== false; } catch(e) { return true; } };
const setKwOn = v => store.set('kwOn', !!v);
function renderChips() {
  const box = document.getElementById('kvChips');
  const kws = getKws();
  box.innerHTML = kws.length ? kws.map((k, i) => `<span class="kv-chip">${esc(k)}<button data-kdel="${i}" title="删除">✕</button></span>`).join('')
    : `<div class="kv-empty">还没有关注词。输入一个概念（如 AI、Codex），回车即可全书高亮。</div>`;
  const tg = document.getElementById('kvToggle');
  if (kws.length) {
    tg.disabled = false;
    tg.textContent = kwOn() ? '💡 一键高亮：开' : '💡 一键高亮：关';
    tg.classList.toggle('kv-on', kwOn());
  } else { tg.disabled = true; tg.textContent = '💡 一键高亮'; }
}
function openKv() { closeSearch(); document.getElementById('kvPanel').classList.add('show'); document.body.classList.add('no-scroll'); document.getElementById('kvInput').focus(); }
function closeKv() { document.getElementById('kvPanel').classList.remove('show'); document.body.classList.remove('no-scroll'); }
$('#kwBtn').addEventListener('click', openKv);
$('#kvClose').addEventListener('click', closeKv);
$('#kvInput').addEventListener('keydown', ev => {
  if (ev.key !== 'Enter' || ev.shiftKey) return;   // Shift+Enter 换行，Enter 添加
  ev.preventDefault();
  const v = ev.target.value.trim(); if (!v) return;
  const kws = getKws();
  v.split(/[\\n,，、;；]/).map(s => s.trim()).filter(Boolean).forEach(s => { if (!kws.includes(s)) kws.push(s); });
  setKws(kws); ev.target.value = ''; renderChips(); rehighlightAll();
});
document.getElementById('tocFilter').addEventListener('input', ev => {
  const q = ev.target.value.trim().toLowerCase();
  document.querySelectorAll('#dlist a').forEach(a => {
    a.style.display = (!q || a.textContent.toLowerCase().includes(q)) ? '' : 'none';
  });
});
/* ===== 代码块复制按钮（hover 显示） ===== */
function wireCodeCopy() {
  document.querySelectorAll('pre:not([data-wired])').forEach(p => {
    p.dataset.wired = '1';
    const b = document.createElement('button');
    b.className = 'cpy-code'; b.textContent = '📋 复制';
    b.addEventListener('click', ev => {
      ev.stopPropagation();
      const t = p.innerText.replace(/\\n$/, '');
      const done = () => { b.textContent = '✓ 已复制'; setTimeout(() => b.textContent = '📋 复制', 1200); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(t).then(done).catch(() => {});
      else { const ta = document.createElement('textarea'); ta.value = t; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); done(); }
    });
    p.appendChild(b);
  });
}
wireCodeCopy();
setInterval(wireCodeCopy, 2000);
/* ===== 问书（AI 答疑）：本地检索相关章节 → DeepSeek API ===== */
function openQa() {
  closeSearch(); closeKv();
  const v = document.getElementById('kvView'); if (v && !v.classList.contains('hidden')) v.classList.add('hidden');
  document.getElementById('qaPanel').classList.add('show');
  document.body.classList.add('no-scroll');
  const saved = store.get('qa_key', '');
  if (saved) document.getElementById('qaKey').value = saved;
  document.getElementById('qaInput').focus();
}
function closeQa() { document.getElementById('qaPanel').classList.remove('show'); document.body.classList.remove('no-scroll'); }
$('#qaBtn').addEventListener('click', openQa);
$('#qaClose').addEventListener('click', closeQa);
$('#qaKeySave').addEventListener('click', () => {
  store.set('qa_key', document.getElementById('qaKey').value.trim());
  toast('API Key 已保存到本机');
});
document.addEventListener('keydown', ev => { if (ev.key === 'Escape' && document.getElementById('qaPanel').classList.contains('show')) closeQa(); });

/* ===== BM25 两级检索（省 token 核心）：章节级粗筛 top10 → 块级精筛 top3 =====
 * 中文 bigram + 英文词分词；索引不预构建，运行时对全书文本算一遍（692 章毫秒级）
 * 每次问答上下文 = 3 块 × 500 字 ≈ 2k token，绝不让模型读整本书 */
function qaTokens(q) {
  const s = q.toLowerCase();
  const tokens = [];
  (s.match(/[a-z0-9]{2,}/g) || []).forEach(t => tokens.push(t));
  const cjk = s.replace(/[^\u4e00-\u9fff]/g, '');
  for (let i = 0; i < cjk.length - 1; i++) tokens.push(cjk.slice(i, i + 2));
  return tokens.filter(t => t.length >= 2);
}
function bm25Score(tokens, docText, df, N, avgLen) {
  const k1 = 1.5, b = 0.75;
  const ts = qaTokens(docText);
  const dl = ts.length;
  let s = 0;
  for (const t of tokens) {
    const f = df[t] || 0;
    if (!f) continue;
    const idf = Math.log(1 + (N - f + 0.5) / (f + 0.5));
    const tf = ts.filter(x => x === t).length;
    if (!tf) continue;
    s += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / Math.max(1, avgLen)));
  }
  return s;
}
function qaRetrieve(q) {
  const tokens = qaTokens(q);
  if (!tokens.length) return [];
  // 1) 章节级粗筛：标题/主题/正文开头 600 字
  const chDocs = DATA.chapters.map(c =>
    (c.name + ' ' + (c.github || '') + ' ' + (c.theme || '') + ' ' +
     (c.notes || []).map(n => stripTags(n.content)).join(' ').slice(0, 600)).toLowerCase());
  const N = chDocs.length;
  const df = {};
  chDocs.forEach(d => { qaTokens(d).forEach(t => df[t] = (df[t] || 0) + 1); });
  const avgLen = chDocs.reduce((a, d) => a + qaTokens(d).length, 0) / Math.max(1, N);
  const top = DATA.chapters.map((c, i) => ({ c, s: bm25Score(tokens, chDocs[i], df, N, avgLen) }))
    .sort((a, b) => b.s - a.s).slice(0, 10).filter(x => x.s > 0);
  if (!top.length) return [];
  // 2) 块级精筛：top10 章内按 500 字切块，BM25 取 top3 块
  const blocks = [];
  top.forEach(t => {
    const txt = (t.c.notes || []).map(n => stripTags(n.content)).join('\\\n');
    for (let i = 0; i < txt.length; i += 500) blocks.push({ c: t.c, gi: t.c.gi, text: txt.slice(i, i + 500) });
  });
  const bdf = {};
  blocks.forEach(bl => { qaTokens(bl.text).forEach(t => bdf[t] = (bdf[t] || 0) + 1); });
  const bavg = blocks.reduce((a, bl) => a + qaTokens(bl.text).length, 0) / Math.max(1, blocks.length);
  return blocks.map(bl => ({ ...bl, s: bm25Score(tokens, bl.text, bdf, blocks.length, bavg) }))
    .sort((a, b) => b.s - a.s).slice(0, 3).filter(x => x.s > 0);
}

/* 组装上下文：3 块 × 500 字 + 章标题 */
function qaContext(blocks) {
  return blocks.map(bl =>
    `【第 ${bl.gi} 章 · ${bl.c.name}】（作者：${bl.c.github || bl.c.name}，主题：${bl.c.theme}）\n${bl.text}`
  ).join('\\\n\\\n---\\\n\\\n').slice(0, 3000);
}

async function qaAsk() {
  const inp = document.getElementById('qaInput');
  const q = inp.value.trim();
  if (!q) return;
  const key = (document.getElementById('qaKey').value.trim() || store.get('qa_key', '')).trim();
  if (!key) {
    document.getElementById('qaAns').innerHTML = '<div class="qa-a error">请先填写 DeepSeek API Key（右上输入框 → 点「存」），Key 仅保存在你本机，不会随书分发。</div>';
    return;
  }
  const chaps = qaRetrieve(q);
  const ctx = chaps.length ? qaContext(chaps) : '';
  const box = document.getElementById('qaAns');
  box.innerHTML = `<div class="qa-q">问：${q.replace(/</g,'&lt;')}</div><div class="qa-load">🤖 检索到 ${chaps.length} 个相关章节，正在组织回答…</div>`;
  document.getElementById('qaAsk').disabled = true;
  try {
    const sys = '你是《链上套利残酷共学打卡笔记》的智能导读助手。根据用户提供的书中章节内容回答问题；若书中内容不足以回答，请明确说明，不要编造。回答用中文，简洁有结构，可引用章节编号。';
    const usr = ctx ? `以下是从本书中检索到的相关章节（按相关度排序）：\n\n${ctx}\n\n读者问题：${q}` : `本书检索未命中明显相关章节。全书共 ${N} 章，主题为链上套利残酷共学打卡笔记。读者问题：${q}（请基于通用知识回答，并说明书中未直接覆盖）`;
    const resp = await fetch('https://api.deepseek.com/chat/completions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key },
      body: JSON.stringify({ model: 'deepseek-chat', messages: [{ role: 'system', content: sys }, { role: 'user', content: usr }], temperature: 0.4, max_tokens: 1200 })
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status + ' ' + (await resp.text()).slice(0, 120));
    const j = await resp.json();
    const ans = (j.choices && j.choices[0] && j.choices[0].message && j.choices[0].message.content) || '(空回答)';
    box.innerHTML = `<div class="qa-q">问：${q.replace(/</g,'&lt;')}</div><div class="qa-a">${ans.replace(/</g,'&lt;')}</div>`;
  } catch (e) {
    box.innerHTML = `<div class="qa-q">问：${q.replace(/</g,'&lt;')}</div><div class="qa-a error">❌ 提问失败：${String(e.message || e).replace(/</g,'&lt;')}</div>`;
  }
  document.getElementById('qaAsk').disabled = false;
}
$('#qaAsk').addEventListener('click', qaAsk);
document.getElementById('qaInput').addEventListener('keydown', ev => {
  if (ev.key === 'Enter' && (ev.shiftKey || ev.ctrlKey)) { ev.preventDefault(); qaAsk(); }
});

/* ===== 打赏占位（☕ 一键跳转个人页） ===== */
$('#sponsorBtn').addEventListener('click', () => { window.open(DATA.sponsorUrl || 'https://example.com/sponsor', '_blank'); });
document.getElementById('kvChips').addEventListener('click', ev => {
  const b = ev.target.closest('[data-kdel]'); if (!b) return;
  const kws = getKws(); kws.splice(+b.dataset.kdel, 1); setKws(kws); renderChips(); rehighlightAll();
});
document.getElementById('kvToggle').addEventListener('click', () => {
  setKwOn(!kwOn()); renderChips(); rehighlightAll();
});
/* 高亮：单文本节点递归包裹（幂等） */
function kwWrap(node, kws) {
  if (!node || node.nodeType !== 3) return;
  if (node.parentElement && node.parentElement.closest('mark.kw')) return;
  const t = node.textContent;
  let best = null;
  kws.forEach(kw => {
    const i = t.toLowerCase().indexOf(kw.toLowerCase());
    if (i !== -1 && (best === null || i < best.i)) best = { i, kw };
  });
  if (!best) return;
  const pre = node.splitText(best.i);
  const mid = pre.splitText(best.kw.length);
  const mark = document.createElement('mark');
  mark.className = 'kw'; mark.textContent = best.kw;
  pre.parentNode.replaceChild(mark, pre);
  kwWrap(mid, kws);
}
function highlightChapter(i) {
  if (i >= N) return;
  const kws = getKws(); if (!kws.length || !kwOn()) return;
  const el = document.getElementById('ch-' + DATA.chapters[i].gi); if (!el) return;
  const body = el.querySelector('.body-wrap') || el;
  if (body.querySelector('mark.kw')) return;   /* 已有高亮：跳过 */
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  const nodes = [];
  let n; while ((n = walker.nextNode())) nodes.push(n);
  nodes.forEach(node => {
    if (node.parentElement && node.parentElement.closest('mark.kw, .ch-act, .who, .theme, .t, h2, h3')) return;
    kwWrap(node, kws);
  });
}
function rehighlightAll() {
  document.querySelectorAll('mark.kw').forEach(m => m.replaceWith(document.createTextNode(m.textContent)));
  if (getKws().length && kwOn()) {
    if (state.mode === 'scroll') { for (let j = 0; j < N; j++) highlightChapter(j); }
    else highlightChapter(state.chapter);
  }
}
/* 速览：提取关键词 + 上下文（前后 100 字） */
function kwExtract(kw) {
  const out = [];
  DATA.chapters.forEach(c => {
    c.notes.forEach(n => {
      const t = stripTags(n.content); const lk = kw.toLowerCase(); let p = 0;
      while ((p = t.toLowerCase().indexOf(lk, p)) !== -1) {
        const s = Math.max(0, p - 100), e = Math.min(t.length, p + kw.length + 100);
        out.push({ gi: c.gi, name: c.name, github: c.github || c.name, time: n.time,
          before: t.slice(s, p), kw0: t.slice(p, p + kw.length), after: t.slice(p + kw.length, e) });
        p += kw.length;
      }
    });
  });
  return out;
}
function digestMD() {
  const kws = getKws();
  let md = `# 关键词速览 · ${kws.join('、')}\n\n来源：${document.title}\n\n`;
  kws.forEach(kw => {
    const hits = kwExtract(kw);
    md += `## 「${kw}」— 共 ${hits.length} 处\n\n`;
    hits.forEach(h => {
      md += `### 第 ${h.gi} 章 · ${h.name}【${h.github}】 ${h.time}\n\n…${h.before}**${h.kw0}**${h.after}…\n\n`;
    });
  });
  return md;
}
/* ===== 分享卡片（Canvas + 二维码 + 深链 #gi=） ===== */
let shareGi = 1;
function shareCardFromSel() {
  const sel = getSelection();
  let gi = 0, txt = '';
  if (sel && !sel.isCollapsed) {
    txt = sel.toString().trim().slice(0, 220);
    const r = sel.getRangeAt(0);
    const ch = r.startContainer.parentElement?.closest('.chapter');
    if (ch) gi = +ch.id.replace('ch-', '');
    else { const cc = r.startContainer.parentElement?.closest('.cmp-card'); if (cc) gi = DATA.chapters[+cc.dataset.i].gi; }
  }
  hideHlBar();
  if (!gi) gi = cur + 1;
  if (!txt) txt = DATA.chapters[gi - 1] ? `「${DATA.chapters[gi - 1].name}」学习笔记精选` : '今日精读打卡';
  shareGi = gi;
  document.getElementById('shareModal').classList.remove('hidden');
  document.body.classList.add('no-scroll');
  drawShareCard(gi, txt);
}
function wrapText(ctx, text, maxW, y, size, lineH, maxLines) {
  ctx.font = `${size}px "Microsoft YaHei", sans-serif`;
  let line = '', n = 0;
  for (const ch of text) {
    if (ctx.measureText(line + ch).width > maxW) {
      ctx.fillText(line, 360, y + n * lineH);
      line = ch; n++;
      if (n >= maxLines) return;
    } else line += ch;
  }
  if (n < maxLines) ctx.fillText(line, 360, y + n * lineH);
}
function drawQR(ctx, url, x, y, size) {
  try {
    const qr = qrcode(0, 'M');
    qr.addData(url, 'Byte'); qr.make();
    const n = qr.getModuleCount(), cell = size / (n + 8);
    ctx.fillStyle = '#FFFFFF'; ctx.fillRect(x - 4 * cell, y - 4 * cell, size + 8 * cell, size + 8 * cell);
    ctx.fillStyle = '#3A3226';
    for (let r = 0; r < n; r++) for (let c = 0; c < n; c++) if (qr.isDark(r, c)) ctx.fillRect(x + c * cell, y + r * cell, cell + 0.5, cell + 0.5);
  } catch (e) { ctx.fillStyle = '#999'; ctx.font = '20px sans-serif'; ctx.textAlign = 'center'; ctx.fillText('(二维码组件缺失)', 360, y + 90); }
}
function drawShareCard(gi, text) {
  const cv = document.getElementById('shareCanvas');
  const W = 720, H = 960;
  cv.width = W; cv.height = H;
  const ctx = cv.getContext('2d');
  const g = ctx.createLinearGradient(0, 0, 0, H);
  g.addColorStop(0, '#FBF6EC'); g.addColorStop(1, '#F0E4CE');
  ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
  ctx.fillStyle = '#8B5E3C'; ctx.fillRect(0, 0, W, 12);
  ctx.textAlign = 'center';
  ctx.fillStyle = '#8B5E3C'; ctx.font = 'bold 30px "Microsoft YaHei", sans-serif';
  ctx.fillText('一人AI共创 · 精读打卡', W / 2, 96);
  ctx.fillStyle = '#A08C6E'; ctx.font = '20px "Microsoft YaHei", sans-serif';
  ctx.fillText('INTENSIVE CO-LEARNING DAILY', W / 2, 132);
  const title = `第 ${gi} 章 · ${DATA.chapters[gi - 1] ? DATA.chapters[gi - 1].name : ''}`;
  ctx.fillStyle = '#3A3226'; ctx.font = 'bold 34px "Microsoft YaHei", sans-serif';
  wrapText(ctx, title, W - 180, 210, 34, 50, 3);
  ctx.strokeStyle = '#D9C7A8'; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.moveTo(70, 300); ctx.lineTo(W - 70, 300); ctx.stroke();
  ctx.fillStyle = '#4A4032';
  wrapText(ctx, `「${text}」`, W - 180, 360, 26, 46, 8);
  const url = location.href.split('#')[0] + '#gi=' + gi;
  drawQR(ctx, url, 270, H - 320, 180);
  ctx.fillStyle = '#8B5E3C'; ctx.font = '20px "Microsoft YaHei", sans-serif';
  ctx.fillText('扫码阅读 · 直达第 ' + gi + ' 章', W / 2, H - 110);
  ctx.font = '15px "Microsoft YaHei", sans-serif'; ctx.fillStyle = '#A08C6E';
  ctx.fillText(url.split('/').pop() || url, W / 2, H - 84);
}
document.getElementById('shareClose').addEventListener('click', () => {
  document.getElementById('shareModal').classList.add('hidden');
  document.body.classList.remove('no-scroll');
});
document.getElementById('shareDl').addEventListener('click', () => {
  const cv = document.getElementById('shareCanvas');
  const a = document.createElement('a');
  a.href = cv.toDataURL('image/png');
  a.download = `分享卡片_第${shareGi}章_${DATA.date}.png`;
  document.body.appendChild(a); a.click(); dlToast(a.download);
  a.remove();
});
document.getElementById('shareCpy').addEventListener('click', async () => {
  const b = document.getElementById('shareCpy');
  try {
    const blob = await new Promise(r => document.getElementById('shareCanvas').toBlob(r, 'image/png'));
    await navigator.clipboard.write([new ClipboardItem({'image/png': blob})]);
    b.textContent = '✓ 已复制'; setTimeout(() => b.textContent = '📋 复制图片', 1500);
  } catch (e) { b.textContent = '⚠️ 请用下载'; setTimeout(() => b.textContent = '📋 复制图片', 2000); }
});
document.getElementById('shareNative').addEventListener('click', async () => {
  try {
    const blob = await new Promise(r => document.getElementById('shareCanvas').toBlob(r, 'image/png'));
    const f = new File([blob], `分享卡片_第${shareGi}章_${DATA.date}.png`, {type: 'image/png'});
    if (!navigator.share) throw new Error('no-share');
    await navigator.share({files: [f], title: '一人AI共创 · 精读打卡', text: `第 ${shareGi} 章精选`});
  } catch (e) { document.getElementById('shareDl').click(); }
});
/* ===== 深链 #gi=N 直达章节（含越界钳制，M3） ===== */
function hashGo() {
  const m = location.hash.match(/#gi=(\d+)/);
  if (!m) return;
  const gi = +m[1];
  let i = DATA.chapters.findIndex(c => c.gi === gi);
  if (i < 0) {
    // 越界/不存在：钳制到首末章，绝不白屏
    i = (gi < DATA.chapters[0].gi) ? 0 : DATA.chapters.length - 1;
  }
  gotoChapter(i);
}
window.addEventListener('hashchange', hashGo);
setTimeout(hashGo, 300);

/* ===== 导出位置提示 toast（浏览器无法直接打开文件夹 → 显示路径 + 一键复制） ===== */
let dlFname = '';
function dlToast(fname) {
  dlFname = fname;
  document.getElementById('dlMsg').textContent = `✓ 已导出「${fname}」 → 浏览器下载文件夹（${DATA.dlDir}）`;
  const t = document.getElementById('dlToast');
  t.classList.remove('hidden');
  clearTimeout(dlToast._t);
  dlToast._t = setTimeout(() => t.classList.add('hidden'), 8000);
}
document.getElementById('dlCopyPath').addEventListener('click', async () => {
  const p = (DATA.dlDir || '') + '/' + dlFname;
  try {
    await navigator.clipboard.writeText(p);
    const b = document.getElementById('dlCopyPath'); b.textContent = '✓ 已复制'; setTimeout(() => b.textContent = '📋 复制路径', 1500);
  } catch(e) { prompt('复制失败，请手动复制路径：', p); }
});
let kvHitsCache = [];
function openDigest() {
  const kws = getKws(); if (!kws.length) return;
  closeKv();
  document.getElementById('kvDigestTitle').textContent = `${kws.join('、')} · 全书命中 ${kws.reduce((s, k) => s + kwExtract(k).length, 0)} 处`;
  let hi = 0; kvHitsCache = [];
  document.getElementById('kvDigestBody').innerHTML = kws.map(kw => {
    const hits = kwExtract(kw);
    return `<div class="kv-sec"><h3>「${esc(kw)}」</h3><div class="kv-n">共 ${hits.length} 处</div>${
      hits.map(h => {
        const i = hi++;
        kvHitsCache.push({ kw, gi: h.gi, name: h.name, github: h.github, time: h.time, before: h.before, kw0: h.kw0, after: h.after });
        return `<label class="kvd-item" data-hi="${i}" data-gi="${h.gi}"><input type="checkbox" class="kvd-cb" data-hi="${i}" checked><span class="kvd-body"><span class="kvd-meta">第 ${h.gi} 章 · ${esc(h.name)} <b>【${esc(h.github)}】</b> · ${h.time}</span><span class="kvd-ctx">…${esc(h.before)}<mark class="kw">${esc(h.kw0)}</mark>${esc(h.after)}…</span></span></label>`;
      }).join('')
    }</div>`;
  }).join('');
  document.getElementById('kvDigestSel').textContent = '☐ 清空';
  document.getElementById('kvView').classList.remove('hidden');
  document.body.classList.add('no-scroll');
}
function closeDigest() { document.getElementById('kvView').classList.add('hidden'); document.body.classList.remove('no-scroll'); }
$('#kvDigest').addEventListener('click', openDigest);
$('#kvDigestClose').addEventListener('click', closeDigest);
document.getElementById('kvDigestCopy').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText(digestMD()); const b = document.getElementById('kvDigestCopy'); b.textContent = '✓ 已复制'; setTimeout(() => b.textContent = '📋 复制', 1500); }
  catch(e) { prompt('复制失败，请手动复制：', digestMD()); }
});
document.getElementById('kvDigestExport').addEventListener('click', () => {
  const blob = new Blob([digestMD()], { type: 'text/markdown;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `关键词速览_${getKws().join('_')}_${DATA.date}.md`;
  document.body.appendChild(a); a.click(); dlToast(a.download);
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
  const b = document.getElementById('kvDigestExport'); b.textContent = '✓ 已导出'; setTimeout(() => b.textContent = '⬇ 全部', 1500);
});
/* 全选/清空切换 */
document.getElementById('kvDigestSel').addEventListener('click', () => {
  const cbs = [...document.querySelectorAll('#kvDigestBody .kvd-cb')];
  const allOn = cbs.every(c => c.checked);
  cbs.forEach(c => c.checked = !allOn);
  document.getElementById('kvDigestSel').textContent = allOn ? '☑ 全选' : '☐ 清空';
});
/* 导出所选（勾选条目，按词分组） */
function digestSelMD() {
  const sel = new Set([...document.querySelectorAll('#kvDigestBody .kvd-cb:checked')].map(cb => +cb.dataset.hi));
  const byKw = {};
  kvHitsCache.forEach((h, i) => { if (sel.has(i)) { (byKw[h.kw] = byKw[h.kw] || []).push(h); } });
  let md = `# 关键词速览（所选 ${sel.size} 处）\n\n来源：${document.title}\n\n`;
  Object.keys(byKw).forEach(kw => {
    md += `## 「${kw}」— 共 ${byKw[kw].length} 处\n\n`;
    byKw[kw].forEach(h => { md += `### 第 ${h.gi} 章 · ${h.name}【${h.github}】 ${h.time}\n\n…${h.before}**${h.kw0}**${h.after}…\n\n`; });
  });
  return md;
}
document.getElementById('kvDigestExportSel').addEventListener('click', () => {
  const n = document.querySelectorAll('#kvDigestBody .kvd-cb:checked').length;
  if (!n) { alert('请先勾选要导出的条目'); return; }
  const blob = new Blob([digestSelMD()], { type: 'text/markdown;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `关键词速览_所选${n}处_${getKws().join('_')}_${DATA.date}.md`;
  document.body.appendChild(a); a.click(); dlToast(a.download);
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
  const b = document.getElementById('kvDigestExportSel'); b.textContent = `✓ 已导出 ${n} 处`; setTimeout(() => b.textContent = '⬇ 导出所选', 1500);
});
document.getElementById('kvDigestBody').addEventListener('click', ev => {
  if (ev.target.closest('.kvd-cb')) return;   // 勾选框点击不跳转
  const it = ev.target.closest('.kvd-item'); if (!it) return;
  closeDigest(); gotoChapter(+it.dataset.gi - 1);
});
renderChips();
spInput.addEventListener('input', doSearch);
spList.addEventListener('click', ev => {
  const ck = ev.target.closest('input[type=checkbox]');
  if (ck) {
    const i = +ck.dataset.i;
    if (ck.checked) spSel.add(i); else spSel.delete(i);
    updateCmpBtn();
    return;
  }
  const item = ev.target.closest('.sp-item'); if (!item) return;
  if (item.dataset.q !== undefined) { spInput.value = item.dataset.q; doSearch(); return; }
  gotoChapter(+item.dataset.i);
  closeSearch();
});
$('#searchBtn').addEventListener('click', openSearch);
$('#spClose').addEventListener('click', closeSearch);
document.addEventListener('keydown', ev => {
  if (ev.key === 'Escape' && sp.open) closeSearch();
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'k') { ev.preventDefault(); sp.open ? closeSearch() : openSearch(); }
});
function gotoChapter(i) {
  if (state.mode === 'page') { showChapter(i); }
  else {
    ensureScroll(i);
    const el = document.getElementById('ch-' + DATA.chapters[i].gi);
    if (el) el.scrollIntoView({ behavior:'smooth', block:'start' });
  }
}
window.addEventListener('touchstart', ev => { if (sp.open && !spPanel.contains(ev.target) && ev.target !== $('#searchBtn')) closeSearch(); });

/* ---- 复制 / 导出 单篇 ---- */
function chapterText(gi) {
  const c = DATA.chapters[gi - 1]; if (!c) return '';
  const head = `第 ${c.gi} 章 · ${c.name}【${c.github || c.name}】\\n主题：${c.theme}${c.cat ? `\\n类别：${c.cat}` : ''}\\n`;
  const body = c.notes.map(n => `${n.time}${n.makeup ? ' · 补卡' : ''}\\n${stripTags(n.content)}`).join('\\n\\n');
  return head + '\\n' + body;
}
document.addEventListener('click', ev => {
  const copy = ev.target.closest('.ch-act[data-copy]');
  if (copy) {
    const gi = +copy.dataset.copy;
    const text = chapterText(gi);
    const flash = b => { b.classList.add('done'); b.textContent = '✓ 已复制'; setTimeout(() => { b.classList.remove('done'); b.textContent = '📋 复制'; }, 1500); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => flash(copy)).catch(() => {});
    } else {
      const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
      document.execCommand('copy'); ta.remove(); flash(copy);
    }
    return;
  }
  const exp = ev.target.closest('.ch-act[data-export]');
  if (exp) {
    const gi = +exp.dataset.export;
    const c = DATA.chapters[gi - 1]; if (!c) return;
    const blob = new Blob([chapterText(gi)], { type: 'text/markdown;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `第${gi}章_${(c.github || c.name).replace(/[\\/:*?"<>|]/g, '_')}_${DATA.date}.md`;
    document.body.appendChild(a); a.click(); dlToast(a.download);
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
    const b = exp; b.classList.add('done'); b.textContent = '✓ 已导出'; setTimeout(() => { b.classList.remove('done'); b.textContent = '⬇ 导出'; }, 1500);
  }
});

/* ---- 划线收藏 (书摘) ---- */
const HLS_KEY = 'hls-v1';
const getHls = () => { try { return store.get('hls') || []; } catch(e) { return []; } };
const setHls = h => store.set('hls', h);
let hlBar = null;
function showHlBar(x, y) {
  if (!hlBar) {
    hlBar = document.createElement('div');
    hlBar.id = 'hlBar';
    hlBar.innerHTML = '<button data-act="hl">✍️ 划线</button><button data-act="sr">🔍 搜索</button><button data-act="kw">🎯 关注</button><button data-act="sh">📤 分享</button>';
    hlBar.style.cssText = 'position:fixed;z-index:95;display:flex;gap:6px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:5px 7px;box-shadow:0 4px 16px rgba(0,0,0,.18)';
    hlBar.querySelectorAll('button').forEach(b => {
      b.style.cssText = 'border:none;background:transparent;color:var(--ink);border-radius:8px;padding:5px 10px;font-size:.85em;cursor:pointer;font-family:inherit';
      b.addEventListener('mouseenter', () => b.style.background = 'var(--bg)');
      b.addEventListener('mouseleave', () => b.style.background = 'transparent');
    });
    hlBar.addEventListener('click', ev => {
      const b = ev.target.closest('button'); if (!b) return;
      const act = b.dataset.act;
      if (act === 'hl') { saveHl(); return; }
      if (act === 'sh') { shareCardFromSel(); return; }
      const sel = getSelection(); if (!sel || sel.isCollapsed) return;
      const txt = sel.toString().trim().slice(0, 60);
      hideHlBar();
      if (!txt) return;
      if (act === 'sr') {
        openSearch(); spInput.value = txt; doSearch();
      } else if (act === 'kw') {
        const kws = getKws();
        if (!kws.includes(txt)) { kws.push(txt); setKws(kws); renderChips(); }
        highlightChapter(cur);
        openKv();
      }
    });
    document.body.appendChild(hlBar);
  }
  hlBar.style.left = Math.min(x, innerWidth - 160) + 'px';
  hlBar.style.top = (y + 12) + 'px';
  hlBar.style.display = 'flex';
}
function hideHlBar() { if (hlBar) hlBar.style.display = 'none'; }
function saveHl() {
  const sel = getSelection(); if (!sel || sel.isCollapsed) return;
  const r = sel.getRangeAt(0);
  const ch = r.startContainer.parentElement?.closest('.chapter');
  let gi;
  if (ch) gi = +ch.id.replace('ch-', '');
  else {
    const cc = r.startContainer.parentElement?.closest('.cmp-card');   // 对比视图内划线
    if (!cc) return;
    gi = DATA.chapters[+cc.dataset.i].gi;
  }
  const text = sel.toString().trim().slice(0, 300);
  if (!text) return;
  const hls = getHls();
  if (!hls.some(h => h.gi === gi && h.text === text)) hls.push({ gi, text, ts: Date.now() });
  setHls(hls);
  try { const span = document.createElement('mark'); span.className = 'hl'; span.textContent = text; r.surroundContents(span); } catch(e) {}
  sel.removeAllRanges(); hideHlBar();
}
document.addEventListener('mouseup', e => {
  const sel = getSelection();
  if (!sel || sel.isCollapsed || sel.toString().trim().length < 4) { setTimeout(hideHlBar, 200); return; }
  if (e.target.closest('#searchPanel') || e.target.closest('#drawer') || e.target.closest('#kvPanel')) return;
  lastSelAt = Date.now();
  showHlBar(e.clientX, e.clientY);
});
document.addEventListener('scroll', hideHlBar, { passive: true });
/* 重开页面时还原划线 (幂等: 每章只处理一次) */
const hlDone = new Set();
function restoreHls() {
  const hls = getHls();
  if (!hls.length) return;
  hls.forEach(h => {
    if (hlDone.has(h.gi)) return;
    const el = document.getElementById('ch-' + h.gi);
    if (!el) return;
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let n;
    while ((n = walker.nextNode())) {
      const i = n.textContent.indexOf(h.text);
      if (i >= 0) {
        const span = document.createElement('mark'); span.className = 'hl';
        const mid = n.splitText(i); mid.splitText(h.text.length);
        mid.parentNode.replaceChild(span, mid); span.textContent = h.text;
        break;
      }
    }
    hlDone.add(h.gi);
  });
}
/* 书摘面板(复用搜索面板结构) */
function openHls() {
  closeKv(); closeSearch();
  const hls = getHls();
  spList.innerHTML = hls.length ? hls.slice().reverse().map(h => {
    const c = DATA.chapters[h.gi - 1];
    return `<button class="sp-item" data-i="${h.gi-1}">
      <div class="r1">第 ${h.gi} 章 · <b>${c ? c.name : ''}</b></div>
      <div class="r2"><mark>${h.text.replace(/&/g,'&amp;').replace(/</g,'&lt;')}</mark></div>
      <div class="r3">${new Date(h.ts).toLocaleString()}</div></button>`;
  }).join('') : `<div class="empty">还没有划线。选中正文文字，点「✍️ 划线收藏」。</div>`;
  spCount.innerHTML = hls.length ? `共 <b>${hls.length}</b> 条书摘` : '';
  spPanel.classList.add('show'); document.body.classList.add('no-scroll'); sp.open = true;
}
$('#hlsBtn').addEventListener('click', openHls);
document.addEventListener('keydown', ev => { if (ev.key === 'Escape' && sp.open) closeSearch(); if (ev.key === 'Escape' && document.getElementById('kvPanel').classList.contains('show')) closeKv(); });

/* ---- 朗读 (Web Speech API) ---- */
let speaking = false;
const speakBtn = $('#speakBtn');
function toggleSpeak() {
  if (speaking) { speechSynthesis.cancel(); speaking = false; speakBtn.classList.remove('on'); return; }
  if (!('speechSynthesis' in window)) return;
  const c = DATA.chapters[state.chapter];
  const u = new SpeechSynthesisUtterance();
  u.text = `第 ${c.gi} 章，${c.name}。主题：${c.theme}。` + c.notes.map(n => stripTags(n.content)).join('。');
  u.lang = 'zh-CN'; u.rate = 0.95;
  const zh = speechSynthesis.getVoices().find(v => v.lang.startsWith('zh'));
  if (zh) u.voice = zh;
  u.onend = () => { speaking = false; speakBtn.classList.remove('on'); };
  u.onerror = () => { speaking = false; speakBtn.classList.remove('on'); };
  speechSynthesis.cancel();
  speechSynthesis.speak(u);
  speaking = true; speakBtn.classList.add('on');
}
speakBtn.addEventListener('click', toggleSpeak);
if ('speechSynthesis' in window) speechSynthesis.getVoices();

/* ---- 自动夜间 (20:00-6:00 首次进入) ---- */
(function(){
  if (store.get('theme')) return;
  const h = new Date().getHours();
  if (h >= 20 || h < 6) document.body.dataset.theme = 'night';
})();

/* ---- 移动端滑动翻页 ---- */
// 2026-09-22 修（用户反馈：上下滑手感反了 / 误触发）：
//   ① 旧实现只记 clientX、只算 dx —— 上下滑时手指的水平抖动 >60px 就会误翻页。
//   ② 用户期望「手往上滑 = 下一章」（短视频/刷流式的直觉），旧实现只支持左右。
//   新逻辑三件套：
//     a) 主方向判定：横/纵谁的位移大走谁，且需明显占优(1.5x)，斜滑不翻页。
//     b) 横向：左滑=下一章，右滑=上一章（保持原直觉）。
//     c) 纵向：**只在页面已滚到边缘时才翻页**（电子书标准做法）——
//        页面还能往下滚时，上滑 = 继续读本章；已到底再上滑 = 下一章。
//        否则长章节会被翻页吃掉，读者永远读不到后半段。
let tX = null, tY = null;
window.addEventListener('touchstart', e => {
  if (sp.open || state.mode !== 'page') { tX = tY = null; return; }
  if (e.touches.length !== 1) { tX = tY = null; return; }   // 多指(缩放)不参与
  tX = e.touches[0].clientX;
  tY = e.touches[0].clientY;
}, { passive: true });
window.addEventListener('touchend', e => {
  if (tX === null) return;
  const dx = e.changedTouches[0].clientX - tX;
  const dy = e.changedTouches[0].clientY - tY;
  tX = tY = null;
  const ax = Math.abs(dx), ay = Math.abs(dy);

  // --- 横向占优：左右滑翻页 ---
  if (ax > 60 && ax > ay * 1.5) {
    dx < 0 ? pageNext() : pagePrev();
    return;
  }
  // --- 纵向占优：仅在滚动到边缘时翻页 ---
  if (ay > 80 && ay > ax * 1.5) {
    const atTop = window.scrollY <= 2;
    const atBottom = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 4;
    if (dy < 0 && atBottom) { pageNext(); return; }   // 已到底，再上滑 → 下一章
    if (dy > 0 && atTop) { pagePrev(); return; }      // 已到顶，再下滑 → 上一章
    // 否则：页面还能滚 → 交给浏览器正常滚动
  }
  // 斜向或未到边缘 → 不翻页
}, { passive: true });

/* ---- 沉浸模式 ---- */
function toggleImmersive() {
  const on = document.body.dataset.immersive === 'on';
  document.body.dataset.immersive = on ? 'off' : 'on';
  document.body.classList.remove('hover-top', 'hover-bottom');
  document.querySelectorAll('.tbtn.imm').forEach(b => b.classList.toggle('on', !on));
}
document.querySelectorAll('.tbtn.imm').forEach(b => b.addEventListener('click', toggleImmersive));
// 沉浸模式下鼠标移到顶/底部恢复工具条
window.addEventListener('mousemove', e => {
  if (document.body.dataset.immersive !== 'on') return;
  document.body.classList.toggle('hover-top', e.clientY < 80);
  document.body.classList.toggle('hover-bottom', e.clientY > window.innerHeight - 80);
});

/* ---- 工具条 ---- */
document.querySelectorAll('.tbtn.theme').forEach(b => b.addEventListener('click', () => { applyTheme(b.dataset.t); store.set('theme', b.dataset.t); }));
document.querySelectorAll('.tbtn.font').forEach(b => b.addEventListener('click', () => { applyFont(b.dataset.f); store.set('font', b.dataset.f); }));
$('#fsm').addEventListener('click', () => applyFs(-1));
$('#fsp').addEventListener('click', () => applyFs(+1));
$('#fsr').addEventListener('click', () => { state.fs = 0; document.documentElement.style.setProperty('--fs','100%'); updateFsBtns(); });
document.querySelectorAll('.tbtn.mode').forEach(b => b.addEventListener('click', () => setMode(b.dataset.m)));

/* ---- 封面 ---- */
$('#cover').addEventListener('click', () => {
  $('#cover').classList.add('hide');
  applyTheme(state.theme); applyFont(state.font); applyFs(0); updateFsBtns();
  tocHandle = buildToc();
  setMode(state.mode);
  setTimeout(() => $('#cover').remove(), 700);
});

/* ---- 打印 ---- */
window.addEventListener('beforeprint', () => { for (let j = 0; j < N; j++) renderScroll(j); });

/* ---- 启动 ---- */
applyTheme(state.theme);
applyFont(state.font);
updateFsBtns();
"""

HTML_TPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>链上套利残酷共学 · 第__DAY__天打卡笔记（__DATE__）</title>
<style>__CSS__</style>
</head>
<body data-mode="page" data-theme="paper" data-font="serif">
<div id="cover">
  <div class="book">
    <div class="ser">INTENSIVE CO-LEARNING</div>
    <h1>链上套利残酷共学</h1>
    <div class="vol">第 __DAY__ 天 · 打卡笔记</div>
    <div class="meta">__DATE__<br>__TOTAL__ 人打卡 · __NVOL__ 卷<br>编者：一人AI共创 · 阿进</div>
    <div class="open">☰ 点 击 打 开 书 籍</div>
  </div>
</div>
<div id="topbar">
  <div id="progress"><i></i></div>
  <div id="tools">
    <span class="brand">第 __DAY__ 天 · 打卡笔记 · __DATE__</span>
    <button class="tbtn mode on" data-m="page">翻阅</button>
    <button class="tbtn mode" data-m="scroll">滚动</button>
    <button class="tbtn theme on" data-t="paper">米白</button>
    <button class="tbtn theme" data-t="sepia">暖黄</button>
    <button class="tbtn theme" data-t="night">夜间</button>
    <button class="tbtn font on" data-f="serif">宋体</button>
    <button class="tbtn font" data-f="kai">楷体</button>
    <button class="tbtn font" data-f="sans">黑体</button>
    <button class="tbtn" id="fsm">A-</button>
    <button class="tbtn" id="fsr">A</button>
    <button class="tbtn" id="fsp">A+</button>
    <button class="tbtn imm">沉浸</button>
    <button class="tbtn" id="speakBtn" title="朗读本章">🔊</button>
    <button class="tbtn" id="hlsBtn" title="我的书摘">📝</button>
    <button class="tbtn" id="searchBtn" title="搜索 (Ctrl+K)">🔍 搜索</button>
    <button class="tbtn" id="kwBtn" title="关注词高亮">🎯 关注</button>
    <button class="tbtn" id="qaBtn" title="问书（AI 答疑）">🤖 问书</button>
    <button class="tbtn" id="sponsorBtn" title="请作者喝咖啡">☕</button>
  </div>
</div>
<button id="drawerBtn" title="目录">☰</button>
<div id="mask"></div>
<div id="drawer">
  <div class="dh"><h2>目 录</h2><button id="drawerClose">✕</button></div>
  <div class="dbf"><input id="tocFilter" placeholder="🔍 搜索目录（几百篇也能秒找）…" autocomplete="off"></div>
  <div class="db" id="dlist"></div>
  <div id="dgoBar"><button id="dgoTop" title="目录回到最上面">▲</button><button id="dgoBot" title="目录跳到最下面">▼</button></div>
</div>
<div id="searchPanel" class="hidden">
  <div class="sp-head"><h2>搜 索</h2><input id="spInput" type="text" placeholder="输入关键词：作者 / 主题 / 笔记内容…" autocomplete="off"><button id="spClose">✕</button></div>
  <div class="sp-body" id="spList"></div>
  <div class="sp-foot" id="spCount"></div>
</div>
<div id="kvPanel" class="hidden">
  <div class="sp-head"><h2>关 注</h2><textarea id="kvInput" rows="3" placeholder="输入关注词，回车添加（支持多行 / 逗号 / 顿号分隔，如：&#10;AI&#10;套利, 合约）" autocomplete="off"></textarea><button id="kvClose">✕</button></div>
  <div class="sp-body" id="kvBody">
    <div class="kv-tip">💡 输入你在意的概念，全书自动高亮；可一键生成「上下文速览页」。</div>
    <div class="kv-chips" id="kvChips"></div>
    <div class="kv-actions">
      <button id="kvToggle" class="kv-on">💡 一键高亮：开</button>
      <button id="kvDigest">📑 生成速览页</button>
    </div>
  </div>
</div>
<div id="qaPanel" class="hidden">
  <div class="sp-head"><h2>问 书</h2><span class="qa-sub">🤖 基于全书内容的 AI 答疑</span><button id="qaClose">✕</button></div>
  <div class="sp-body" id="qaBody">
    <div class="qa-tip">💡 输入你的问题，我会先检索书中相关章节，再给出基于原文的回答（联网调用 DeepSeek API）。</div>
    <textarea id="qaInput" rows="3" placeholder="例如：今天大家的笔记里，套利策略出现最多的关键词是什么？" autocomplete="off"></textarea>
    <div class="qa-actions">
      <button id="qaAsk" class="kv-on">🤖 提问</button>
      <span class="qa-key-line">API Key：<input id="qaKey" type="password" placeholder="留空使用默认" style="width:160px"><button id="qaKeySave" class="qa-mini" title="保存到本机">存</button></span>
    </div>
    <div class="qa-ans" id="qaAns"></div>
  </div>
</div>
<div id="kvView" class="hidden">
  <div class="cv-head"><h2>关键词速览</h2><span id="kvDigestTitle" class="cv-t"></span>
    <button id="kvDigestSel" class="cv-export" title="全选/清空命中条目">☑ 全选</button>
    <button id="kvDigestExportSel" class="cv-export" title="导出勾选的条目为 Markdown">⬇ 导出所选</button>
    <button id="kvDigestCopy" class="cv-export" title="复制速览全文">📋 复制</button>
    <button id="kvDigestExport" class="cv-export" title="导出全部为 Markdown">⬇ 全部</button>
    <button id="kvDigestClose">✕</button></div>
  <div class="kv-body" id="kvDigestBody"></div>
</div>
<div id="cmpView" class="hidden">
  <div class="cv-head"><h2>对 比</h2><span id="cmpTitle" class="cv-t"></span>
    <button id="cmpSync" class="cv-export" title="开启后各篇同步滚动，对比阅读">🔗 同步</button>
    <button id="cmpExport" class="cv-export" style="display:none" title="导出全部对比篇为 Markdown">⬇ 导出合集</button>
    <button id="cmpClose">✕</button></div>
  <div class="cv-body" id="cmpBody"></div>
</div>
<div id="clickL"></div>
<div id="clickR"></div>
<div id="pageview"></div>
<div id="scrollview">
  <nav class="toc"><h2>目 录</h2><div id="tocbody"></div></nav>
  <main class="scroll-main" id="scrollmain"></main>
</div>
<div id="bottombar">
  <button class="navbtn" id="prev">← 上一章</button>
  <span class="pos" id="pos">第 1 章 / 共 __TOTAL__ 章</span>
  <button class="navbtn" id="next">下一章 →</button>
</div>
<div id="goBar">
  <button id="goTop" title="回到顶部">▲</button>
  <button id="goBottom" title="跳到底部">▼</button>
</div>
<div id="dlToast" class="hidden"><span id="dlMsg"></span><button id="dlCopyPath">📋 复制路径</button></div>
<div id="shareModal" class="hidden"><div id="shareBox"><div class="cv-head"><h2>📤 分享卡片</h2><button id="shareClose" class="cv-close">✕</button></div><canvas id="shareCanvas" width="720" height="960"></canvas><div id="shareActs"><button id="shareDl">⬇ 下载 PNG</button><button id="shareCpy">📋 复制图片</button><button id="shareNative">📱 手机分享</button></div></div></div>
<script>__QR_LIB__</script>
<script>__JS__</script>
</body>
</html>
"""
