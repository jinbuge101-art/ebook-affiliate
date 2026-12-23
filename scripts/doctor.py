# -*- coding: utf-8 -*-
"""启动前体检：把所有「启动即失败」变成「启动即报告」。

审计实测的原始故障链：
  python admin_console.py            → 环境变量 ADMIN_PASSWORD 未设置，直接退出
  python ebook_orders.py serve       → books.json 不存在，配置错误
  换目录启动                          → 静默生成一套空库，日志还显示"已启动"
这些在客户机器上都是"买了打不开"，所以统一在这里拦。

用法：
    python scripts/doctor.py            # 只体检
    python scripts/doctor.py --fix      # 缺的目录/文件自动补齐
"""
import argparse
import os
import socket
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"

REQUIRED_ENV = [
    ("ADMIN_PASSWORD", "后台登录密码", True),
    ("EBOOK_PAY_SECRET", "支付回调验签密钥", True),
    ("EBOOK_ACT_SECRET", "激活码签名密钥", True),
    ("EBOOK_ORDER_TOKEN", "订单查询令牌", True),
    ("EBOOK_DRM_SECRET", "电子书正文加密主密钥", False),
    ("EBOOK_STAT_TOKEN", "阅读统计报表/上报令牌", False),
]

OPTIONAL_ENV = [
    "EBOOK_DATA_DIR", "EBOOK_BOOKS_FILE", "EBOOK_BOOK_DIR",
    "EBOOK_AFF_DB", "EBOOK_HOLD_DAYS", "EBOOK_SETTINGS_DB",
    "EBOOK_ADMIN_PORT", "EBOOK_ORDERS_PORT", "EBOOK_PAYMENT_URL",
]

PY_MODULES = [
    ("markdown", "Markdown 转 HTML（出书必需）", True),
    ("Crypto", "ChaCha20 加密（加密交付必需）", True),
    ("PIL", "图片处理", True),
    ("qrcode", "二维码（2FA 与推广码，缺了降级为文本）", False),
    ("numpy", "图片矩阵运算", False),
    ("cryptography", "TLS 证书 / TOTP 加密 / 在线阅读（启动必需）", True),
]

PORTS = [("后台管理", "EBOOK_ADMIN_PORT", 8902), ("订单服务", "EBOOK_ORDERS_PORT", 8901)]


def data_dir():
    d = os.environ.get("EBOOK_DATA_DIR")
    if not d:
        d = os.path.join(os.path.expanduser("~"), ".ebook-studio")
    return os.path.abspath(d)


def check_python():
    v = sys.version_info
    if v < (3, 10):
        return FAIL, "Python %d.%d 太低，需要 3.10 以上" % (v[0], v[1])
    return PASS, "Python %d.%d.%d" % (v[0], v[1], v[2])


def check_modules():
    out = []
    for mod, desc, required in PY_MODULES:
        try:
            __import__(mod)
            out.append((PASS, "%s — %s" % (mod, desc)))
        except ImportError:
            out.append((FAIL if required else WARN,
                        "%s 未安装 — %s。修：pip install -r requirements.txt" % (mod, desc)))
    return out


def check_env():
    out = []
    for key, desc, required in REQUIRED_ENV:
        val = os.environ.get(key, "")
        if not val:
            out.append((FAIL if required else WARN,
                        "%s 未设置 — %s。修：跑 start.py 自动生成，或手动写进 .env" % (key, desc)))
        elif len(val) < 8:
            out.append((WARN, "%s 太短（%d 位）— %s" % (key, len(val), desc)))
        else:
            out.append((PASS, "%s 已设置（%d 位）" % (key, len(val))))
    return out


def check_data_dir(fix):
    d = data_dir()
    try:
        os.makedirs(d, exist_ok=True)
        for sub in ("books", "backups", "output"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        probe = os.path.join(d, ".write_probe")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return PASS, "数据目录可写：%s" % d
    except OSError as exc:
        return FAIL, "数据目录不可写：%s（%s）" % (d, exc)


def check_books(fix):
    d = data_dir()
    books_json = os.environ.get("EBOOK_BOOKS_FILE") or os.path.join(d, "books.json")
    if os.path.exists(books_json):
        try:
            import json
            with open(books_json, encoding="utf-8") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict) or not cfg:
                return FAIL, "商品配置是空对象：%s" % books_json
            return PASS, "商品配置可用，共 %d 本：%s" % (len(cfg), books_json)
        except Exception as exc:
            return FAIL, "商品配置解析失败：%s（%s）" % (books_json, exc)
    if fix:
        import json
        example = os.path.join(ROOT, "books.example.json")
        try:
            if os.path.exists(example):
                with open(example, encoding="utf-8") as f:
                    body = f.read()
                with open(books_json, "w", encoding="utf-8") as f:
                    f.write(body)
                return WARN, "已从示例生成 %s，请改成你自己的书名与价格" % books_json
        except OSError as exc:
            return FAIL, "生成商品配置失败：%s" % exc
    return FAIL, "商品配置不存在：%s（修：加 --fix，或手写一个）" % books_json


def check_ports():
    out = []
    for name, env_key, default in PORTS:
        port = int(os.environ.get(env_key) or default)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.6)
        try:
            busy = s.connect_ex(("127.0.0.1", port)) == 0
        finally:
            s.close()
        if busy:
            out.append((WARN, "%s端口 %d 已被占用（可能是上次没关干净）" % (name, port)))
        else:
            out.append((PASS, "%s端口 %d 空闲" % (name, port)))
    return out


def check_db_writable():
    d = data_dir()
    target = os.path.join(d, ".db_probe.sqlite")
    try:
        conn = sqlite3.connect(target)
        conn.execute("CREATE TABLE IF NOT EXISTS t(x INTEGER)")
        conn.commit()
        conn.close()
        os.remove(target)
        return PASS, "SQLite 可读写"
    except Exception as exc:
        return FAIL, "SQLite 不可用：%s" % exc


def check_templates():
    try:
        import ebook_tpl
        sizes = (len(ebook_tpl.CSS_TPL), len(ebook_tpl.JS_TPL), len(ebook_tpl.HTML_TPL))
        if min(sizes) < 100:
            return FAIL, "渲染模板不完整：%s" % (sizes,)
        return PASS, "渲染模板已内置：CSS %d / JS %d / HTML %d 字符" % sizes
    except Exception as exc:
        return FAIL, "渲染模板加载失败：%s" % exc


def main():
    ap = argparse.ArgumentParser(description="ebook-studio 启动前体检")
    ap.add_argument("--fix", action="store_true", help="自动补齐缺失的目录与商品配置")
    args = ap.parse_args()

    groups = [
        ("运行环境", [check_python()] + check_modules()),
        ("密钥配置", check_env()),
        ("数据目录", [check_data_dir(args.fix), check_db_writable()]),
        ("商品配置", [check_books(args.fix)]),
        ("端口占用", check_ports()),
        ("渲染管线", [check_templates()]),
    ]

    fails, warns = 0, 0
    print("=" * 64)
    print("ebook-studio 体检报告")
    print("=" * 64)
    for title, items in groups:
        print("\n【%s】" % title)
        for status, msg in items:
            mark = {"PASS": "  ✓", "WARN": "  !", "FAIL": "  ✗"}[status]
            print("%s %s" % (mark, msg))
            if status == FAIL:
                fails += 1
            elif status == WARN:
                warns += 1

    print("\n" + "-" * 64)
    if fails:
        print("结论：%d 项必须先修，%d 项建议修。修完再启动。" % (fails, warns))
        print("提示：跑 python start.py 会自动生成密钥并补齐目录。")
        return 1
    if warns:
        print("结论：可以启动，但有 %d 项建议处理。" % warns)
        return 0
    print("结论：全部通过，可以启动。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
