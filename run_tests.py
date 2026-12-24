# -*- coding: utf-8 -*-
"""一键跑全部自检。任何一项失败，退出码非 0。

为什么要有这个：每个模块的 --selftest 只能证明自己没坏，
而审计查出的两个 P0（费率不生效、最低提现额不生效）恰恰都是
跨模块问题 —— 各自自检全绿，接起来就是错的。所以这里额外跑
一组跨模块契约检查。
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

CASES = [
    ("渲染模板", [os.path.join(HERE, "ebook_tpl_selftest.py")]),
    ("DRM 加密", [os.path.join(HERE, "converters", "ebook_drm.py"), "--selftest"]),
    ("付费门与章节切割", [os.path.join(HERE, "converters", "commercialize.py"), "--selftest"]),
    ("分销引擎", [os.path.join(HERE, "converters", "ebook_affiliate.py"), "--selftest"]),
    ("订单服务", [os.path.join(HERE, "converters", "ebook_orders.py"), "--selftest"]),
    ("后台管理", [os.path.join(HERE, "converters", "admin_console.py"), "--selftest"]),
    ("收款码直收", [os.path.join(HERE, "converters", "pay_qr.py"), "--selftest"]),
    ("后台运维", [os.path.join(HERE, "converters", "admin_ops.py"), "--selftest"]),
    ("后台支付", [os.path.join(HERE, "converters", "admin_payments.py"), "--selftest"]),
    ("后台安全", [os.path.join(HERE, "converters", "admin_security.py"), "--selftest"]),
    # 单元测试单独一条：里面是真 TLS 后台、真双因素、真子进程，慢，给 15 分钟。
    # 必须带 -t .：这样 discover 把 tests 当包导入，先跑 tests/__init__.py
    # 把 converters/ 挂进 sys.path。少了它，clone 下来直接跑会 7 个
    # ModuleNotFoundError（Muse01 沙箱就是这么撞的）。
    ("单元测试", ["-m", "unittest", "discover", "-s", "tests", "-t", "."], 900),
]


def run_one(name, argv, timeout=300):
    if argv[0] != "-m" and not os.path.exists(argv[0]):
        return False, "文件不存在"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.setdefault("ADMIN_PASSWORD", "selftest-only-not-a-real-password")
    try:
        proc = subprocess.run(
            [PY, "-X", "utf8"] + argv,
            capture_output=True, text=True, timeout=timeout,
            cwd=HERE, env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "超时 %ds" % timeout
    tail = [ln for ln in (proc.stdout + proc.stderr).strip().split("\n") if ln.strip()]
    return proc.returncode == 0, (tail[-1][:90] if tail else "")


def main():
    print("=" * 62)
    print("ebook-studio 全量自检")
    print("=" * 62)
    failed = []
    for case in CASES:
        name, argv = case[0], case[1]
        timeout = case[2] if len(case) > 2 else 300
        ok, msg = run_one(name, argv, timeout)
        print(("  [PASS] " if ok else "  [FAIL] ") + name.ljust(16) + msg)
        if not ok:
            failed.append(name)
    print("-" * 62)
    total, bad = len(CASES), len(failed)
    print("总计 %d 项，通过 %d，失败 %d" % (total, total - bad, bad))
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
