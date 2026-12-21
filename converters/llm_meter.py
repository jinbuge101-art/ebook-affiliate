# -*- coding: utf-8 -*-
"""
6.3 / 任意 OpenAI 兼容模型的用量记账客户端

为什么需要它：
    Magpie 3425 不提供历史用量查询接口（/v1/usage 等全 404），
    只有单次响应的 usage 字段。不主动记账，事后完全查不到消耗。

用法：
    from llm_meter import Meter

    m = Meter(model="sakana/xxx", base_url="http://127.0.0.1:8000/v1",
              ledger="C:/path/usage.jsonl", tag="admin_console")
    reply = m.chat([{"role":"user","content":"..."}], max_tokens=16000)
    # 每次调用自动追加一行 JSONL：时间/模型/耗时/输入输出 tokens/tag/成败

CLI：
    python llm_meter.py --report              # 汇总报告
    python llm_meter.py --report --days 7     # 最近 7 天
    python llm_meter.py --report --by tag     # 按 tag 聚合
    python llm_meter.py --tail 10             # 最近 10 条明细
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_LEDGER = os.path.join(
    os.path.expanduser("~"), ".hermes_llm_usage.jsonl"
)


def now_str() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


class Meter:
    """OpenAI 兼容 chat/completions 客户端 + 自动记账。"""

    def __init__(
        self,
        model: str,
        base_url: str = "http://127.0.0.1:8000/v1",
        ledger: str = DEFAULT_LEDGER,
        tag: str = "",
        api_key: str = "",
        timeout: int = 1800,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.ledger = ledger
        self.tag = tag
        self.api_key = api_key
        self.timeout = timeout

    # ---------- 记账 ----------

    def _record(self, entry: dict) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.ledger)), exist_ok=True)
        with open(self.ledger, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # ---------- 调用 ----------

    def chat(self, messages: list, max_tokens: int = 16000, temperature: float = 0.2) -> str:
        body = json.dumps(
            {
                "model": self.model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            self.base_url + "/chat/completions", data=body, headers=headers
        )

        t0 = time.time()
        entry = {
            "time": now_str(),
            "model": self.model,
            "tag": self.tag,
            "prompt_chars": sum(len(m.get("content", "")) for m in messages),
            "ok": False,
        }

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp = json.loads(r.read())
        except urllib.error.HTTPError as exc:
            entry.update(
                elapsed_s=round(time.time() - t0, 1),
                error=f"HTTP {exc.code}",
                error_body=exc.read()[:500].decode("utf-8", "replace"),
            )
            self._record(entry)
            raise
        except Exception as exc:  # noqa: BLE001
            entry.update(
                elapsed_s=round(time.time() - t0, 1),
                error=f"{type(exc).__name__}: {str(exc)[:300]}",
            )
            self._record(entry)
            raise

        elapsed = round(time.time() - t0, 1)
        usage = resp.get("usage") or {}
        txt = resp["choices"][0]["message"]["content"] or ""
        finish = resp["choices"][0].get("finish_reason")

        entry.update(
            ok=True,
            elapsed_s=elapsed,
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
            reasoning_tokens=(usage.get("completion_tokens_details") or {}).get(
                "reasoning_tokens", 0
            ),
            cached_tokens=(usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens", 0
            ),
            reply_chars=len(txt),
            finish_reason=finish,
            response_model=resp.get("model", ""),
            request_id=resp.get("id", ""),
        )
        self._record(entry)

        return txt

    def ask(self, prompt: str, **kwargs) -> str:
        return self.chat([{"role": "user", "content": prompt}], **kwargs)


# ---------- 报告 ----------

def read_ledger(path: str) -> list:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def build_report(entries: list, days: int = 0, by: str = "model") -> str:
    if days > 0:
        cutoff = (datetime.now(BEIJING_TZ) - timedelta(days=days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        entries = [e for e in entries if e.get("time", "") >= cutoff]

    if not entries:
        return "（账本为空，或指定范围内没有记录）"

    ok = [e for e in entries if e.get("ok")]
    bad = [e for e in entries if not e.get("ok")]

    lines = []
    lines.append("=" * 78)
    lines.append(f"LLM 用量报告  |  {now_str()}  |  范围: "
                 + (f"最近 {days} 天" if days else "全部")
                 + f"  |  账本: {len(entries)} 条")
    lines.append("=" * 78)

    tot_in = sum(e.get("prompt_tokens", 0) for e in ok)
    tot_out = sum(e.get("completion_tokens", 0) for e in ok)
    tot_time = sum(e.get("elapsed_s", 0) for e in ok)
    tot_cache = sum(e.get("cached_tokens", 0) for e in ok)

    lines.append("")
    lines.append("### 总计")
    lines.append(f"| 项 | 值 |")
    lines.append(f"|---|---|")
    lines.append(f"| 调用次数 | {len(entries)}（成功 {len(ok)} / 失败 {len(bad)}） |")
    lines.append(f"| 输入 tokens | {tot_in:,} |")
    lines.append(f"| 输出 tokens | {tot_out:,} |")
    lines.append(f"| 合计 tokens | {tot_in + tot_out:,} |")
    lines.append(f"| 命中缓存 tokens | {tot_cache:,} |")
    lines.append(f"| 总耗时 | {tot_time / 60:.1f} 分钟 |")

    if ok:
        avg = (tot_in + tot_out) / len(ok)
        lines.append(f"| 平均每次 tokens | {avg:,.0f} |")

    # 分组
    key = {"model": "model", "tag": "tag", "day": "day"}.get(by, "model")
    groups = {}
    for e in ok:
        if key == "day":
            k = e.get("time", "")[:10]
        else:
            k = e.get(key) or "(未标注)"
        g = groups.setdefault(k, {"n": 0, "in": 0, "out": 0, "t": 0.0})
        g["n"] += 1
        g["in"] += e.get("prompt_tokens", 0)
        g["out"] += e.get("completion_tokens", 0)
        g["t"] += e.get("elapsed_s", 0)

    lines.append("")
    lines.append(f"### 按 {key} 聚合")
    lines.append(f"| {key} | 次数 | 输入tokens | 输出tokens | 耗时(秒) |")
    lines.append("|---|---|---|---|---|")
    for k in sorted(groups, key=lambda x: -groups[x]["in"] - groups[x]["out"]):
        g = groups[k]
        lines.append(f"| `{k}` | {g['n']} | {g['in']:,} | {g['out']:,} | {g['t']:.0f} |")

    if bad:
        lines.append("")
        lines.append(f"### 失败记录（{len(bad)} 条）")
        lines.append("| 时间 | 模型 | tag | 错误 |")
        lines.append("|---|---|---|---|")
        for e in bad[-10:]:
            lines.append(
                f"| {e.get('time','')} | `{e.get('model','')[:28]}` | "
                f"{e.get('tag','')} | {str(e.get('error',''))[:60]} |"
            )

    return "\n".join(lines)


def tail_entries(entries: list, n: int) -> str:
    if not entries:
        return "（账本为空）"
    lines = [f"最近 {min(n, len(entries))} 条记录", ""]
    for e in entries[-n:]:
        status = "OK " if e.get("ok") else "ERR"
        lines.append(
            f"{e.get('time','')}  {status}  {e.get('tag','')[:16]:16s}  "
            f"in={e.get('prompt_tokens',0):>7,}  out={e.get('completion_tokens',0):>6,}  "
            f"{e.get('elapsed_s',0):>6.1f}s  {str(e.get('error',''))[:40]}"
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="LLM 用量记账与报告")
    p.add_argument("--ledger", default=DEFAULT_LEDGER, help="账本路径")
    p.add_argument("--report", action="store_true", help="输出汇总报告")
    p.add_argument("--days", type=int, default=0, help="只看最近 N 天，0=全部")
    p.add_argument("--by", default="model", choices=["model", "tag", "day"], help="聚合维度")
    p.add_argument("--tail", type=int, default=0, help="显示最近 N 条明细")
    p.add_argument("--json", action="store_true", help="JSON 输出")
    args = p.parse_args(argv)

    entries = read_ledger(args.ledger)

    if args.json:
        print(json.dumps(entries[-args.tail:] if args.tail else entries,
                         ensure_ascii=False, indent=2))
        return 0

    if args.tail:
        print(tail_entries(entries, args.tail))
        return 0

    print(build_report(entries, days=args.days, by=args.by))
    return 0


if __name__ == "__main__":
    sys.exit(main())
