# -*- coding: utf-8 -*-
"""
让 6.3 写代码的统一入口（带自动用量记账）

替换掉原来裸 urllib 的 t4_magpie_admin.py —— 那版不记 usage，
事后完全查不到 6.3 花了多少 token。

用法：
    python ask63.py --task-file spec.txt --out out.py --tag admin_console
    python ask63.py --task-file spec.txt --out out.py --tag xxx --continue 4

自动：
    - 从 Magpie /v1/models 动态取 id 含 6.3 的模型
    - 每次调用（含续写）都记账到 ~/.hermes_llm_usage.jsonl
    - 代码被截断时自动续写，最多 N 轮
"""

import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from llm_meter import Meter, DEFAULT_LEDGER  # noqa: E402


def pick_model(base_url: str, needle: str = "6.3") -> str:
    with urllib.request.urlopen(base_url.rstrip("/") + "/models", timeout=20) as r:
        data = json.loads(r.read())
    ids = [m["id"] for m in data.get("data", []) if needle in m["id"]]
    if not ids:
        raise SystemExit(f"错误：{base_url} 上找不到含 {needle!r} 的模型")
    return ids[0]


def extract_code(text: str) -> str:
    if "```python" in text:
        return text.split("```python", 1)[1].split("```", 1)[0].strip()
    if "```" in text:
        return text.split("```", 1)[1].split("```", 1)[0].strip()
    return text.strip()


def looks_complete(code: str, min_lines: int = 800) -> bool:
    lines = code.count("\n") + 1
    tail = code[-3000:]
    return "__main__" in tail and lines >= min_lines


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="让 6.3 写代码，自动记账")
    p.add_argument("--task-file", required=True, help="任务规格文件")
    p.add_argument("--out", required=True, help="输出 .py 路径")
    p.add_argument("--tag", default="", help="账本 tag，建议填模块名")
    p.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    p.add_argument("--model", default="", help="指定模型，留空则自动取含 6.3 的")
    p.add_argument("--needle", default="6.3", help="模型 id 匹配关键字")
    p.add_argument("--max-tokens", type=int, default=16000)
    p.add_argument("--continue", dest="cont", type=int, default=4, help="最多续写轮数")
    p.add_argument("--ledger", default=DEFAULT_LEDGER)
    p.add_argument("--min-lines", type=int, default=800, help="判定完整的行数下限")
    args = p.parse_args(argv)

    model = args.model or pick_model(args.base_url, args.needle)
    task = open(args.task_file, encoding="utf-8").read()
    print(f"[0] 模型: {model}")
    print(f"[1] 任务 {len(task)} 字符")

    m = Meter(model=model, base_url=args.base_url, ledger=args.ledger, tag=args.tag)

    reply = m.chat([{"role": "user", "content": task}], max_tokens=args.max_tokens)
    code = extract_code(reply)
    print(f"[2] 首轮 {len(code)} 字符")

    for attempt in range(args.cont):
        lines = code.count("\n") + 1
        done = looks_complete(code, args.min_lines)
        print(f"[{3 + attempt}] {lines} 行，完整={done}")
        if done:
            break
        print("    续写中...")
        msgs = [
            {"role": "user", "content": task},
            {"role": "assistant", "content": "```python\n" + code + "\n```"},
            {"role": "user", "content": (
                "上面代码被截断了。请从截断处**继续输出剩余部分**，不要重复已输出的内容，"
                "不要加解释，直接从断点继续写代码。最后必须包含 "
                "`if __name__ == '__main__':` 和完整的 argparse 入口。"
            )},
        ]
        try:
            more = extract_code(m.chat(msgs, max_tokens=args.max_tokens))
        except Exception as exc:  # noqa: BLE001
            print(f"    续写失败: {type(exc).__name__}: {exc}")
            break
        if more and not more.startswith(code[-200:]):
            code = code + "\n" + more
        print(f"    累计 {code.count(chr(10)) + 1} 行")

    with open(args.out, "w", encoding="utf-8") as f:
        f.write(code)
    print(f"[OK] 落盘 {args.out}（{code.count(chr(10)) + 1} 行）")

    # 立即打印本次的用量小结
    entries = [e for e in _read(args.ledger) if e.get("tag") == args.tag]
    if entries:
        tin = sum(e.get("prompt_tokens", 0) for e in entries)
        tout = sum(e.get("completion_tokens", 0) for e in entries)
        print(f"[用量] {len(entries)} 次调用，输入 {tin:,} tokens，输出 {tout:,} tokens")
    return 0


def _read(path: str) -> list:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


if __name__ == "__main__":
    sys.exit(main())
