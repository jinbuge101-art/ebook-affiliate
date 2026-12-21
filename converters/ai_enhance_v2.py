# -*- coding: utf-8 -*-
"""ai_enhance.py v2 — AI 增强（出书工作室 ②）

功能：
  1. 每章摘要 + 全书导读页
  2. 复习卡/阅读测验（每章 N 题）
  3. 章节摘要中英双语版（省 token：只翻摘要，不翻全文）

v2 相对 v1 的工程改进：
  - 断点续跑：每章结果落 cache，中断后重跑自动跳过已完成章节（--no-resume 关闭）
  - 原子写入：先写 .tmp 再 rename，中断不会留半成品
  - 并发：--workers N（默认 1；Arena 这类 max_inflight=1 的池子别调高）
  - 格式校验：摘要缺 EN-Title/EN-Summary 时自动补一次
  - 失败不写占位：任何一章缺摘要 → exit 2，拒绝出书
  - 号池友好：429/503 指数退避 + 可配 --retries/--backoff
  - --dry-run：只估算章数与调用次数，不打模型
  - --stats：输出本次调用/字符/成功率汇总

后端可切换（环境变量优先，默认本地）：
  EB_API    默认 http://127.0.0.1:8000/v1/chat/completions (LM Studio)
  EB_MODEL  默认 qwen3-14b
  EB_KEY    默认空（Arena 等网关用 sk-any）

例（走 Arena 号池的 gpt-6.3）：
  EB_API=http://127.0.0.1:8000/v1/chat/completions EB_MODEL=gpt-6.3-astra-medium EB_KEY=sk-any \
    python ai_enhance.py book.md --cards 3

本地后端才取本地模型互斥锁；远程网关不取锁。

用法:
  python ai_enhance.py <书稿MD> [--out 增强版.md] [--cards 3]
                       [--no-resume] [--workers 1] [--retries 4] [--dry-run] [--stats]
产出: 在原书稿前插入"全书导读"，每章后附复习卡；摘要双语对照。
"""
import argparse
import hashlib
import json
import os
import tempfile
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

LOCK = os.environ.get("EB_LLM_LOCK") or os.path.join(tempfile.gettempdir(), "ebook_llm.lock")
API = os.environ.get("EB_API", "http://127.0.0.1:8000/v1/chat/completions")
MODEL = os.environ.get("EB_MODEL", "qwen3-14b")
KEY = os.environ.get("EB_KEY", "")
HERE = os.path.dirname(os.path.abspath(__file__))

IS_LOCAL = any(h in API for h in ("127.0.0.1", "localhost", "0.0.0.0"))

STATS = {"calls": 0, "ok": 0, "fail": 0, "retries": 0, "prompt_chars": 0}


# ---------------------------------------------------------------- 锁

def acquire_lock():
    if not IS_LOCAL:
        print(f"[锁] 远程后端 {API} 不占本地锁")
        return
    if os.path.exists(LOCK):
        print(f"[锁] 被占用: {open(LOCK, encoding='utf-8').read().strip()}")
        sys.exit(1)
    with open(LOCK, "w", encoding="utf-8") as f:
        f.write(f"hermes ebook-studio ai_enhance pid={os.getpid()} "
                f"{time.strftime('%H:%M:%S')}")
    print("[锁] 已取得")


def release_lock():
    if not IS_LOCAL:
        return
    if os.path.exists(LOCK):
        os.remove(LOCK)
    print("[锁] 已释放")


# ---------------------------------------------------------------- 模型调用

def chat(prompt, max_tokens=800, temp=0.4, retries=4, backoff=5):
    """调用后端。失败抛 RuntimeError，绝不返回占位文字。"""
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temp,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if KEY:
        headers["Authorization"] = f"Bearer {KEY}"

    STATS["calls"] += 1
    STATS["prompt_chars"] += len(prompt)
    last = None

    for attempt in range(1, retries + 1):
        req = urllib.request.Request(API, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                data = json.loads(r.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                last = f"无 choices: {str(data)[:120]}"
            else:
                txt = choices[0].get("message", {}).get("content")
                if txt and txt.strip():
                    STATS["ok"] += 1
                    return txt.strip()
                last = "空响应"
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
        except Exception as e:
            last = str(e)[:160]

        STATS["fail"] += 1
        if attempt < retries:
            STATS["retries"] += 1
            wait = backoff * attempt if any(k in str(last) for k in ("429", "503", "502", "500")) \
                else 2 * attempt
            print(f"    [重试{attempt}/{retries - 1}] {wait}s 后重试（{last[:60]}）")
            time.sleep(wait)

    raise RuntimeError(f"chat 失败({retries}次): {last}")


# ---------------------------------------------------------------- 章节与 prompt

def split_chapters(md_text):
    """按一级标题切章，返回 [(title, body), ...]"""
    parts = re.split(r"(?m)^#\s+(.+)$", md_text)
    chapters = []
    for i in range(1, len(parts) - 1, 2):
        chapters.append((parts[i].strip(), parts[i + 1]))
    return chapters


def summarize(title, body, retries=4, backoff=5):
    snippet = body[:2500]
    txt = chat(
        f"请为以下书籍章节写中文摘要（150字以内）和中英对照的章节名。\n"
        f"章节名：{title}\n正文节选：\n{snippet}\n\n"
        f"输出格式（严格遵守）：\n摘要：<中文摘要>\nEN-Title: <英文章名>\nEN-Summary: <英文摘要，一句话>",
        max_tokens=400, retries=retries, backoff=backoff)

    need = [k for k in ("EN-Title:", "EN-Summary:") if k not in txt]
    if need:
        print(f"    [格式] 缺 {need}，补一次")
        try:
            fix = chat(
                f"把下面这段章节摘要补齐，必须包含三行：\n摘要：<中文>\nEN-Title: <英文>\n"
                f"EN-Summary: <英文一句话>\n\n原文：\n{txt}\n\n章节名：{title}",
                max_tokens=400, retries=retries, backoff=backoff)
            if "EN-Title:" in fix and "EN-Summary:" in fix:
                txt = fix
        except Exception as e:
            print(f"    [格式] 补齐失败: {str(e)[:80]}")
    return txt


def make_cards(title, body, n=3, retries=4, backoff=5):
    snippet = body[:2500]
    return chat(
        f"根据以下章节内容出 {n} 道复习题（先问后答，答案用 > 引用格式）。\n"
        f"章节：{title}\n内容节选：\n{snippet}",
        max_tokens=700, retries=retries, backoff=backoff)


# ---------------------------------------------------------------- cache（断点续跑）

def cache_path(src):
    return src + ".aienhance_cache.json"


def load_cache(src):
    p = cache_path(src)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[cache] 读取失败，忽略: {e}")
        return {}


def save_cache(src, cache):
    p = cache_path(src)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def chapter_key(title, body):
    h = hashlib.sha1()
    h.update(title.encode("utf-8"))
    h.update(body[:2500].encode("utf-8"))
    return h.hexdigest()[:16]


# ---------------------------------------------------------------- 组装

def build_book(md, results, intro):
    head = md.split("\n# ")[0].rstrip()
    out = [head if head.startswith("# ") else ("# " + head if head else "# 全书导读")]

    out.append("\n## 全书导读\n\n" + intro + "\n")
    out.append("### 章节速览\n")
    for t, _, s, _ in results:
        first = next((l for l in s.splitlines()
                      if l.strip().startswith("摘要")), "")
        first = re.sub(r"^摘要[：:]\s*", "", first.strip())
        out.append(f"- **{t}** — {first}")
    out.append("")

    for t, body, s, cards in results:
        out.append(f"\n# {t}\n")
        out.append("> 📖 **本章摘要**\n> " + s.replace("\n", "\n> ") + "\n")
        out.append(body.rstrip())
        if cards:
            out.append(f"\n### 📝 复习卡\n\n{cards}\n")

    return "\n".join(out)


def atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--out", default=None)
    ap.add_argument("--cards", type=int, default=3)
    ap.add_argument("--workers", type=int, default=1,
                    help="并发章节数，默认1（max_inflight=1 的号池别调高）")
    ap.add_argument("--retries", type=int, default=4)
    ap.add_argument("--backoff", type=int, default=5, help="429/503 退避基数秒")
    ap.add_argument("--no-resume", action="store_true", help="忽略 cache 全量重跑")
    ap.add_argument("--dry-run", action="store_true", help="只估算，不打模型")
    ap.add_argument("--stats", action="store_true", help="结束打印统计")
    a = ap.parse_args()

    if not os.path.exists(a.src):
        print(f"[ERR] 源文件不存在: {a.src}")
        sys.exit(1)

    with open(a.src, encoding="utf-8") as f:
        md = f.read()
    chapters = split_chapters(md)
    if not chapters:
        print("[ERR] 没有一级标题章节")
        sys.exit(1)

    cache = {} if a.no_resume else load_cache(a.src)
    todo = []
    for title, body in chapters:
        k = chapter_key(title, body)
        c = cache.get(k) or {}
        if c.get("summ") and (a.cards <= 0 or c.get("cards")):
            continue
        todo.append((title, body, k))

    print(f"[INFO] 共 {len(chapters)} 章，已完成 {len(chapters) - len(todo)}，待处理 {len(todo)}")
    print(f"[INFO] 后端 {API}  model={MODEL}  workers={a.workers}  "
          f"cards={a.cards}  resume={'off' if a.no_resume else 'on'}")

    if a.dry_run:
        per_ch = 1 + (1 if a.cards > 0 else 0)
        print(f"[DRY] 预计调用 {len(todo) * per_ch + 1} 次（含导读 1 次），"
              f"输入约 {len(todo) * 2500 * per_ch // 1000}K 字符")
        sys.exit(0)

    t0 = time.time()
    acquire_lock()
    try:
        if todo:
            def work(item):
                title, body, k = item
                r = {}
                try:
                    r["summ"] = summarize(title, body, a.retries, a.backoff)
                except Exception as e:
                    print(f"    [WARN] 摘要失败 [{title[:24]}]: {str(e)[:100]}")
                    return k, None
                if a.cards > 0:
                    try:
                        r["cards"] = make_cards(title, body, a.cards, a.retries, a.backoff)
                    except Exception as e:
                        print(f"    [WARN] 复习卡失败 [{title[:24]}]: {str(e)[:100]}")
                        r["cards"] = ""
                return k, r

            done = 0
            if a.workers <= 1:
                for item in todo:
                    done += 1
                    print(f"  [{done}/{len(todo)}] {item[0][:34]}")
                    k, r = work(item)
                    if r:
                        cache[k] = r
                        save_cache(a.src, cache)      # 每章落盘，断了不丢
            else:
                with ThreadPoolExecutor(max_workers=a.workers) as ex:
                    futs = {ex.submit(work, it): it for it in todo}
                    for fut in as_completed(futs):
                        done += 1
                        it = futs[fut]
                        print(f"  [{done}/{len(todo)}] {it[0][:34]}")
                        k, r = fut.result()
                        if r:
                            cache[k] = r
                            save_cache(a.src, cache)

        # 汇总（从 cache 取，保证续跑一致）
        results = []
        missing = []
        for title, body in chapters:
            k = chapter_key(title, body)
            c = cache.get(k) or {}
            if not c.get("summ"):
                missing.append(title)
            results.append((title, body, c.get("summ") or "", c.get("cards") or ""))

        if missing:
            print(f"\n[FAIL] {len(missing)}/{len(chapters)} 章缺摘要，未生成增强版。")
            print(f"       缺: {[m[:24] for m in missing[:5]]}{' ...' if len(missing) > 5 else ''}")
            print("       已完成部分已存 cache，重跑会自动跳过；修好后重跑即可。")
            sys.exit(2)

        intro = cache.get("__intro__")
        if not intro:
            all_summ = "\n".join(
                f"- 《{t}》: {s.splitlines()[0] if s else ''}" for t, _, s, _ in results)
            print("  生成全书导读...")
            try:
                intro = chat(f"为这本书写一段 200 字内的导读，吸引读者。\n各章摘要：\n{all_summ}",
                             max_tokens=350, retries=a.retries, backoff=a.backoff)
                cache["__intro__"] = intro
                save_cache(a.src, cache)
            except Exception as e:
                print(f"\n[FAIL] 导读失败: {str(e)[:120]}（各章摘要已存 cache，重跑只补导读）")
                sys.exit(2)
    finally:
        release_lock()

    out_path = a.out or re.sub(r"\.md$", "_AI增强版.md", a.src)
    atomic_write(out_path, build_book(md, results, intro))
    dt = time.time() - t0

    print(f"[OK] 增强版已生成: {out_path}")
    print(f"     大小 {os.path.getsize(out_path)} B / {len(chapters)} 章 / 用时 {dt:.0f}s")
    if a.stats:
        print(f"[STATS] 调用 {STATS['calls']} 次（成功 {STATS['ok']} / 失败 {STATS['fail']} / "
              f"重试 {STATS['retries']}），输入约 {STATS['prompt_chars'] // 1000}K 字符")


if __name__ == "__main__":
    main()
