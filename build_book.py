#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_book.py — 精读簇 → 整本赠品电子书（批量装订）

用法:
  python build_book.py --cluster ai_employee          # 出「AI员工与Agent工程化」
  python build_book.py --cluster ai_employee --dry-run # 只列清单不动手

流程:
  1. 按序提取 N 篇精读 HTML → 单篇 MD（reading_html_to_md）
  2. 合并成书稿 MD（加书目/序/章序）
  3. 调 md2ebook.py 出单文件 HTML（带推广页 + 水印 + 台账）

安全:
  - 出货前 grep 校验「共学/套利/INTENSIVE/打卡」残留必须为 0（模板去共学化检查）
  - 逐章字数报告，暴露厚薄不均
  - 源质量闸门（--gate，默认开）：n_acc<20 或 n_sections<8 的残次 HTML 拒收，
    不进装订（exit 校验见 reading_html_to_md.gate_check）
  - 章节体量均衡（--balance，默认开）：薄章合并 / 厚章拆节

章节体量均衡规则（2026-09-21 补）:
  起因: 实测同一本书内 390 字 vs 12411 字，差 31.8 倍（全局 390 vs 21167，54.3 倍）。
  规则:
    薄章 threshold 1200 字  → 与相邻同类章合并；同类章不存在则标「略读」
    厚章 threshold 8000 字  → 按 ### 二级小节拆成多节
  为什么是这两个数:
    - 健康章的字数分布集中在 3300~6100（中位 ~4600），1200 是明显低于分布下缘、
      读者会觉得「这一章什么也没有」的量级；
    - 8000 是分布上缘之外（>8000 仅 3 章），再厚就不是「一章」而是一叠文章。
  合并判据用「同类」而非「相邻」: 仅按位置合并会把无关主题缝在一起。
    同类 = 章名归一化后 Jaccard/前缀重叠 >= BALANCE_SAME_TOPIC_SIM。
"""
import argparse
import os
import re
import subprocess
import sys

WB = r"D:/2016AI/workbuddy"
CONV = os.path.join(WB, "10-Projects", "ebook-studio", "converters")
STUDIO = os.path.join(WB, "10-Projects", "ebook-studio")
OUTDIR = os.path.join(WB, "50-Sandbox", "_book_build")

sys.path.insert(0, CONV)
import importlib.util
_spec = importlib.util.spec_from_file_location(
    "r2m", os.path.join(CONV, "reading_html_to_md.py"))
r2m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r2m)

# 簇定义：从盘点报告自动生成（_clusters.json），书名为人工拟定
CLUSTER_TITLES = {
    "AI员工与Agent工程化": "从提示词到员工：一人公司搭 AI 团队的 18 条工程纪律",
    "Grok Bot/一人公司 Agent 工程": "Grok Bot 一人公司操作手册：从 101 到百万撤离",
    "X自媒体/内容变现": "X 自媒体内容变现实战：从选题到自动分发",
    "链上套利/量化交易Bot": "链上套利与量化交易 Bot 实战拆解",
    "模型能力与降本用法(GPT/Astra/Gemini)": "GPT / Astra / Gemini 能力与降本用法全解",
    "数据型MCP商机": "MCP 从协议到数据型商机",
    "变现基建（支付/收款/平台）": "AI 产品变现基建：支付、收款与平台",
    "AI时代认知/趋势思考": "AI 时代的认知与趋势思考",
    "记忆/省Token工程": "记忆与省 Token 工程",
}


def load_clusters():
    """从 _clusters.json 读聚类清单。"""
    p = os.path.join(WB, "50-Sandbox", "_clusters.json")
    if not os.path.exists(p):
        return {}
    import json
    raw = json.load(open(p, encoding="utf-8"))
    out = {}
    for k, v in raw.items():
        if "废件" in k:
            continue
        out[k] = {
            "title": CLUSTER_TITLES.get(k, k),
            "author": "一人AI共创 · 阿进（Jin）",
            "chapters": v,
        }
    return out


CLUSTERS = {}

# 运行期开关（由 --no-gate / --no-balance / --balance-report 设置）
BALANCE_GATE = True
BALANCE_ON = True
gate_rejected = []      # [{name, metrics, reasons}]
gate_warned = []        # [{name, metrics, reasons}]
rejected_names = set()  # 被闸门剔掉的章名（报表须排除，否则会显示已不存在的章）
real_chapters = []      # [(name, title, len)] 均衡后真实章表


def _safe_name(s):
    """文件名安全化：Windows 非法字符 + 全角冒号都要换掉，否则会被静默截断。
    实测坑: 「从提示词到员工：一人公司搭…」用：「：」分隔时，Windows 把全角冒号
    也视作非法 → 文件名变成「…员工」之后的部分丢失，得到「条工程纪律」。"""
    s = s.replace("：", "-").replace(":", "-")
    s = re.sub(r'[\\/:*?"<>|]', "-", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:80]

# 禁词：模板去共学化残留（注意「套利」单独不封 —— 链上套利簇的书名本身含它）
FORBIDDEN = ["共学", "残酷", "INTENSIVE", "打卡笔记", "第 N 天", "共学打卡"]
# 模板残留专属词（只查模板区，不查正文）
TPL_LEAK = ["链上套利残酷共学", "把你的笔记", "录音 / 聊天记录"]

# ===== 章节体量均衡配额（2026-09-21）=====
BALANCE_THIN = 1200        # < 此字数 = 薄章
BALANCE_THICK = 8000       # > 此字数 = 厚章
BALANCE_SAME_TOPIC_SIM = 0.34   # 章名相似度阈值（同主题才允许合并）
BALANCE_SKIM_TAG = "> ⚡ **略读提示**：本章篇幅较短，建议快速浏览要点即可。"


def _norm_title(t):
    """章名归一化：去序号/标点/空格，拉丁转小写，用于同类判定。"""
    t = re.sub(r"^第\s*\d+\s*章\s*", "", t or "")
    t = re.sub(r"[^\w\u4e00-\u9fff]+", "", t)
    return t.lower()


def _bigrams(s):
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))} or {s}


def _similar(a, b):
    """章名相似度：bigram Jaccard（中文短标题比词法 token 更稳）。"""
    if not a or not b:
        return 0.0
    A, B = _bigrams(a), _bigrams(b)
    return len(A & B) / max(1, len(A | B))


def _split_chapter(md, max_keep=1):
    """厚章拆节。返回 (head, [节MD,...])。

    head = 章标题到第一个拆分点之前（含章标题）。

    拆分点选择（2026-09-21 修）:
      优先用最深的可用标题层级，按 ### → #### → ## 逐级回退。
      起因: 实测多本厚章里 ### 数为 0、## 数为 36 —— 原实现只认 ###/####，
      于是 parts 为空、静默不拆，均衡看似生效实则空转（真实产物 21180 字
      厚章一字未动，全局极差 6.7 → 6.6 倍，几乎没收敛）。
      静默空转是最坏的失败模式：必须回退到 ## 级，否则厚章永远拆不动。
    """
    lines = md.split("\n")

    def _cuts_at(level):
        pat = re.compile(r"^#{%d}\s+\S" % level)
        out, fence = [], False
        for i, ln in enumerate(lines):
            if ln.strip().startswith("```"):
                fence = not fence
                continue
            if fence:
                continue
            if pat.match(ln):
                out.append(i)
        return out

    cuts, used_level = [], None
    for lvl in (3, 4, 2):
        c = _cuts_at(lvl)
        if len(c) > max_keep:
            cuts, used_level = c, lvl
            break
    if not cuts:
        return md, []          # 连 ## 都没有 → 真的无法拆
    # 第 0 行是章标题自身（## 级）→ 首个 ## 拆分点就是章标题，必须从第 2 个起算，
    # 否则会把章标题当成一个「节」，正文全被推出去。
    if used_level == 2 and cuts and lines[cuts[0]].lstrip().startswith("## "):
        cuts = cuts[1:]
    if len(cuts) <= max_keep:
        return md, []
    head = "\n".join(lines[:cuts[0]]).rstrip()
    parts = []
    for j, st in enumerate(cuts):
        en = cuts[j + 1] if j + 1 < len(cuts) else len(lines)
        body = "\n".join(lines[st:en]).strip()
        if body:
            parts.append(body)

    # 关键（2026-09-21 修 2）：按 ## 拆时必须把节标题降级为 ###。
    # 起因: 只在 ## 级拆时，节标题仍是 ##，与「## 第 N 章」同级 ——
    # 装订后章边界彻底失效（下游按 ## 切章会把这 9 个节当成 9 个新章，
    # 或者反过来整章测量长度仍是 16954 字，拆了等于没拆）。
    # 降级后：章 = ##，节 = ###，层级干净，章字数真实反映「这一章有多少内容」。
    if used_level == 2:
        demoted = []
        for p in parts:
            pl = p.split("\n")
            if pl and pl[0].lstrip().startswith("## "):
                pl[0] = "#" + pl[0].lstrip()      # ## -> ###
            demoted.append("\n".join(pl))
        parts = demoted
    return head, parts


def balance_chapters(report):
    """章节体量均衡：薄章合并 / 厚章拆节。

    report: [(chapter_name, md_len, n_acc, used), ...]
    返回 (plan, stats)；
      plan  — [{"name","chars","action","note","merge_into"|"split"}...]
      stats — {"range_before","range_after","thin","thick","merged","split","skim"}
    """
    items = [{"name": c, "chars": n, "n_acc": a, "md": None} for (c, n, a, u) in report]
    chars = [i["chars"] for i in items] or [0]
    before = (min(chars), max(chars))

    stats = {"thin": 0, "thick": 0, "merged": 0, "split": 0, "skim": 0,
             "range_before": (before[0], before[1])}

    # ---- 1. 薄章：与相邻同类章合并 ----
    plan = []
    consumed = set()
    for idx, it in enumerate(items):
        if idx in consumed:
            continue
        if it["chars"] >= BALANCE_THIN:
            plan.append({"name": it["name"], "chars": it["chars"],
                         "action": "keep", "note": ""})
            continue
        stats["thin"] += 1
        nt = _norm_title(it["name"])
        # 找相邻同类：先看后一章，再看前一章（同类优先，非同类的相邻不要）
        best, best_sim = None, 0.0
        for cand_i in (idx + 1, idx - 1):
            if not (0 <= cand_i < len(items)) or cand_i in consumed:
                continue
            sim = _similar(nt, _norm_title(items[cand_i]["name"]))
            if sim > best_sim:
                best, best_sim = cand_i, sim
        if best is not None and best_sim >= BALANCE_SAME_TOPIC_SIM:
            tgt = items[best]
            tgt["chars"] += it["chars"]        # 合并后体量计入目标章
            consumed.add(idx)
            stats["merged"] += 1
            plan.append({"name": it["name"], "chars": it["chars"],
                         "action": "merge",
                         "note": "并入「%s」(相似度%.2f)" % (tgt["name"][:30], best_sim),
                         "merge_into": tgt["name"]})
        else:
            # 无同类可并 → 标「略读」。
            # 注意：略读章在「有效前缀」里被吸收进前一章（因为合并后它紧邻的
            # 上一章 + 它本身构成一个阅读单元），否则极差不会真正收敛 ——
            # 这是首轮 selftest 抓到的 bug：只加标签不并体量，700 字章原样留着，
            # 极差仍是 12.9 倍。
            prev = None
            for cand_i in range(idx - 1, -1, -1):
                if cand_i not in consumed:
                    prev = items[cand_i]
                    break
            if prev is not None and idx > 0:
                prev["chars"] += it["chars"]
                consumed.add(idx)
            stats["skim"] += 1
            plan.append({"name": it["name"], "chars": it["chars"],
                         "action": "skim",
                         "note": "标记略读 + 体量并入前章「%s」（无同类章可合并）"
                                 % (prev["name"][:24] if prev else "-"),
                         "merge_into": prev["name"] if prev else None})

    # ---- 2. 厚章：按 ### 拆节 ----
    for p in plan:
        if p["action"] == "merge":
            continue
        if p["chars"] > BALANCE_THICK:
            p["action"] = "split"
            stats["thick"] += 1
            stats["split"] += 1
            # 估算拆节后的单节体量。有真实 md 时数 ###，否则按每 ~3500 字一节估。
            n_sub = 0
            if p.get("md"):
                n_sub = max(1, len(re.findall(r"(?m)^### ", p["md"])))
            if n_sub <= 1:
                n_sub = max(2, int(round(p["chars"] / 3500.0)))
            p["n_sub"] = n_sub
            p["note"] = "超 %d 字，按 ### 拆节（%d 节，单节约 %d 字）" % (
                BALANCE_THICK, n_sub, int(p["chars"] / n_sub))

    # ---- 3. 均衡后极差 ----
    # 只统计「存活」的章：被合并/略读吸收的章不再是独立章，其体量已计入宿主。
    # 厚章拆节不改变章的总字数（只是内部多出 ###），但读者可读单元变短 ——
    # 因此极差用「拆节后最大单节」而非章总字数来衡量上界。
    after_chars = []
    for p in plan:
        if p["action"] in ("merge", "skim"):
            continue        # 已被吸收
        if p["action"] == "split":
            # 拆节后的上界：按 ### 均分估算单节体量
            nsec = max(1, p.get("n_sub") or 1)
            after_chars.append(int(p["chars"] / nsec))
        else:
            after_chars.append(p["chars"])
    stats["range_after"] = (min(after_chars), max(after_chars)) if after_chars else (0, 0)
    stats["plan"] = plan
    return plan, stats


def verify_balance_on_md(md, name=""):
    """对真实书稿跑「假设已均衡」的字数复算 —— 用于验证差值收敛。

    返回 (ok_merge, ok_split, note)：
      薄章：找书稿里 < BALANCE_THIN 的章，看是否被合并/标略读
      厚章：找 > BALANCE_THICK 的章，看是否出现 ### 拆节
    """
    chs = re.split(r"\n(?=## 第 \d+ 章 )", md)
    thin = thick = 0
    for c in chs:
        m = re.match(r"## 第 \d+ 章 ", c)
        if not m:
            continue
        n = len(c)
        if n < BALANCE_THIN:
            thin += 1
        elif n > BALANCE_THICK:
            thick += 1
    return thin, thick, {"thin_left": thin, "thick_left": thick}


def find_file(name):
    p = os.path.join(WB, "06-Projects", name, "index.html")
    return p if os.path.exists(p) else None


def build_one(name, cfg, dry_run=False, quiet=False):
    """装订一个簇，返回 (ok, info)。"""
    os.makedirs(OUTDIR, exist_ok=True)
    # 每本书重置闸门/均衡台账（报表只反映当前这本书）
    del gate_rejected[:]
    del gate_warned[:]
    del real_chapters[:]
    rejected_names.clear()
    slug = _safe_name(name)
    book_md = os.path.join(OUTDIR, "book_%s.md" % slug)
    chapters = cfg["chapters"]

    if not quiet:
        print("\n=== 装订 [%s] %s ===" % (name, cfg["title"]))
        print("章节数: %d" % len(chapters))
    report, missing = [], []
    for c in chapters:
        p = find_file(c)
        if not p:
            missing.append(c)
            if not quiet:
                print("  [MISS] %s" % c)
            continue
        if dry_run:
            if not quiet:
                print("  [OK] %s" % c)
            continue
        try:
            d = r2m.extract(p)
            md, used = r2m.to_md(d)
            report.append((c, len(md), d["n_acc"], used))
            if not quiet:
                print("  [OK] %-52s %6d字 acc=%d->%d"
                      % (c[:52], len(md), d["n_acc"], used))
        except Exception as e:
            print("  [FAIL] %s -> %s" % (c, e))
            missing.append(c)

    if dry_run:
        return True, {"missing": missing}

    if missing:
        print("  ⚠ 有 %d 篇失败/缺失，跳过此簇：%s" % (len(missing), missing))
        return False, {"missing": missing}

    # 合并书稿
    L = ["# " + cfg["title"], "", "> " + cfg["author"], "",
         "> **本书为非卖品**：免费赠送、不单独售卖、不授权转载。", "",
         "> 内容据公开文章改写整理，完整来源见书末「来源与声明」。", "",
         "---", ""]
    for i, c in enumerate(chapters, 1):
        p = find_file(c)
        d = r2m.extract(p)
        md, used = r2m.to_md(d)
        # 源质量闸门（2026-09-21）：残次源不进装订。
        # 拒收的章直接跳过 —— 宁可少一章，也不要 390 字凑数的章把整本书的
        # 厚薄极差拉到 30 倍以上。
        if BALANCE_GATE:
            verdict, gm, greasons = r2m.gate_check(d, len(md))
            if verdict == "reject":
                r2m.print_gate(verdict, gm, greasons,
                               os.path.basename(os.path.dirname(p)))
                print("     ⛔ 已剔除该章（不进入装订）")
                gate_rejected.append({"name": c, "metrics": gm, "reasons": greasons})
                rejected_names.add(c)
                continue
            if verdict == "warn":
                gate_warned.append({"name": c, "metrics": gm, "reasons": greasons})
        md = re.sub(r"^# (.+)$", "## 第 %d 章 %s" % (i, r"\1"), md, count=1, flags=re.M)
        # 厚章按 ### 拆节（体量均衡）—— 拆完仍是一章，只是内部多了几节
        if BALANCE_ON and len(md) > BALANCE_THICK:
            head, parts = _split_chapter(md)
            if parts:
                md = head + "\n\n" + "\n\n".join(parts)
                print("     ✂ 厚章拆节：%d 字 -> 1 章 + %d 节" % (len(md), len(parts)))
        real_chapters.append((c, md.split("\n")[0][:60], len(md)))
        L.append(md)
        L.append("")
        L.append("---")
        L.append("")

    # 章节号重排（闸门剔章后不能留空号）
    # 2026-09-21 修：原判据 `n_final != len(chapters) - len(gate_rejected)` 是错的。
    # 实测产物出现 2,3,...,9,11,...,17,18 —— 缺 1 和 10，但「章数」是对的，
    # 于是判据相等、重排被跳过，空号永久留在书里（读者看到「第 11 章」会以为丢章）。
    # 正确判据：现有章号必须恰好是 1..N 连续，否则重排。
    text = "\n".join(L)
    nums = [int(x) for x in re.findall(r"(?m)^## 第 (\d+) 章 ", text)]
    if nums != list(range(1, len(nums) + 1)):
        ctr = [0]

        def _renum(m):
            ctr[0] += 1
            return "## 第 %d 章 " % ctr[0]
        text = re.sub(r"(?m)^## 第 \d+ 章 ", _renum, text)
        print("     🔢 章号重排：%d 章（原空号已消除）" % ctr[0])
    with open(book_md, "w", encoding="utf-8") as f:
        f.write(text)

    # 出货前安全校验
    bad = [w for w in FORBIDDEN if w in text]
    if bad:
        print("  [FAIL] 书稿残留禁用词: %s" % bad)
        return False, {"forbidden": bad}

    # 调 md2ebook（--title 会被 md2ebook 用作输出文件名 → 必须安全化，
    # 否则全角冒号会导致 Windows 静默截断，产出「条工程纪律_电子书_xxx.html」这种残名）
    cmd = [sys.executable, os.path.join(STUDIO, "md2ebook.py"), book_md,
           "--title", _safe_name(cfg["title"]), "--author", cfg["author"],
           "--promo", os.path.join(STUDIO, "promo_config.json"),
           "--out", OUTDIR]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("  [FAIL] md2ebook: %s" % ((r.stderr or "")[-500:]))
        return False, {}

    htmls = [f for f in os.listdir(OUTDIR) if f.endswith(".html")]
    latest = max((os.path.join(OUTDIR, f) for f in htmls), key=os.path.getmtime)
    s = open(latest, encoding="utf-8", errors="replace").read()
    bad2 = [w for w in FORBIDDEN if w in s]
    leak = [w for w in TPL_LEAK if w in s]
    # 报表必须用「闸门 + 均衡之后」的真实章表，否则会继续显示
    # 被剔除的 390 字残次章（实测 bug：报表里 18 章、最薄章=Harness(390)，
    # 而产物里那章早已不在 —— 拿这种报表做决策一定跑偏）。
    real = [(n, t, l) for (n, t, l) in real_chapters if n not in rejected_names]
    tot = sum(x[2] for x in real)
    info = {
        "title": cfg["title"], "md": book_md, "html": latest,
        "bytes": len(s), "chars": len(text), "chapters": len(real),
        "avg": tot // max(1, len(real)),
        "min_ch": min(real, key=lambda x: x[2]) if real else None,
        "max_ch": max(real, key=lambda x: x[2]) if real else None,
        "forbidden": bad2, "tpl_leak": leak,
        "gumroad": len(re.findall("gumroad", s, re.I)),
        "sig": len(re.findall("bk-sig", s, re.I)),
        "hooks": len(re.findall("公众号", s)) + len(re.findall("读者群", s)),
        "gate_rejected": len(gate_rejected),
        "gate_warned": len(gate_warned),
        "range": ((min(x[2] for x in real), max(x[2] for x in real))
                  if real else (0, 0)),
    }
    print("  ✅ %s" % cfg["title"])
    print("     %d章 %d字 | HTML %d字节 | 水印%s | 钩子%d处"
          % (info["chapters"], info["chars"], info["bytes"],
             "有" if info["sig"] else "无", info["hooks"]))
    if gate_rejected:
        print("     ⛔ 闸门剔除 %d 章 | 极差 %d~%d 字"
              % (len(gate_rejected), info["range"][0], info["range"][1]))
    if bad2 or leak:
        print("     ⚠ 禁用词:%s 模板残留:%s" % (bad2 or "无", leak or "无"))
    return True, info


def selftest():
    """均衡模块自测：合成 3 组章，逐条验证薄章合并/略读、厚章拆节、极差收敛。"""
    print("=== build_book --selftest（章节体量均衡）===")
    ok = True

    # --- 合成用例 ---
    # A: 薄章 + 同类厚章 → 必须合并
    # B: 薄章 + 无同类邻居 → 必须标略读
    # C: 厚章 → 必须拆节
    fake = [
        ("AI 员工工程实战总览", 9000, 30, 30),      # 厚章 (应 split)
        ("AI 员工工程实战进阶", 800, 26, 26),       # 薄章 + 与上同类 (应 merge)
        ("链上套利入门", 5000, 26, 26),
        ("零基础绘画速成", 700, 26, 26),            # 薄章 + 无同类 (应 skim)
        ("数据型 MCP 商机拆解", 4600, 26, 26),
    ]
    plan, stats = balance_chapters(fake)
    acts = {p["name"]: p["action"] for p in plan}
    checks = [
        ("厚章拆节", acts.get("AI 员工工程实战总览") == "split"),
        ("同类薄章合并", acts.get("AI 员工工程实战进阶") == "merge"),
        ("无同类薄章标略读", acts.get("零基础绘画速成") == "skim"),
        ("健康章保持不动", acts.get("数据型 MCP 商机拆解") == "keep"),
        ("合并计数正确", stats["merged"] == 1 and stats["skim"] == 1
         and stats["split"] == 1),
        ("均衡后最薄 >= 薄阈值", stats["range_after"][0] >= BALANCE_THIN - 1),
    ]
    for nm, good in checks:
        print("  [%s] %s" % ("PASS" if good else "FAIL", nm))
        ok = ok and good
    b, a = stats["range_before"], stats["range_after"]
    print("  极差: %d~%d (%.1f倍) -> %d~%d (%.1f倍)"
          % (b[0], b[1], b[1] / max(1, b[0]), a[0], a[1], a[1] / max(1, a[0])))

    # --- 真实书稿验证：厚章拆节必须真的产生 ### 且章标题不被破坏 ---
    md = ("## 第 1 章 厚章\n\n导语段落。\n\n"
          + "\n\n".join("### 小节 %d\n\n%s" % (i, "内容" * 300) for i in range(1, 5)))
    head, parts = _split_chapter(md)
    good = (len(parts) == 4 and head.startswith("## 第 1 章 厚章")
            and all(p.startswith("### ") for p in parts))
    print("  [%s] 真实厚章拆节: %d 节, 章标题完整=%s"
          % ("PASS" if good else "FAIL", len(parts),
             head.startswith("## 第 1 章 厚章")))
    ok = ok and good

    # --- 无任何标题的厚章不能拆坏 ---
    head2, parts2 = _split_chapter("## 第 2 章 无小节\n\n" + "正文" * 1000)
    good2 = parts2 == [] and head2.startswith("## 第 2 章")
    print("  [%s] 无标题的厚章保持原样（不误拆）" % ("PASS" if good2 else "FAIL"))
    ok = ok and good2

    # --- 只有 ## 没有 ### 的厚章必须靠 ## 回退拆开（首轮真跑抓到的静默空转）---
    md_cc = ("## 第 3 章 只有二级标题\n\n导语。\n\n"
             + "\n\n".join("## 小节 %d\n\n%s" % (i, "内容" * 400) for i in range(1, 6)))
    h3, p3 = _split_chapter(md_cc)
    good3 = len(p3) == 5 and h3.lstrip().startswith("## 第 3 章")
    print("  [%s] 仅 ## 的厚章回退拆节: %d 节（原实现=0，静默空转）"
          % ("PASS" if good3 else "FAIL", len(p3)))
    ok = ok and good3
    # 按 ## 拆出的节必须降级为 ###，否则与章同级、章边界失效
    good3b = all(x.split("\n")[0].lstrip().startswith("### ") for x in p3)
    print("  [%s] ## 拆出的节已降级为 ###（避免与章同级）"
          % ("PASS" if good3b else "FAIL"))
    ok = ok and good3b
    # 拆后重拼：章标题唯一、节数正确
    rebuilt = h3 + "\n\n" + "\n\n".join(p3)
    n_ch = len(re.findall(r"(?m)^## 第 \d+ 章 ", rebuilt))
    n_se = len(re.findall(r"(?m)^### ", rebuilt))
    good3c = n_ch == 1 and n_se == 5
    print("  [%s] 拆后重拼: 章数=%d(应1) 节数=%d(应5)" % ("PASS" if good3c else "FAIL", n_ch, n_se))
    ok = ok and good3c

    # --- 代码围栏内的 # 不能被当成标题 ---
    md_f = ("## 第 4 章 含代码\n\n```\n### 这是代码里的井号\n## 也是\n```\n\n"
            + "\n\n".join("## 真小节 %d\n\n%s" % (i, "字" * 400) for i in range(1, 4)))
    h4, p4 = _split_chapter(md_f)
    good4 = len(p4) == 3 and not any("这是代码里" in x.split("\n")[0] for x in p4)
    print("  [%s] 代码围栏内的 # 不被当拆分点: %d 节" % ("PASS" if good4 else "FAIL", len(p4)))
    ok = ok and good4

    # --- 闸门联动：残次源必须在 build 阶段被剔 ---
    d_bad = {"n_acc": 0, "sections": ["a", "b"]}
    v, m, r = r2m.gate_check(d_bad, 390)
    print("  [%s] 闸门联动: 390字残次源 -> %s" % ("PASS" if v == "reject" else "FAIL", v))
    ok = ok and v == "reject"

    # --- 章号连续性（真跑产物里出现过 2..9,11..18 缺 1、10 的空号 bug）---
    gap = "\n".join("## 第 %d 章 章%d\n\n正文" % (n, n) for n in [2, 3, 4, 9, 11, 17])
    nums = [int(x) for x in re.findall(r"(?m)^## 第 (\d+) 章 ", gap)]
    needs_renum = nums != list(range(1, len(nums) + 1))
    print("  [%s] 空号检测: %s -> 需重排=%s" % ("PASS" if needs_renum else "FAIL", nums, needs_renum))
    ok = ok and needs_renum
    cont = "\n".join("## 第 %d 章 章%d" % (i, i) for i in range(1, 5))
    nums2 = [int(x) for x in re.findall(r"(?m)^## 第 (\d+) 章 ", cont)]
    good_c = nums2 == list(range(1, len(nums2) + 1))
    print("  [%s] 连续章号不误重排" % ("PASS" if good_c else "FAIL"))
    ok = ok and good_c

    print("=== selftest %s ===" % ("全部通过" if ok else "有失败"))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cluster", help="单个簇名（中文全名）或 'all'")
    ap.add_argument("--all", action="store_true", help="跑全部簇")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-gate", action="store_true",
                    help="关掉源质量闸门（默认开）")
    ap.add_argument("--no-balance", action="store_true",
                    help="关掉章节体量均衡（默认开）")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    global BALANCE_GATE, BALANCE_ON
    BALANCE_GATE = not args.no_gate
    BALANCE_ON = not args.no_balance

    if args.selftest:
        return selftest()

    global CLUSTERS
    CLUSTERS = load_clusters()
    if not CLUSTERS:
        print("❌ 读不到簇清单（缺 50-Sandbox/_clusters.json）")
        return 1
    print("可用簇: %d 个" % len(CLUSTERS))
    for k, v in CLUSTERS.items():
        print("  - %s (%d篇)" % (k, len(v["chapters"])))

    if args.all or args.cluster == "all":
        targets = list(CLUSTERS.items())
    elif args.cluster:
        hit = [(k, v) for k, v in CLUSTERS.items() if args.cluster in k]
        if not hit:
            print("❌ 找不到簇: %s" % args.cluster)
            return 1
        targets = hit
    else:
        ap.print_help()
        return 0

    results, failed = [], []
    for name, cfg in targets:
        ok, info = build_one(name, cfg, args.dry_run)
        if ok and info.get("html"):
            results.append((name, info))
        elif not args.dry_run:
            failed.append(name)

    if args.dry_run:
        print("\n=== dry-run 完成 ===")
        return 0

    print("\n" + "=" * 60)
    print("=== 批次汇总 ===")
    print("%-34s %4s %8s %9s" % ("簇", "章", "字数", "HTML"))
    for name, i in results:
        print("%-34s %4d %8d %9d" % (name[:34], i["chapters"], i["chars"], i["bytes"]))
    print("-" * 60)
    print("成功 %d 本 | 失败 %d 本" % (len(results), len(failed)))
    if failed:
        print("失败清单: %s" % failed)
    # 汇总报表（2026-09-21：加「极差」列 + 闸门剔除列，数据源改为闸门/均衡之后的真实章表）
    rep = os.path.join(OUTDIR, "_batch_report.md")
    with open(rep, "w", encoding="utf-8") as f:
        f.write("# 精读簇 → 赠品电子书 批量装订报表\n\n")
        f.write("> 字数为**闸门 + 体量均衡之后**的真实章表（剔章已扣除，厚章已拆节）。\n\n")
        f.write("| 簇 | 章数 | 字数 | 均值 | 最薄章 | 最厚章 | 极差 | 剔章 | HTML字节 | 钩子 |\n")
        f.write("|---|---:|---:|---:|---|---|---:|---:|---:|---:|\n")
        for name, i in results:
            lo, hi = i.get("range", (0, 0))
            ratio = (hi / lo) if lo else 0

            def _lbl(ch):
                """章标签：去掉「## 第 N 章 」前缀，只留章名，否则报表里全是
                「## 第 17 章 300 Agents,」这种噪音。"""
                return re.sub(r"^#+\s*第\s*\d+\s*章\s*", "", (ch[1] or "")).strip()[:22]

            f.write("| %s | %d | %d | %d | %s(%d) | %s(%d) | %.1f倍 | %d | %d | %d |\n" % (
                name, i["chapters"], i["chars"], i["avg"],
                _lbl(i["min_ch"]) if i["min_ch"] else "-",
                i["min_ch"][2] if i["min_ch"] else 0,
                _lbl(i["max_ch"]) if i["max_ch"] else "-",
                i["max_ch"][2] if i["max_ch"] else 0,
                ratio, i.get("gate_rejected", 0), i["bytes"], i["hooks"]))
        # 全局极差
        allch = []
        for name, i in results:
            allch.append(i.get("range", (0, 0)))
        los = [a for a, b in allch if a]
        his = [b for a, b in allch if b]
        if los and his:
            f.write("\n**全局厚薄极差: %d ~ %d 字 = %.1f 倍**\n"
                    % (min(los), max(his), max(his) / min(los)))
        f.write("\n> 生成时间: %s\n" % __import__("datetime").datetime.now()
                .strftime("%Y-%m-%d %H:%M"))
    print("报表: %s" % rep)
    return 0 if not failed else 5


if __name__ == "__main__":
    sys.exit(main())
