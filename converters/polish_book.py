#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""polish_book.py — 书稿发布前打磨器（把技术成品变成可发版）

解决 reading-html-to-md + build_book 之后残留的问题：

1. 层级错乱：章标题和章内小节都用 ##，目录全平
2. 重复附录：每章都带「复习卡 / 行动清单」，17 章 = 17 份重复
3. 私有痕迹：「和我的学习 OS 对上了」「dsh 三件套」「阿进」等暴露内部系统
4. 标题是原始文件名/英文名，不是知识性标题
5. 缺来源页 / 逐章来源表（合规必需）

用法:
  python polish_book.py <book.md> [--title-map map.json] [--out out.md]
  python polish_book.py <book.md> --selftest
  python polish_book.py --all          # 打磨 _book_build 下所有书稿
"""
import argparse
import json
import os
import re
import sys
import datetime

BOOKDIR = r"D:/2016AI/workbuddy/50-Sandbox/_book_build"

# ---- 私有系统痕迹：必须通用化或删除 ----
PRIVATE_PAT = [
    (r"和我的学习 OS 对上了", "和其他人踩过的坑对上了"),
    (r"和我的 dsh 三件套对上了", "和常见工具链对上了"),
    (r"和我的系统对上了", "和真实项目对上了"),
    (r"和我的 dsh 三件套关系", "与工具链的关系"),
    (r"我已落地", "已有实践"),
    (r"阿进现状", "常见现状"),
    (r"连阿进", "连已有规则"),
    # 2026-09-21 修（F2，P1）：**删掉裸词 `(阿进 → 笔者)`**。
    # 起因：裸词全量替换会污染语义 ——
    #   ① 署名 `一人AI共创 · 阿进（Jin）` 变成 `笔者（Jin）`（自相矛盾）
    #   ② 对比表头 `作者方法|阿进已有|缺口` 变 `作者方法|笔者已有`，
    #      原意是「原作者 vs 本书作者」的对照，脱敏后成同义反复。
    # 改为限定语境三条（只处理「把阿进的私有系统当对照物」的写法）：
    (r"与阿进(已有|现有|系统)", r"与本书作者\1"),
    (r"阿进已有", "本书作者已有"),
    (r"阿进的?(系统|三件套|方法|做法|笔记|x_collector|现状)", r"本书作者的\1"),
    (r"阿进现状", "常见现状"),
    (r"learning_os\.db", "学习记录"),
    (r"dsh 三件套", "本地工具链"),
    (r"note_id=\d+", ""),
    (r"SM-2 调度", ""),
    (r"\d+ 天后首?复习", ""),
]

# ---- 整节删除：学习系统元数据（这些是个人复习工具，不是知识） ----
DROP_SECTION_PAT = [
    r"^复习卡\s*·",
    # 2026-09-21 修（F1，P0）：**不再删「行动清单 ·」整节**！
    # 起因：提取器把 `# 附录B 复习卡`（卡N：问题+答案，即复习卡问答正文）
    # 追加在最后一个 `## 行动清单 ·` 章节内部；而本打磨器从该 ## 起删到下一个
    # ## 或 ---，把附录B 整块带走 —— 实测丢 429 张卡：
    #   AI员工 119→1(-118) / 链上套利 44→0 / Grok Bot 120→19 / X自媒体 110→16 …
    #   `卡N` 行 -99.2%，正文少 22.9%。
    # 反证：真正该删的是 L46 `复习卡`（仅含「第1/8张·点卡片翻面」UI 空壳），
    #       而「行动清单 ·」节实测 TODOS=0（无一个真行动项），节内全是附录卡。
    # 结论：删「复习卡」保留「行动清单」。
    r"^布鲁姆认知分类",
    r"^SOLO 分类",
    r"^本地系统意见",
    r"^原文存档与交付路径",
    r"^关联学习",
]
# 注意：「26 方法精读」保留（它是正文主体），但标题要简化

# ---- 章节标题美化 ----
TITLE_FIX = {
    r"精读·Harness 小白入门教程 — 交互报告": "AI 质量不稳的真因不是模型，是缺 Harness",
    r"Alloomi 自进化 Agent 路线解码": "前沿案例：自进化 Agent 的路线图",
    r"鱼皮 DeepSeek Harness 手把手体验": "三测验收：盒子测试 / 陌生人测试 / 重复测试",
    r"DeepSeek Harness 中文教程（ht426）": "宪章五字段：Outcome / Sources / Constraints / Deliverable / Review point",
    r"创建真正可用的 Skill 完整教程": "创建真正可用的 Skill",
    r"知乎 CLI": "从工具到员工：CLI 与 Skill 工作流",
    r"以仓库为中心的模块化 Agent 技术栈": "以仓库为中心的模块化 Agent 技术栈",
    r"10 Skills That Fix 95%": "10 个 Skill 修掉 Claude Code 95% 的问题",
    r"10-Skills-Claude-Code": "10 个 Skill 修掉 Claude Code 95% 的问题",
    r"gzh_creation_skills|公众号创作变现": "公众号创作变现与 10 个 Skill 工作流",
    r"Cursor AI ?代理": "Cursor AI 代理开发实战",
    r"阿进本地多智能体网络|用户契约版": "本地多智能体网络协同启动契约",
    r"Astra eats your limits|SKILL-state-16x|SKILL\.state": "SKILL.state：16× 降本的技能状态管理",
    r"AI工程循环|AI 工程循环": "AI 工程循环：笔记本关了活还在跑",
    r"大航海领队": "把运营方法沉淀成 Skill",
    r"Rethinking skills and prompts|skills-prompts": "重新思考 skills 与 prompts",
    r"HOW_TO_CREATE_5_AI_EMPLOYEES": "5 个 AI 员工怎么建",
    r"300 ?Agents.*AGENTS": "300 个 Agent 共用一个 AGENTS.md",
    r"GPT6-Astra-AI-Employees-Playbook|Build Your Own AI Employees": "把 Agent 当同事管：AI 员工 Playbook",
    r"Harness 入门教程": "AI 质量不稳的真因不是模型，是缺 Harness",
}


def polish(md, title_map=None):
    """返回 (新md, 统计dict)"""
    stat = {"sections_dropped": 0, "private_fixed": 0, "titles_fixed": 0,
            "chapters": 0}
    lines = md.split("\n")
    out = []
    i = 0
    n = len(lines)

    while i < n:
        ln = lines[i]
        # --- 删整节：从匹配的 ## 开始，直到下一个 ## 或 --- 结束 ---
        m = re.match(r"^##\s+(.+?)\s*$", ln)
        if m:
            sec = m.group(1).strip()
            if any(re.search(p, sec) for p in DROP_SECTION_PAT):
                stat["sections_dropped"] += 1
                i += 1
                while i < n:
                    nxt = lines[i]
                    if re.match(r"^##\s+", nxt) or re.match(r"^---\s*$", nxt):
                        break
                    i += 1
                continue
        # --- 章节标题：## 第 N 章 xxx → 美化 + 提升层级 ---
        m2 = re.match(r"^##\s+第\s*(\d+)\s*章\s+(.+?)\s*$", ln)
        if m2:
            no, raw = m2.group(1), m2.group(2).strip()
            pretty = raw
            for pat, rep in (title_map or TITLE_FIX).items():
                if re.search(pat, raw):
                    pretty = rep
                    stat["titles_fixed"] += 1
                    break
            stat["chapters"] += 1
            # 标题也要过一遍私有痕迹替换（实测第 11 章标题里带「阿进」）
            for pat, rep in PRIVATE_PAT:
                if re.search(pat, pretty):
                    pretty = re.sub(pat, rep, pretty)
                    stat["private_fixed"] += 1
            # 标题内残留的「26 方法精读」等学习工具字样也要去掉
            pretty = re.sub(r"\s*·?\s*26\s*方法精读.*$", "", pretty).strip()
            out.append("")
            out.append("# 第 %s 章 %s" % (no, pretty))
            out.append("")
            out.append("> 本章据公开文章改写整理，原作者与链接见书末「来源与声明」。")
            out.append("")
            i += 1
            continue
        # --- 私有痕迹通用化 ---
        new = ln
        for pat, rep in PRIVATE_PAT:
            if re.search(pat, new):
                new = re.sub(pat, rep, new)
                stat["private_fixed"] += 1
        out.append(new)
        i += 1

    # --- 章内小节降级：把非「第 N 章」的 ## 降成 ### ---
    # 注意：代码块（``` 围栏）内的 # 行不是标题，要原样保留 —— 实测有
    # 「# 每个任务开头：」这类 YAML/模板片段被误当标题，破坏了目录。
    final = []
    in_fence = False
    for ln in out:
        if re.match(r"^\s*```", ln):
            in_fence = not in_fence
            final.append(ln)
            continue
        if not in_fence and re.match(r"^##\s+", ln) and not re.match(r"^##\s+第\s*\d+\s*章", ln):
            ln = "#" + ln
        # 裸的 # 行若不含「第 N 章」，且不像章标题 → 降级为普通文本
        # （实测「# 每个任务开头：」是引文模板片段，被误当一级标题）
        if (not in_fence and re.match(r"^#\s+", ln)
                and not re.match(r"^#\s+第\s*\d+\s*章", ln)
                and len(final) > 0):
            ln = re.sub(r"^#\s+", "", ln)
        final.append(ln)
    txt = "\n".join(final)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    # --- 行级清洗：个人复习调度 / 学习方法工具残留 ---
    cleansed = []
    for ln in txt.split("\n"):
        # SRS / SM-2 / 复习节奏 这类个人复习系统痕迹
        # 2026-09-21 修（F3，P1）：加**长度守卫** —— 原实现整行 continue，
        # 会把同行真知识点一起丢掉。实测反例：
        #   「入库8张卡,首复习1天后按SM-2拉长。重点:三层路线/范围隔离/回滚边界/同骨干对照」
        #   后半句是干货，却随整行消失。
        # 判据：把痕迹词与标点都去掉后，**剩余可读内容 < 12 字**才认定是纯调度行。
        if re.search(r"SM-2|SRS\s*复习卡|复习卡见|进台账SM-2|天:复习卡", ln):
            residue = re.sub(r"[\s，。;、:：|]|SM-2|SRS\s*复习卡|复习卡见|进台账SM-2|天:复习卡", "", ln)
            if len(residue) < 12:
                stat["lines_cleansed"] = stat.get("lines_cleansed", 0) + 1
                continue
            # 有干货 → 只摘除痕迹片段，保留其余
            ln = re.sub(r"^(入库)?\d+张卡[，,]?首?复习\d*天后?按?SM-2拉长[。;；]?", "", ln)
            ln = re.sub(r"进台账SM-2调度[：:]?[^。;；]*[。;；]", "", ln)
            ln = re.sub(r"复习卡见[^。;；]*[。;；]", "", ln)
            stat["lines_partial"] = stat.get("lines_partial", 0) + 1
        # 纯「E26 行动清单」这类方法工具条目名（无正文）
        if re.match(r"^###\s+E\d+\s*行动清单\s*$", ln):
            stat["lines_cleansed"] = stat.get("lines_cleansed", 0) + 1
            continue
        # 行内的复习卡引用 → 去掉该短句
        ln = re.sub(r"[；;]?\+?\d+\s*天:?复习卡[。;；]?", "", ln)
        ln = re.sub(r"→SRS复习卡[。;；]?", "", ln)
        cleansed.append(ln)
    txt = "\n".join(cleansed)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt, stat


def selftest():
    print("=== polish_book --selftest ===")
    ok = True
    sample = (
        "# 测试书\n\n"
        "## 第 1 章 精读·Harness 小白入门教程 — 交互报告\n\n"
        "## 这篇在讲什么\n\n内容A\n\n"
        "## 复习卡 · 与 learning_os.db 一致\n\nC1 卡\n\n"
        "## 行动清单 · 勾选进度本地保存\n\nT1\n\n"
        "## 第 2 章 Astra-SKILL-state-16x\n\n"
        "## 和我的学习 OS 对上了\n\n内容B，连阿进也在用\n"
    )
    out, st = polish(sample)
    checks = [
        ("章标题升为 #", "# 第 1 章 AI 质量不稳的真因不是模型，是缺 Harness" in out),
        ("章内小节降为 ###", "### 这篇在讲什么" in out),
        ("复习卡被删", "复习卡" not in out),
        # 2026-09-21 修（F1）：行为反转 —— 「行动清单」节必须**保留**
        # （它内含追加进来的 `# 附录B 复习卡` 问答正文；实测删它会丢 429 张卡）
        ("行动清单保留(内含附录卡)", "行动清单" in out),
        # 附录卡正文必须活着（样品里的哨兵是 T1，不是「卡1」——旧断言写死了已废弃的
        # 样品内容，导致 2026-11-22 实测 selftest 假失败，代码行为其实是对的）
        ("附录卡正文保留", "T1" in out),
        ("learning_os 被清", "learning_os" not in out),
        ("阿进被清", "阿进" not in out),
        ("章数=2", st["chapters"] == 2),
    ]
    for name, cond in checks:
        print("  [%s] %s" % ("PASS" if cond else "FAIL", name))
        if not cond:
            ok = False
    print("=== selftest %s ===" % ("全部通过" if ok else "有失败"))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("book", nargs="?", help="书稿 md 路径")
    ap.add_argument("--out", default="")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        sys.exit(selftest())

    targets = []
    if args.all:
        targets = [os.path.join(BOOKDIR, f) for f in sorted(os.listdir(BOOKDIR))
                   if f.startswith("book_") and f.endswith(".md")]
    elif args.book:
        targets = [args.book]
    else:
        ap.error("需要 <book.md> 或 --all")

    for p in targets:
        if not os.path.exists(p):
            print("  [SKIP] 不存在: %s" % p)
            continue
        md = open(p, encoding="utf-8", errors="replace").read()
        out, st = polish(md)
        dst = args.out or p.replace(".md", ".polished.md")
        open(dst, "w", encoding="utf-8").write(out)
        print("  [OK] %-52s %d章 删节%d 清理%d 改名%d -> %d字"
              % (os.path.basename(p)[:52], st["chapters"],
                 st["sections_dropped"], st["private_fixed"],
                 st["titles_fixed"], len(out)))


if __name__ == "__main__":
    main()
