# -*- coding: utf-8 -*-
"""ebook-studio 一键启动器。

客户视角只做一件事：双击（或 python start.py），30 秒内看到登录页。
中间这些全部自动化，客户不需要碰：
  · 生成 .env（随机密钥 + 管理员密码）并加载进环境变量
  · 建数据目录、初始化三个库、生成 books.json
  · 体检（缺依赖就明确告诉装哪一条，不是甩 traceback）
  · 拉起后台 8902 与订单 8901，等端口就绪，自动开浏览器
  · Ctrl+C 一次停掉两个服务

用法：
    python start.py                  # 正常启动
    python start.py --init-only      # 只初始化，不启动服务
    python start.py --no-browser     # 不自动开浏览器（容器里用）
    python start.py --host 0.0.0.0   # 允许局域网访问（会提示风险）
"""
import argparse
import os
import secrets
import socket
import subprocess
import sys
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

ENV_FILE = os.path.join(HERE, ".env")
BOOKS_FILE_NAME = "books.json"

# 需要自动生成的四把密钥（互相独立：一把泄露不影响其他）
SECRET_KEYS = [
    ("ADMIN_PASSWORD", 16, "后台登录密码"),
    ("EBOOK_PAY_SECRET", 32, "支付回调验签密钥"),
    ("EBOOK_ACT_SECRET", 32, "激活码签名密钥"),
    ("EBOOK_ORDER_TOKEN", 32, "订单查询令牌"),
    ("EBOOK_DRM_SECRET", 32, "电子书正文加密主密钥"),
]


def data_dir():
    d = os.environ.get("EBOOK_DATA_DIR")
    if not d:
        d = os.path.join(os.path.expanduser("~"), ".ebook-studio")
    return os.path.abspath(d)


def load_env(path):
    """读 .env（KEY=VALUE，# 开头是注释）。已存在的环境变量优先，不覆盖。"""
    loaded = {}
    if not os.path.exists(path):
        return loaded
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip().strip('"').strip("'")
            loaded[key] = val
            if key not in os.environ:
                os.environ[key] = val
    return loaded


def _env_safe(val):
    r"""把 Windows 反斜杠路径转成正斜杠。

    坑：.env 里写 C:\Users\<用户名>\.ebook-studio，一旦被 shell 的
    `source` / `set -a` 加载，反斜杠会被当转义符吃掉，路径变成
    C:Users<用户名>.ebook-studio（实测报 [Errno 2] No such file or directory）。
    Python 自己读 .env 不受影响，但 Docker entrypoint、make、bash 脚本
    都会踩。统一写正斜杠，Python 和 shell 都能正确解析。

    注意 docstring 必须带 r 前缀：里面有 \U 序列，非 raw 会被
    Python 当 Unicode 转义，直接 SyntaxError（实测踩过）。
    """
    if os.sep == "\\" and isinstance(val, str) and ("\\" in val or os.sep in val):
        # 只转路径样子的值，不碰密钥（密钥里也可能有反斜杠，但那不影响使用）
        if (len(val) > 2 and val[1] == ":") or val.startswith("\\\\"):
            return val.replace("\\", "/")
    return val


def write_env(path, values):
    lines = [
        "# ebook-studio 配置（由 start.py 自动生成）",
        "# 改完需要重启服务才生效。这个文件不要提交到 git、不要发给别人。",
        "# 路径统一用正斜杠：反斜杠会被 shell 的 source 当转义符吃掉。",
        "",
    ]
    for key, val in values.items():
        lines.append("%s=%s" % (key, _env_safe(val)))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def ensure_env():
    """首次运行生成密钥；已有 .env 就补缺项，不覆盖用户改过的值。"""
    existing = load_env(ENV_FILE)
    changed = False
    created_keys = []

    for key, length, desc in SECRET_KEYS:
        # 三个来源按优先级：环境变量 > .env 里已有的 > 新生成
        # 只看 os.environ 会让「.env 里缺 ADMIN_PASSWORD」永远补不上，
        # 启动时 admin_console 直接 exit(1)，客户看到的是一行看不懂的报错。
        cur = os.environ.get(key) or existing.get(key) or ""
        if not cur:
            cur = secrets.token_urlsafe(length)[:max(length, 24)]
            created_keys.append((key, desc))
        if existing.get(key) != cur:
            existing[key] = cur
            changed = True
        os.environ[key] = cur

    d = data_dir()
    defaults = {
        "EBOOK_DATA_DIR": d,
        "EBOOK_BOOKS_FILE": os.path.join(d, BOOKS_FILE_NAME),
        "EBOOK_BOOK_DIR": os.path.join(d, "books"),
        "EBOOK_AFF_DB": os.path.join(d, "aff.db"),
        "EBOOK_SETTINGS_DB": os.path.join(d, "admin_settings.db"),
        "EBOOK_ORDERS_DB": os.path.join(d, "orders.db"),
        "EBOOK_HOLD_DAYS": "7",
        "EBOOK_ADMIN_PORT": "8902",
        "EBOOK_ORDERS_PORT": "8901",
    }
    for key, val in defaults.items():
        # 环境变量里显式给了值，就以它为准并写进 .env ——
        # 否则「这次用 EBOOK_ADMIN_PORT=8922 启动成功，下次不 export 就变回 8902」，
        # 客户会觉得"配置自己会变"。
        if os.environ.get(key):
            val = os.environ[key]
        if key not in existing or existing.get(key) != val:
            existing[key] = val
            changed = True
        os.environ[key] = val

    if changed or not os.path.exists(ENV_FILE):
        write_env(ENV_FILE, existing)

    return created_keys


def ensure_dirs_and_books():
    d = data_dir()
    for sub in ("", "books", "backups", "output"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)

    books_json = os.environ["EBOOK_BOOKS_FILE"]
    if not os.path.exists(books_json):
        example = os.path.join(HERE, "books.example.json")
        if os.path.exists(example):
            with open(example, encoding="utf-8") as f:
                body = f.read()
            with open(books_json, "w", encoding="utf-8", newline="\n") as f:
                f.write(body)
            print("[初始化] 已生成商品配置：%s" % books_json)
            print("         请改成你自己的书名与价格（amount_cents 单位是「分」）")


def port_open(port, host="127.0.0.1"):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def wait_port(port, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(0.35)
    return False


def run_doctor():
    """体检。返回 True 表示可以启动（有 WARN 也放行）。"""
    doctor = os.path.join(HERE, "scripts", "doctor.py")
    if not os.path.exists(doctor):
        print("[跳过] 没找到 scripts/doctor.py，直接启动")
        return True
    proc = subprocess.run([PY, "-X", "utf8", doctor, "--fix"],
                          cwd=HERE, env=os.environ.copy())
    return proc.returncode == 0


def spawn(cmd, title):
    print("[启动] %s" % title)
    return subprocess.Popen(cmd, cwd=HERE, env=os.environ.copy())


def main():
    ap = argparse.ArgumentParser(description="ebook-studio 一键启动")
    ap.add_argument("--init-only", action="store_true", help="只初始化，不启动服务")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址。默认 127.0.0.1 仅本机；局域网访问用 0.0.0.0")
    ap.add_argument("--skip-doctor", action="store_true", help="跳过体检（不推荐）")
    args = ap.parse_args()

    print("=" * 60)
    print("ebook-studio 启动中")
    print("=" * 60)

    created = ensure_env()
    if created:
        print("[初始化] 已生成密钥（请妥善保存 .env，不要发给别人）：")
        for key, desc in created:
            print("         %-22s %s" % (key, desc))
    else:
        print("[初始化] 配置已存在：%s" % ENV_FILE)

    ensure_dirs_and_books()

    if not args.skip_doctor:
        if not run_doctor():
            print("\n[中止] 体检有必须先修的问题，见上方 ✗ 项。")
            print("       最常见的两个：① 没装依赖 → pip install -r requirements.txt")
            print("                     ② 端口被占 → 关掉旧进程再启动")
            return 1

    if args.init_only:
        print("\n[完成] 初始化完毕，未启动服务。")
        return 0

    admin_port = int(os.environ["EBOOK_ADMIN_PORT"])
    orders_port = int(os.environ["EBOOK_ORDERS_PORT"])

    for name, port in (("后台", admin_port), ("订单", orders_port)):
        if port_open(port):
            print("\n[中止] %s端口 %d 已被占用。" % (name, port))
            print("       先关掉占用它的进程，或改 .env 里的端口号。")
            return 1

    if args.host == "0.0.0.0":
        print("\n[提醒] 已监听 0.0.0.0，同网段任何人都能访问后台。")
        print("       正式对外请套 Nginx/Caddy 加 HTTPS，别直接裸奔。")

    procs = []
    try:
        procs.append(spawn(
            [PY, "-X", "utf8", os.path.join(HERE, "converters", "admin_console.py"),
             "--host", args.host, "--port", str(admin_port),
             "--aff-db", os.environ["EBOOK_AFF_DB"],
             "--orders-db", os.environ["EBOOK_ORDERS_DB"],
             "--settings-db", os.environ["EBOOK_SETTINGS_DB"],
             "--backup-dir", os.path.join(data_dir(), "backups")],
            "后台管理"))

        procs.append(spawn(
            [PY, "-X", "utf8", os.path.join(HERE, "converters", "ebook_orders.py"),
             "--db", os.environ["EBOOK_ORDERS_DB"], "serve",
             "--host", args.host, "--port", str(orders_port)],
            "订单服务"))

        ok_admin = wait_port(admin_port)
        ok_orders = wait_port(orders_port)

        print()
        if ok_admin:
            print("[就绪] 后台管理  http://127.0.0.1:%d" % admin_port)
            print("       登录密码见 %s 里的 ADMIN_PASSWORD" % ENV_FILE)
        else:
            print("[失败] 后台 25 秒内没起来，看上面的报错。")
        if ok_orders:
            print("[就绪] 购买页面  http://127.0.0.1:%d/buy?book=书名&ref=分销码" % orders_port)
        else:
            print("[失败] 订单服务 25 秒内没起来，看上面的报错。")

        if ok_admin and not args.no_browser:
            try:
                webbrowser.open("http://127.0.0.1:%d" % admin_port)
            except Exception:
                pass

        print("\n按 Ctrl+C 停止全部服务。")
        while True:
            time.sleep(1)
            for p in procs:
                if p.poll() is not None:
                    print("\n[退出] 有服务已停止（退出码 %s），一并关掉其他服务。" % p.returncode)
                    return 1
    except KeyboardInterrupt:
        print("\n[停止] 正在关闭服务……")
        return 0
    finally:
        for p in procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        for p in procs:
            try:
                p.wait(timeout=6)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        print("[停止] 已全部关闭。")


if __name__ == "__main__":
    sys.exit(main())
