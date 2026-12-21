# -*- coding: utf-8 -*-
"""ai_enhance.py v3 — AI 增强（出书工作室 ②）

v3 = v2 + 经 gpt-6.3 审计并由实测确认的 8 项修复：
  P0 默认输出路径用 splitext 构造，并拒绝输出==输入（原先 .txt/.MD 无后缀会覆盖原稿）
  P1 摘要有效性校验：摘要/EN-Title/EN-Summary 三者内容都要非空，不合格重生成一次仍不行则抛异常
  P1 复习卡纳入出书门禁：请求了 cards 却拿不到 → exit 2，不再出缺卡的书
  P1 导读指纹：按有序章节标题+摘要算指纹，书变了就不复用旧导读
  P1 chapter_key 纳入 cards 数量与模型名：换参数/换模型不会误复用旧结果
  P1 build_book 头部：用与 split_chapters 相同的正则定位首个 H1，只保留其之前的前言（原先书稿无前言时第一章重复输出）
  P1 写入健壮性：唯一临时文件名 + finally 清理 + 跨进程文件锁覆盖 cache 读改写与最终输出
  P2 退避：真正指数退避 + 上限 + 抖动，遵循 Retry-After；校验 --retries/--backoff 参数

保留 v2 能力：断点续跑 / 原子写入 / --workers / --dry-run / --stats / 失败即 exit 2

后端可切换（环境变量优先，默认本地）：
  EB_API    默认 http://127.0.0.1:8000/v1/chat/completions (LM Studio)
  EB_MODEL  默认 qwen3-14b
  EB_KEY    默认空（号池网关用 sk-any）

用法:
  python ai_enhance.py <书稿MD> [--out 增强版.md] [--cards 3]
                       [--no-resume] [--workers 1] [--retries 4] [--backoff 5]
                       [--dry-run] [--stats]
"""
import argparse
import contextlib
import hashlib
import json
import os
import tempfile
import random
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

IS_LOCAL = any(h in API for h in ("127.0.0.1", "localhost", "0.0.0.0"))

STATS = {"calls": 0, "ok": 0, "fail": 0, "retries": 0, "prompt_chars": 0}

# 摘要里必须出现且内容非空的三个字段
FIELDS = ("摘要：", "EN-Title:", "EN-Summary:")
H1_RE = r"(?m)^#\s+(.+)$"


# ---------------------------------------------------------------- 跨进程锁

@contextlib.contextmanager
def file_lock(path, timeout=600):
    """跨进程互斥。用 O_CREAT|O_EXCL 原子创建，带陈旧锁回收。"""
    lockf = path + ".lock"
    deadline = time.time() + timeout
    fd = None
    while True:
        try:
            fd = os.open(lockf, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            break
        except FileExistsError:
            # 陈旧锁：超过 30 分钟或持有进程已死则回收
            try:
                age = time.time() - os.path.getmtime(lockf)
                holder = int(open(lockf, encoding="utf-8").read().strip() or 0)
            except Exception:
                age, holder = 0, 0
            stale = age > 1800
            if not stale and holder:
                try:
                    os.kill(holder, 0)          # 仅探测存活
                except OSError:
                    stale = True
                except Exception:
                    pass
            if stale:
                with contextlib.suppress(Exception):
                    os.remove(lockf)
                continue
            if time.time() > deadline:
                raise RuntimeError(f"等待文件锁超时: {lockf}")
            time.sleep(0.3)
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(Exception):
                os.close(fd)
        with contextlib.suppress(Exception):
            os.remove(lockf)


# ---------------------------------------------------------------- 本地模型锁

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

def _retry_after(e):
    try:
        v = e.headers.get("Retry-After")
        return float(v) if v else None
    except Exception:
        return None


def chat(prompt, max_tokens=800, temp=0.4, retries=4, backoff=5):
    """调用后端。失败抛 RuntimeError，绝不返回占位文字。

    retries = 额外重试次数；总尝试 = retries + 1（最少 1 次）。
    backoff 为指数退避基数，上限 120s，加 0~20% 抖动。
    """
    attempts = max(1, int(retries) + 1)
    base = max(0.5, float(backoff))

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

    for attempt in range(1, attempts + 1):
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
            ra = _retry_after(e)
            if ra is not None and attempt < attempts:
                wait = min(ra, 180)
                STATS["fail"] += 1
                STATS["retries"] += 1
                print(f"    [重试{attempt}/{attempts - 1}] 按 Retry-After 等 {wait:.0f}s")
                time.sleep(wait)
                continue
        except Exception as e:
            last = str(e)[:160]

        STATS["fail"] += 1
        if attempt < attempts:
            STATS["retries"] += 1
            wait = min(base * (2 ** (attempt - 1)), 120)
            wait *= 1 + random.uniform(0, 0.2)
            print(f"    [重试{attempt}/{attempts - 1}] {wait:.1f}s 后重试（{last[:60]}）")
            time.sleep(wait)

    raise RuntimeError(f"chat 失败({attempts}次): {last}")


# ---------------------------------------------------------------- 章节与 prompt

def split_chapters(md_text):
    """按一级标题切章，返回 [(title, body), ...]"""
    parts = re.split(H1_RE, md_text)
    chapters = []
    for i in range(1, len(parts) - 1, 2):
        chapters.append((parts[i].strip(), parts[i + 1]))
    return chapters


def preface_of(md_text):
    """首个 H1 之前的内容（无前言时返回空串），与 split_chapters 用同一正则。"""
    m = re.search(H1_RE, md_text)
    return (md_text[:m.start()] if m else md_text).rstrip()


def summary_valid(txt):
    """三个字段都要在，且各自后面有实际内容。"""
    if not txt or not isinstance(txt, str):
        return False
    for f in FIELDS:
        i = txt.find(f)
        if i < 0:
            return False
        rest = txt[i + len(f):].splitlines()
        line = rest[0].strip() if rest else ""
        if not line:
            return False
    return True


def summarize(title, body, retries=4, backoff=5):
    snippet = body[:2500]
    txt = chat(
        f"请为以下书籍章节写中文摘要（150字以内）和中英对照的章节名。\n"
        f"章节名：{title}\n正文节选：\n{snippet}\n\n"
        f"输出格式（严格遵守，三行都必须有内容）：\n"
        f"摘要：<中文摘要>\nEN-Title: <英文章名>\nEN-Summary: <英文摘要，一句话>",
        max_tokens=400, retries=retries, backoff=backoff)

    if summary_valid(txt):
        return txt

    print(f"    [格式] 摘要字段缺失或为空，重生成一次")
    fix = chat(
        f"下面这段输出格式不合格。请重写，三行都必须有实际内容：\n"
        f"摘要：<中文摘要>\nEN-Title: <英文>\nEN-Summary: <英文一句话>\n\n"
        f"原输出：\n{txt}\n\n章节名：{title}\n正文节选：\n{snippet}",
        max_tokens=400, retries=retries, backoff=backoff)
    if summary_valid(fix):
        return fix
    raise RuntimeError(f"摘要格式两次都不合格: {txt[:80]!r}")


def make_cards(title, body, n=3, retries=4, backoff=5):
    snippet = body[:2500]
    txt = chat(
        f"根据以下章节内容出 {n} 道复习题（先问后答，答案用 > 引用格式）。\n"
        f"章节：{title}\n内容节选：\n{snippet}",
        max_tokens=700, retries=retries, backoff=backoff)
    if not txt or len(txt.strip()) < 10:
        raise RuntimeError(f"复习卡内容过短: {txt[:60]!r}")
    return txt


# ---------------------------------------------------------------- cache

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
    """调用方需持有 file_lock。"""
    p = cache_path(src)
    atomic_write(p, json.dumps(cache, ensure_ascii=False, indent=1))


def chapter_key(title, body, cards=0):
    """key 纳入模型名与 cards 数量：换参数不会误复用旧结果。"""
    h = hashlib.sha1()
    h.update(MODEL.encode("utf-8"))
    h.update(b"\x00")
    h.update(str(cards).encode())
    h.update(b"\x00")
    h.update(title.encode("utf-8"))
    h.update(body[:2500].encode("utf-8"))
    return h.hexdigest()[:16]


def intro_key(chapters, results):
    """导读指纹：有序章节标题 + 摘要。书一变指纹就变。"""
    h = hashlib.sha1()
    h.update(MODEL.encode("utf-8"))
    for (t, _), (_t2, _b, s, _c) in zip(chapters, results):
        h.update(t.encode("utf-8"))
        h.update((s or "")[:400].encode("utf-8"))
    return "intro_" + h.hexdigest()[:16]


# ---------------------------------------------------------------- 组装

def build_book(md, results, intro):
    out = []
    pre = preface_of(md)
    if pre:
        out.append(pre)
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
    """唯一临时名 + fsync + rename，异常时清理临时文件。"""
    d = os.path.dirname(os.path.abspath(path)) or "."
    tmp = os.path.join(d, f".{os.path.basename(path)}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(Exception):
            if os.path.exists(tmp):
                os.remove(tmp)


def default_out(src):
    """用 splitext 构造，绝不返回源路径。"""
    root, ext = os.path.splitext(src)
    if ext.lower() == ".md":
        return root + "_AI增强版.md"
    return root + ext + "_AI增强版.md"


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--out", default=None)
    ap.add_argument("--cards", type=int, default=3)
    ap.add_argument("--workers", type=int, default=1,
                    help="并发章节数，默认1（max_inflight=1 的号池别调高）")
    ap.add_argument("--retries", type=int, default=4, help="额外重试次数，总尝试=retries+1")
    ap.add_argument("--backoff", type=float, default=5, help="指数退避基数秒")
    ap.add_argument("--no-resume", action="store_true", help="忽略 cache 全量重跑")
    ap.add_argument("--dry-run", action="store_true", help="只估算，不打模型")
    ap.add_argument("--stats", action="store_true", help="结束打印统计")
    a = ap.parse_args()

    if a.retries < 0:
        print("[ERR] --retries 不能为负（0 表示只试 1 次）")
        sys.exit(1)
    if a.backoff <= 0:
        print("[ERR] --backoff 必须 > 0")
        sys.exit(1)
    if a.workers < 1:
        print("[ERR] --workers 必须 >= 1")
        sys.exit(1)
    if a.cards < 0:
        print("[ERR] --cards 不能为负")
        sys.exit(1)

    if not os.path.exists(a.src):
        print(f"[ERR] 源文件不存在: {a.src}")
        sys.exit(1)

    # P0：输出路径绝不能是源文件
    out_path = a.out or default_out(a.src)
    if os.path.abspath(out_path) == os.path.abspath(a.src):
        print(f"[ERR] 输出路径与源文件相同，会覆盖原稿: {out_path}")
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
        k = chapter_key(title, body, a.cards)
        c = cache.get(k) or {}
        if summary_valid(c.get("summ")) and (a.cards <= 0 or c.get("cards")):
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
                        with file_lock(a.src):
                            cache = load_cache(a.src)
                            cache[k] = r
                            save_cache(a.src, cache)
            else:
                with ThreadPoolExecutor(max_workers=a.workers) as ex:
                    futs = {ex.submit(work, it): it for it in todo}
                    for fut in as_completed(futs):
                        done += 1
                        it = futs[fut]
                        print(f"  [{done}/{len(todo)}] {it[0][:34]}")
                        k, r = fut.result()
                        if r:
                            with file_lock(a.src):
                                cache = load_cache(a.src)
                                cache[k] = r
                                save_cache(a.src, cache)

        # 从 cache 汇总（续跑一致）
        cache = load_cache(a.src)
        results, miss_s, miss_c = [], [], []
        for title, body in chapters:
            k = chapter_key(title, body, a.cards)
            c = cache.get(k) or {}
            s = c.get("summ") if summary_valid(c.get("summ")) else ""
            cards = c.get("cards") or ""
            if not s:
                miss_s.append(title)
            elif a.cards > 0 and not cards:
                miss_c.append(title)
            results.append((title, body, s, cards if a.cards > 0 else ""))

        if miss_s or miss_c:
            print(f"\n[FAIL] 未生成增强版。")
            if miss_s:
                print(f"       缺摘要 {len(miss_s)}/{len(chapters)} 章: "
                      f"{[m[:20] for m in miss_s[:4]]}{' ...' if len(miss_s) > 4 else ''}")
            if miss_c:
                print(f"       缺复习卡 {len(miss_c)}/{len(chapters)} 章: "
                      f"{[m[:20] for m in miss_c[:4]]}{' ...' if len(miss_c) > 4 else ''}")
            print("       已完成部分已存 cache，重跑自动跳过。")
            sys.exit(2)

        ik = intro_key(chapters, results)
        intro = cache.get(ik)
        if not intro:
            all_summ = "\n".join(
                f"- 《{t}》: {s.splitlines()[0] if s else ''}" for t, _, s, _ in results)
            print("  生成全书导读...")
            try:
                intro = chat(f"为这本书写一段 200 字内的导读，吸引读者。\n各章摘要：\n{all_summ}",
                             max_tokens=350, retries=a.retries, backoff=a.backoff)
                with file_lock(a.src):
                    cache = load_cache(a.src)
                    cache[ik] = intro
                    save_cache(a.src, cache)
            except Exception as e:
                print(f"\n[FAIL] 导读失败: {str(e)[:120]}（各章摘要已存 cache，重跑只补导读）")
                sys.exit(2)
    finally:
        release_lock()

    with file_lock(a.src):
        atomic_write(out_path, build_book(md, results, intro))
    dt = time.time() - t0

    print(f"[OK] 增强版已生成: {out_path}")
    print(f"     大小 {os.path.getsize(out_path)} B / {len(chapters)} 章 / 用时 {dt:.0f}s")
    if a.stats:
        print(f"[STATS] 调用 {STATS['calls']} 次（成功 {STATS['ok']} / 失败 {STATS['fail']} / "
              f"重试 {STATS['retries']}），输入约 {STATS['prompt_chars'] // 1000}K 字符")


if __name__ == "__main__":
    main()
