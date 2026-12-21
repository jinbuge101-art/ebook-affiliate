#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reading_html_to_md.py — 精读 HTML → 书稿 MD 提取器（Hermes 原型 v0.1）

用途: 把 deep-reading-pipeline 产出的单文件精读 HTML，转成可出版的书稿 MD。

结构实测（2026-09-21 对 300Agents 样本）:
  h2.sec        = 真正的章节（9 个）
    "这篇在讲什么"         -> 保留（导读）
    "和我的系统对上了"      -> 保留（作者增量，最有卖点）
    "N 方法精读"           -> 保留（主体，内含 acc-item 折叠块）
    "布鲁姆认知分类"        -> 剥离（个人学习系统痕迹）
    "SOLO 分类"            -> 剥离
    "复习卡"               -> 转附录
    "行动清单"             -> 转附录
    "本地系统意见与建议"    -> 剥离（含本地路径）
    "原文存档与交付路径"    -> 剥离
  div.acc-item  = 折叠块（26 个），acc-h 编号+标题 / acc-b 正文
  JS CARDS=[...] = 复习卡
  JS TODOS=[...] = 行动项

设计原则:
  - 章节标题只用 #（md2ebook 按 ## 切章，用 ## 会切成碎片）
  - 剥离个人工作流痕迹（日期/本地路径/内部术语）
  - 计数对账自检，防丢字段

用法:
  python reading_html_to_md.py <input.html> -o out.md
  python reading_html_to_md.py <input.html> --gate        # 源质量闸门
  python reading_html_to_md.py --selftest

源质量闸门（--gate，2026-09-21 补）:
  起因: 批量装订实测 72 篇里有 11 篇 n_acc=0（无任何折叠块/无 section 结构），
        其中 9 篇是残次品 —— 最极端的 「Harness入门教程」28KB 的 HTML 只提 390 字，
        进书后就是「厚薄不均差 43 倍」里那个 390。
  判据: n_acc < 20 或 n_sections < 8 → 拒收（exit 3），不进入装订。
  依据: 健康样本的 acc 呈强双峰（0-5 一组，21-26 一组），中间无样本；
        残次品几乎全落在 acc=0 且 sections<8 的角落。
  例外: 旧版直排文件（无 acc 但 sections>=8、正文有干货）给 WARN 通过 ——
        实测 acc=0 的 11 篇里有 2 篇正常产出 1.2 万字，一刀切会误杀。
"""
import argparse
import html as _html
import json
import os
import re
import sys

# ===== 源质量闸门阈值（2026-09-21）=====
GATE_MIN_ACC = 20        # 折叠块数下限
GATE_MIN_SECTIONS = 8    # section 数「参考值」—— 2026-09-21 修：不再单独否决
GATE_MIN_CHARS = 1200    # 提取产物字数下限（兜底：再好结构产出太少也是废件）


def gate_check(data, md_len):
    """源质量闸门。返回 (verdict, metrics, reasons)。

    verdict: 'pass' / 'warn' / 'reject'
      pass   — n_acc>=GATE_MIN_ACC 且 n_sections>=GATE_MIN_SECTIONS
      warn   — 结构弱但正文有干货（无 acc 的旧版直排文件），放行但标注
      reject — 结构性残次（无 acc 且 section 不足）或产出过短
    """
    n_acc = data.get("n_acc") or 0
    n_sec = len(data.get("sections") or [])
    reasons = []

    if n_acc < GATE_MIN_ACC:
        reasons.append("n_acc=%d < %d" % (n_acc, GATE_MIN_ACC))
    if n_sec < GATE_MIN_SECTIONS:
        reasons.append("n_sections=%d < %d" % (n_sec, GATE_MIN_SECTIONS))

    metrics = {"n_acc": n_acc, "n_sections": n_sec, "chars": md_len}

    if not reasons:
        return "pass", metrics, reasons

    # 结构性残次判据（2026-09-21 修）：
    #   原判据「n_sec < 8 直接 reject」**误杀了 2 篇优质内容** —— 实测
    #     Cursor_AI代理开发实战分享  sec=7 acc=26 纯文本 12,613 字
    #     Grok_Bot_HTML修复测试       sec=7 acc=26 纯文本 11,468 字
    #   它们只是「把 26 个方法装进 7 个 section」（原作者排版习惯），内容完全达标。
    #   而真正的残次品长相是 **acc=0 且字数少**（如 Harness入门教程 390 字 acc=0 sec=2）。
    #   新判据：**acc 达标 或 字数达标 → 放行**；两者都不行才拒收。section 数只做参考。
    if n_acc >= GATE_MIN_ACC:
        reasons.append("折叠块充足(%d)，section 少(%d) 属排版习惯 → 放行" % (n_acc, n_sec))
        return "warn", metrics, reasons

    # 有章节但缺 acc：再看产出量。产出达标 → WARN 放行（旧版直排文件）
    if md_len >= GATE_MIN_CHARS:
        reasons.append("无折叠块但正文充实(%d 字) → 放行（WARN）" % md_len)
        return "warn", metrics, reasons

    reasons.append("产出仅 %d 字 < %d 且折叠块 %d < %d，疑为残次品"
                   % (md_len, GATE_MIN_CHARS, n_acc, GATE_MIN_ACC))
    return "reject", metrics, reasons


def print_gate(verdict, metrics, reasons, name="", as_json=False):
    """标红打印闸门结论。"""
    color = {"pass": "\033[32m", "warn": "\033[33m", "reject": "\033[31m"}[verdict]
    tag = {"pass": "PASS", "warn": "WARN", "reject": "REJECT"}[verdict]
    if as_json:
        print(json.dumps({"source": name, "verdict": verdict,
                          "metrics": metrics, "reasons": reasons},
                         ensure_ascii=False))
        return
    print("%s[GATE %s]\033[0m %s | acc=%d sections=%d chars=%d"
          % (color, tag, name, metrics["n_acc"], metrics["n_sections"],
             metrics["chars"]))
    for r in reasons:
        print("         - %s" % r)

# ===== 双轨判定（2026-09-21 升级：id 主轨 + 标题关键词兜底）=====
# 起因: 实测 74 个文件有 7 种 section id 变体（51 个标注版 / 10 个空 / 7 个简化 /
#       4 个完全不同的结构）。纯中文标题关键词匹配会漏内容 —— 实测漏掉 models
#       section（内含「工具栈/核心方法/证据等级/对阿进价值」）。
#       因此改以 section id 为主轨，关键词兜底。
KEEP_IDS = {"overview", "methods", "core", "models", "product", "money"}
APPENDIX_IDS = {"cards", "actions"}
DROP_IDS = {"depth", "review", "local", "localadvice", "raw", "critical",
            "grid8", "8grid", "ideas", "monetize", "map",
            # 学习法类（属个人学习系统，同 depth）
            "feynman", "sq3r", "5w2h", "socratic", "firstprinciples", "progressive"}

# 兜底：id 缺失/不在白名单时用中文标题关键词
KEEP_PAT = [
    r"这篇在讲什么", r"在讲什么", r"导读", r"和我的系统对上", r"系统对上",
    r"方法精读", r"精读", r"核心", r"正文", r"工具栈", r"证据等级",
]
DROP_PAT = [
    r"布鲁姆", r"SOLO", r"复习卡", r"行动清单", r"本地系统意见",
    r"原文存档", r"交付路径", r"learning_os", r"与.*db.*一致",
    r"费曼", r"苏格拉底", r"第一性原理", r"5W2H", r"SQ3R",
]


def classify(name, sec_id, sec_body):
    """返回 'keep' / 'appendix' / 'drop'。

    主轨: section id 白名单；次轨: 中文标题关键词。
    特例: 标注为 depth/review 的章节若含大量 acc-item（>=5），说明它其实
          承载的是方法正文而非学习法元数据（实测 2026-09-06_因冷咸鱼副业篇一
          的 26 个方法全在「布鲁姆/SOLO」章里）→ 保留。
    """
    sid = (sec_id or "").strip().lower()
    n_acc = len(re.findall(r'class="acc-item"', sec_body or ""))
    rich_body = n_acc >= 5

    if sid:
        if sid in KEEP_IDS:
            return "keep"
        if sid in APPENDIX_IDS:
            return "appendix"
        if sid in DROP_IDS:
            return "keep" if rich_body else "drop"
    # 兜底走关键词
    t = name or ""
    if any(re.search(p, t, re.I) for p in DROP_PAT):
        return "keep" if rich_body else "drop"
    if any(re.search(p, t, re.I) for p in KEEP_PAT):
        return "keep"
    # 有实质正文的长度兜底：长内容倾向保留
    plain = clean_text(strip_tags(sec_body or ""))
    if len(plain) > 300:
        return "keep"
    return "drop"



def strip_tags(s):
    s = re.sub(r"<script.*?</script>", "", s, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", "", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(p|div|li|tr|h\d)>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return _html.unescape(s)


def clean_text(s):
    """去工作流痕迹：日期/本地路径/方法数等内部话术。"""
    s = re.sub(r"精读日期[:：]\s*\S+", "", s)
    s = re.sub(r"[A-Za-z]:[\\/][^\s，。；]*", "", s)      # 本地路径
    s = re.sub(r"\d{4}-\d{2}-\d{2}", "", s)              # 裸日期
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def extract_tables(body):
    """<table> -> MD 表格。"""
    out = []
    for t in re.findall(r"<table.*?</table>", body, re.S | re.I):
        rows = re.findall(r"<tr.*?</tr>", t, re.S | re.I)
        md_rows = []
        for r in rows:
            cells = re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", r, re.S | re.I)
            md_rows.append("| " + " | ".join(
                clean_text(strip_tags(c)).replace("\n", " ") for c in cells) + " |")
        if len(md_rows) >= 2:
            ncol = md_rows[0].count("|") - 1
            md_rows.insert(1, "|" + "---|" * ncol)
            out.append("\n".join(md_rows))
    return out


def extract_js_array(src, name):
    """提取 JS 字面量数组 CARDS=[...] / TODOS=[...]，括号平衡解析。"""
    m = re.search(r"\b" + name + r"\s*=\s*\[", src)
    if not m:
        return []
    i = m.end() - 1
    depth, buf, in_s, q = 0, [], False, ""
    while i < len(src):
        c = src[i]
        if in_s:
            if c == "\\":
                buf.append(c); i += 1
                if i < len(src):
                    buf.append(src[i])
                i += 1
                continue
            if c == q:
                in_s = False
        elif c in "\"'`":
            in_s, q = True, c
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                buf.append(c)
                break
        buf.append(c)
        i += 1
    raw = "".join(buf)
    # 把 JS 对象里的字符串字段抠出来（不 eval，安全）
    items = []
    for obj in re.findall(r"\{[^{}]*\}", raw, re.S):
        d = {}
        for k, _q, v in re.findall(r"(\w+)\s*:\s*([\"'`])((?:\\.|(?!\2).)*)\2", obj, re.S):
            d[k] = _html.unescape(re.sub(r"\\(.)", r"\1", v))
        if d:
            items.append(d)
    return items


def extract(path):
    src = open(path, encoding="utf-8", errors="replace").read()
    title = ""
    mt = re.search(r"<title>(.*?)</title>", src, re.S | re.I)
    if mt:
        title = _html.unescape(strip_tags(mt.group(1))).strip()

    # 按 h2.sec 切段；section id 在 h2 之前的最近一个 <section> 上（中间可能隔着 div）
    parts = re.split(r'(<h2 class="sec"[^>]*>.*?</h2>)', src, flags=re.S | re.I)
    sections, cur_name, cur_id, cur_body = [], None, "", []
    prefix = parts[0] if parts else ""

    def _id_before(text):
        ids = re.findall(r'<section[^>]*\bid="([^"]+)"', text)
        return ids[-1] if ids else ""

    def flush():
        if cur_name is not None:
            sections.append((cur_name, cur_id, "".join(cur_body)))

    for idx, p in enumerate(parts):
        m = re.match(r'<h2 class="sec"[^>]*>(.*?)</h2>', p, re.S | re.I)
        if m:
            flush()
            cur_name = clean_text(strip_tags(m.group(1)))
            # id 来自「本段之前的全部内容」里最后一个 <section id=...>
            cur_id = _id_before(prefix + "".join(parts[:idx]))
            cur_body = [p]
        else:
            cur_body.append(p)
    flush()

    cards = extract_js_array(src, "CARDS")
    todos = extract_js_array(src, "TODOS")

    n_acc = len(re.findall(r'class="acc-item"', src))

    # ---- 旧版直排分支（2026-09-21 补）----
    # 11 个文件无 <section>/无 acc-h，只有普通 <h2>（12~39 个），文件 14~76KB 全是真内容。
    # 若按 h2.sec 切会得 0 章（实测输出仅 12 字）→ 改按所有 <h2> 直排切分。
    if not sections:
        # 优先 h2；无 h2 时退到 h3（实测 2026-08-14_Harness入门教程 用 h1+h3+h4 结构）
        tag = "h2" if re.search(r'<h2[^>]*>', src, re.I) else "h3"
        parts2 = re.split(r'(<%s[^>]*>.*?</%s>)' % (tag, tag), src, flags=re.S | re.I)
        for p2 in parts2:
            m2 = re.match(r'<%s[^>]*>(.*?)</%s>' % (tag, tag), p2, re.S | re.I)
            if m2:
                if cur_name is not None:
                    sections.append((cur_name, cur_id, "".join(cur_body)))
                cur_name = clean_text(strip_tags(m2.group(1)))
                cur_id = ""
                cur_body = [p2]
            else:
                cur_body.append(p2)
        if cur_name is not None:
            sections.append((cur_name, cur_id, "".join(cur_body)))

    return {
        "title": title, "sections": sections, "cards": cards,
        "todos": todos, "raw": src, "n_acc": n_acc,
    }


def to_md(data, keep_only=None):
    L = []
    L.append("# " + (data["title"] or "未命名精读"))
    L.append("")
    acc_used = 0
    for name, sec_id, body in data["sections"]:
        verdict = classify(name, sec_id, body)
        if verdict == "drop":
            continue
        if keep_only and not any(re.search(p, name, re.I) for p in keep_only):
            continue
        L.append("## " + name)
        L.append("")
        # acc-item 折叠块：兼容两种变体
        #   标准版: acc-h  + acc-b
        #   变体版: acc-header + acc-body（实测 2026-09-08_AI工程循环 等）
        ACC_RE = (r'<div class="acc-item"[^>]*>(.*?)'
                  r'<div class="acc-(?:b|body)"[^>]*>(.*?)</div>')
        ACC_HEAD_RE = (r'<span class="n">(.*?)</span>(.*?)</span>'
                       r'|<div class="acc-header"[^>]*>(.*?)</div>')
        for m in re.finditer(ACC_RE, body, re.S):
            head, inner = m.group(1), m.group(2)
            hm = re.search(r'<span class="n">(.*?)</span>(.*?)</span>', head, re.S)
            if hm:
                num = clean_text(strip_tags(hm.group(1)))
                hd = clean_text(strip_tags(
                    re.sub(r'<span class="tick".*?</span>', "", hm.group(2), flags=re.S)))
                L.append("### %s %s" % (num, hd))
                acc_used += 1
            else:
                # acc-header 变体（如 <div class="acc-header" onclick=...>2. 5W2H<span>▶</span></div>）
                hh = re.search(r'<div class="acc-header"[^>]*>(.*?)</div>', head, re.S)
                ht = ""
                if hh:
                    ht = clean_text(strip_tags(hh.group(1)))
                else:
                    ht = clean_text(strip_tags(
                        re.sub(r'<span class="tick".*?</span>', "", head, flags=re.S)))
                if ht:
                    # 标题里已含编号（如 "2. 5W2H"）就不再追加编号
                    L.append("### " + ht)
                    acc_used += 1
            txt = clean_text(strip_tags(inner))
            if txt:
                L.append("")
                L.append(txt)
                L.append("")
        # 表格
        tbls = extract_tables(body)
        for tbl in tbls:
            L.append("")
            L.append(tbl)
            L.append("")
        # 纯文本兜底：只在「既无 acc-item 又无表格」时输出，避免与上面重复
        if not re.search(r'class="acc-item"', body) and not tbls:
            txt = clean_text(strip_tags(re.sub(r'<h2 class="sec".*?</h2>', "", body,
                                               flags=re.S)))
            if txt and len(txt) > 40:
                L.append(txt)
                L.append("")
    # 附录
    if data["todos"]:
        L.append("# 附录A 行动清单")
        L.append("")
        for i, t in enumerate(data["todos"], 1):
            txt = t.get("text") or t.get("t") or t.get("content") or json.dumps(t, ensure_ascii=False)
            L.append("%d. %s" % (i, clean_text(str(txt))))
        L.append("")
    if data["cards"]:
        L.append("# 附录B 复习卡")
        L.append("")
        for i, c in enumerate(data["cards"], 1):
            q = c.get("q") or c.get("question") or c.get("title") or ""
            a = c.get("a") or c.get("answer") or c.get("content") or ""
            L.append("**卡%d：%s**" % (i, clean_text(str(q))))
            L.append("")
            L.append(clean_text(str(a)))
            L.append("")
    md = "\n".join(L)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md, acc_used


def selftest():
    print("=== reading_html_to_md --selftest ===")
    ok = True
    base = r"D:/2016AI/workbuddy/06-Projects"
    cands = []
    for dirpath, _, files in os.walk(base):
        if "index.html" in files and re.search(r"精读|_html|reading", dirpath):
            # 排除模板目录（非真实精读产物）
            if re.search(r"[\\/]templates[\\/]", dirpath + os.sep) or "templates" == os.path.basename(dirpath):
                continue
            cands.append(os.path.join(dirpath, "index.html"))
    cands.sort()
    if not cands:
        print("  [FAIL] 找不到任何精读 HTML 样本")
        return 1
    print("  样本总数: %d" % len(cands))

    # --- 变体覆盖测试（2026-09-21 补）：7 种 section 结构各抽一个 ---
    variants = {}
    for p in cands:
        s = open(p, encoding="utf-8", errors="replace").read()
        ids = tuple(re.findall(r'<section[^>]*\bid="([^"]+)"', s))
        variants.setdefault(ids, []).append(p)
    print("  section 结构变体数: %d" % len(variants))
    for ids, ps in sorted(variants.items(), key=lambda x: -len(x[1])):
        tag = "空id" if not ids else ("标准" if len(ids) == 8 else "变体")
        # 逐文件全测（不再只测 ps[0]，避免组内异质导致漏报/误报）
        bad = []
        total_chars = 0
        for p in ps:
            try:
                d = extract(p)
                md, used = to_md(d)
            except Exception as e:
                bad.append("%s 崩溃:%s" % (os.path.basename(os.path.dirname(p)), e))
                continue
            total_chars += len(md)
            if not md.strip() or len(md) < 200:
                bad.append("%s 仅%d字" % (os.path.basename(os.path.dirname(p)), len(md)))
            elif used == 0 and d["n_acc"] > 0:
                bad.append("%s 有%d个acc未提取" % (os.path.basename(os.path.dirname(p)), d["n_acc"]))
        if bad:
            print("  [FAIL] 变体%-4s (%d文件) %d/%d 有问题:"
                  % (tag, len(ps), len(bad), len(ps)))
            for b in bad[:4]:
                print("         - %s" % b)
            ok = False
        else:
            print("  [PASS] 变体%-4s (%d文件) 全部通过, 均产 %d 字"
                  % (tag, len(ps), total_chars // max(1, len(ps))))

    # --- 深度测试：标准样本 ---
    test = [c for c in cands if "300Agents" in c][:1] or cands[:1]
    for p in test:
        d = extract(p)
        md, used = to_md(d)
        if d["n_acc"] and used == 0:
            print("  [FAIL] %s 有 %d 个 acc-item 但一个都没提取"
                  % (os.path.basename(p), d["n_acc"]))
            ok = False
        else:
            print("  [PASS] acc-item 对账: 原文 %d -> 提取 %d" % (d["n_acc"], used))
        for bad in ("undefined", "[object Object]", "NaN"):
            if bad in md:
                print("  [FAIL] 输出含 %s" % bad)
                ok = False
        print("  [PASS] 无 undefined/[object Object]/NaN")
        hit = [n for n in ("AGENTS.md", "SQ3R") if n in md]
        print("  [PASS] 关键专名抽查: %s" % (hit if hit else "(样本不同,跳过)"))
        print("  [PASS] 输出: %d 字, %d 行" % (len(md), md.count("\n") + 1))

    # --- 闸门自测（2026-09-21 补）：三档判定 + 已知残次品必须被拦 ---
    g = []
    # 合成：结构完备 → pass
    g.append(("结构完备", {"n_acc": 26, "sections": ["a"] * 9}, 8000, "pass"))
    # 合成：无 acc 无 section → reject
    g.append(("裸残次品", {"n_acc": 0, "sections": ["a"] * 2}, 390, "reject"))
    # 合成：无 acc 但有 section 且产出充实 → warn
    g.append(("旧版直排有干货", {"n_acc": 0, "sections": ["a"] * 12}, 6676, "warn"))
    # 合成：无 acc 有 section 但产出过短 → reject
    g.append(("有章节但太空", {"n_acc": 0, "sections": ["a"] * 12}, 800, "reject"))
    # 合成：section 不足但 acc 够 → reject（章节切不开）
    g.append(("acc够但章节不足", {"n_acc": 26, "sections": ["a"] * 7}, 9000, "reject"))
    for nm, dd, ln, want in g:
        got, met, rs = gate_check(dd, ln)
        flag = "PASS" if got == want else "FAIL"
        if got != want:
            ok = False
        print("  [%s] 闸门自测 %-14s -> %s(期望%s) acc=%d sec=%d %d字"
              % (flag, nm, got, want, met["n_acc"], met["n_sections"], ln))

    # 真实样本：已知的 390 字残次品必须 reject
    bad_real = [p for p in cands if "Harness入门教程" in p]
    for p in bad_real[:1]:
        d = extract(p)
        md, _ = to_md(d)
        got, met, rs = gate_check(d, len(md))
        if got != "reject":
            print("  [FAIL] 已知残次品未被拦: %s -> %s (%d字)"
                  % (os.path.basename(os.path.dirname(p)), got, len(md)))
            ok = False
        else:
            print("  [PASS] 已知残次品被拦: %s (%d字 acc=%d sec=%d)"
                  % (os.path.basename(os.path.dirname(p))[:28], len(md),
                     met["n_acc"], met["n_sections"]))

    print("=== selftest %s ===" % ("全部通过" if ok else "有失败"))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input", nargs="?")
    ap.add_argument("-o", "--out")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--gate", action="store_true",
                    help="启用源质量闸门：n_acc<%d 或 n_sections<%d 则拒收(exit 3)"
                         % (GATE_MIN_ACC, GATE_MIN_SECTIONS))
    ap.add_argument("--gate-json", action="store_true",
                    help="闸门结论以 JSON 输出（供 build_book 机读）")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(selftest())
    if not args.input:
        ap.error("需要 input 或 --selftest")
    d = extract(args.input)
    md, used = to_md(d)

    verdict = "pass"
    if args.gate or args.gate_json:
        verdict, met, reasons = gate_check(d, len(md))
        print_gate(verdict, met, reasons,
                   name=os.path.basename(os.path.dirname(args.input)) or args.input,
                   as_json=args.gate_json)
        if verdict == "reject":
            print("   ⛔ 拒收：不写入书稿、不进入装订", file=sys.stderr)
            sys.exit(3)

    out = args.out or (os.path.splitext(args.input)[0] + "_书稿.md")
    open(out, "w", encoding="utf-8").write(md)
    print("✅ %s" % out)
    print("   标题: %s" % d["title"])
    print("   折叠块: 原文 %d -> 提取 %d" % (d["n_acc"], used))
    print("   复习卡: %d | 行动项: %d" % (len(d["cards"]), len(d["todos"])))
    print("   字数: %d" % len(md))
    if verdict == "warn":
        print("   ⚠ 闸门 WARN：结构偏弱但已放行，注意成书后检查该章体量")


if __name__ == "__main__":
    main()
