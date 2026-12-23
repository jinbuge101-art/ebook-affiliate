# -*- coding: utf-8 -*-
"""ebook-studio 一键启动器（本地 dev / 单机 / 容器共用同一条路）。

为什么启动器里带一个 TLS 反代：
  后台（admin_console）与订单（ebook_orders）按生产门禁写死——
  只绑回环、只认 HTTPS（直连 TLS 或受控回环代理的 X-Forwarded-Proto）、
  固定 Origin/Host、登录必须 TOTP。旧启动器直接把两个后端裸 HTTP
  拉起来，默认路径必死（后台拒绝非回环/无 TLS，订单拒绝无 Origin）。
  这里不放松任何后端门禁，而是把门禁要的东西接齐：

  · 后端永远只绑 127.0.0.1 的内部端口，不直接对外；
  · 启动器在公开端口（默认后台 8902 / 订单 8901）做 TLS 终结反代，
    向后端注入 Host=<origin>、X-Forwarded-Proto=https、X-Real-IP=<对端>，
    并把 EBOOK_TRUSTED_PROXIES 固定包含 127.0.0.1；
  · 首次启动自动生成：.env 密钥、自签 TLS 证书、TOTP 加密钥文件、
    在线激活/内容密钥（各 32 字节、0600、互不相同），并完成 TOTP
    首次绑定——绑定密钥只写进数据目录 secrets/totp-enroll.txt（0600），
    用验证器 App 添加后请删除该文件；丢了绑定用 --reset-2fa 在本机重绑；
  · 正式域名部署：设 ADMIN_ORIGIN / EBOOK_READER_ORIGIN 为你的
    https://域名，并用 EBOOK_TLS_CERT / EBOOK_TLS_KEY 指向真证书，
    其余接线不变。也可以在启动器前面再套 Caddy/nginx（见 DEPLOYMENT.md）。

用法：
    python start.py                  # 本地启动（仅本机，浏览器自动开后台）
    python start.py --dev            # 同上，显式本地 dev 模式
    python start.py --init-only      # 只初始化配置/密钥/证书，不启动服务
    python start.py --no-browser     # 不自动开浏览器（容器里用）
    python start.py --host 0.0.0.0   # 反代监听全网卡（容器/LAN；后台仍有 TLS+TOTP）
    python start.py --reset-2fa      # 本机重绑 TOTP（旧绑定作废）
"""
import argparse
import base64
import http.client
import os
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
BOOKS_FILE_NAME = "books.json"

SECRET_KEYS = [
    ("ADMIN_PASSWORD", 16, "后台登录密码"),
    ("EBOOK_PAY_SECRET", 32, "支付回调验签密钥"),
    ("EBOOK_ACT_SECRET", 32, "激活码签名密钥"),
    ("EBOOK_ORDER_TOKEN", 32, "订单查询令牌"),
    ("EBOOK_DRM_SECRET", 32, "电子书正文加密主密钥"),
    ("EBOOK_STAT_TOKEN", 32, "阅读统计报表/上报令牌"),
]


def data_dir():
    d = os.environ.get("EBOOK_DATA_DIR")
    if not d:
        d = os.path.join(os.path.expanduser("~"), ".ebook-studio")
    return os.path.abspath(d)


def env_file_path():
    """ .env 位置：显式 EBOOK_ENV_FILE > 已有 ./.env > 数据目录/.env > ./.env。

    容器里 /app 通常只读且重建即丢，compose 会设 EBOOK_ENV_FILE=/data/.env
    让密钥随数据卷持久化；本地老用户已有的 ./.env 优先，绝不另起一份
    把旧激活码/密码作废。
    """
    explicit = os.environ.get("EBOOK_ENV_FILE")
    if explicit:
        return os.path.abspath(explicit)
    local = os.path.join(HERE, ".env")
    if os.path.exists(local):
        return local
    if os.environ.get("EBOOK_DATA_DIR"):
        return os.path.join(data_dir(), ".env")
    return local


ENV_FILE = env_file_path()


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
    r"""把 Windows 反斜杠路径转成正斜杠（shell source 会吃掉反斜杠）。"""
    if os.sep == "\\" and isinstance(val, str) and ("\\" in val or os.sep in val):
        if (len(val) > 2 and val[1] == ":") or val.startswith("\\\\"):
            return val.replace("\\", "/")
    return val


def _chmod_private(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def write_env(path, values):
    lines = [
        "# ebook-studio 配置（由 start.py 自动生成）",
        "# 改完需要重启服务才生效。这个文件不要提交到 git、不要发给别人。",
        "# 路径统一用正斜杠：反斜杠会被 shell 的 source 当转义符吃掉。",
        "",
    ]
    for key, val in values.items():
        lines.append("%s=%s" % (key, _env_safe(val)))
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    _chmod_private(path, 0o600)


def ensure_env():
    """首次运行生成密钥；已有 .env 就补缺项，不覆盖用户改过的值。"""
    existing = load_env(ENV_FILE)
    changed = False
    created_keys = []
    for key, length, desc in SECRET_KEYS:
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
        "EBOOK_BACKUP_DIR": os.path.join(d, "backups"),
        "EBOOK_HOLD_DAYS": "7",
        "EBOOK_ADMIN_PORT": "8902",
        "EBOOK_ORDERS_PORT": "8901",
    }
    for key, val in defaults.items():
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
    for sub in ("", "books", "output"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    os.makedirs(os.environ["EBOOK_BACKUP_DIR"], exist_ok=True)
    secrets_dir = os.path.join(d, "secrets")
    os.makedirs(secrets_dir, exist_ok=True)
    _chmod_private(secrets_dir, 0o700)
    books_json = os.environ["EBOOK_BOOKS_FILE"]
    if not os.path.exists(books_json):
        example = os.path.join(HERE, "books.example.json")
        if os.path.exists(example):
            with open(example, encoding="utf-8") as f:
                body = f.read()
            os.makedirs(os.path.dirname(os.path.abspath(books_json)), exist_ok=True)
            with open(books_json, "w", encoding="utf-8", newline="\n") as f:
                f.write(body)
            print("[初始化] 已生成商品配置：%s" % books_json)
            print("         请改成你自己的书名与价格（amount_cents 单位是「分」）")


# ---------- 门禁接线：密钥文件 / TLS / Origin / 可信代理 ----------

def _ensure_key_file(path, label):
    """32 字节随机密钥文件，O_EXCL 首创、永不覆盖；已存在则校验长度。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    _chmod_private(parent, 0o700)
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = f.read()
        if len(data) != 32:
            raise SystemExit(
                "[中止] %s 长度应为 32 字节（现 %d）：%s\n"
                "       不会自动覆盖已有密钥；确认无用后手动移走再启动。"
                % (label, len(data), path))
        _chmod_private(path, 0o600)
        return False
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, secrets.token_bytes(32))
        os.fsync(fd)
    finally:
        os.close(fd)
    _chmod_private(path, 0o600)
    print("[初始化] 已生成%s：%s" % (label, path))
    return True


def _valid_https_origin(url, name):
    p = urlparse(url or "")
    if (p.scheme != "https" or not p.hostname or p.username is not None
            or p.path not in ("", "/") or p.query or p.fragment):
        raise SystemExit(
            "[中止] %s 须为固定 HTTPS 来源（如 https://admin.example.com），现值：%r"
            % (name, url))
    return "https://" + p.netloc


def ensure_runtime(admin_port, orders_port):
    """把后端门禁要求的 env/文件接齐。返回 (cert, key) 供反代终结 TLS。"""
    d = data_dir()
    secrets_dir = os.path.join(d, "secrets")
    os.environ["ADMIN_ORIGIN"] = _valid_https_origin(
        os.environ.get("ADMIN_ORIGIN") or "https://127.0.0.1:%d" % admin_port,
        "ADMIN_ORIGIN")
    os.environ["EBOOK_READER_ORIGIN"] = _valid_https_origin(
        os.environ.get("EBOOK_READER_ORIGIN") or "https://127.0.0.1:%d" % orders_port,
        "EBOOK_READER_ORIGIN")
    proxies = {p.strip() for p in
               os.environ.get("EBOOK_TRUSTED_PROXIES", "").split(",") if p.strip()}
    proxies.add("127.0.0.1")
    os.environ["EBOOK_TRUSTED_PROXIES"] = ",".join(sorted(proxies))
    for env_key, filename, label in (
            ("ADMIN_TOTP_KEY_FILE", "totp.key", "TOTP 加密钥"),
            ("EBOOK_V2_KEY", "v2.key", "在线激活密钥"),
            ("EBOOK_CONTENT_KEY", "content.key", "在线内容密钥")):
        path = os.environ.get(env_key) or os.path.join(secrets_dir, filename)
        os.environ[env_key] = os.path.abspath(path)
        _ensure_key_file(os.environ[env_key], label)
    with open(os.environ["EBOOK_V2_KEY"], "rb") as f:
        v2 = f.read()
    with open(os.environ["EBOOK_CONTENT_KEY"], "rb") as f:
        content = f.read()
    if v2 == content:
        raise SystemExit("[中止] 在线激活与内容密钥不能相同，请移走其一后重启重新生成。")
    cert = os.environ.get("EBOOK_TLS_CERT") or os.path.join(secrets_dir, "tls.crt")
    key = os.environ.get("EBOOK_TLS_KEY") or os.path.join(secrets_dir, "tls.key")
    cert, key = os.path.abspath(cert), os.path.abspath(key)
    if os.path.exists(cert) != os.path.exists(key):
        raise SystemExit("[中止] TLS 证书与私钥须成对存在：%s / %s" % (cert, key))
    if not os.path.exists(cert):
        sys.path.insert(0, os.path.join(HERE, "converters"))
        try:
            import admin_security as sec
        except ImportError as exc:
            raise SystemExit("[中止] 生成自签证书需要 cryptography："
                             "pip install -r requirements.txt（%s）" % exc)
        sans = {"localhost", "127.0.0.1"}
        for origin in (os.environ["ADMIN_ORIGIN"], os.environ["EBOOK_READER_ORIGIN"]):
            sans.add(urlparse(origin).hostname)
        ok, msg = sec.generate_self_signed_cert(
            cert, key, common_name="localhost", san=sorted(sans))
        if not ok:
            raise SystemExit("[中止] %s" % msg)
        _chmod_private(key, 0o600)
        print("[初始化] 已生成自签 TLS 证书：%s" % cert)
        print("         浏览器首次打开会警告「不安全」，本地自用点继续即可；")
        print("         正式域名请换真证书（EBOOK_TLS_CERT/EBOOK_TLS_KEY）。")
    os.environ["EBOOK_TLS_CERT"], os.environ["EBOOK_TLS_KEY"] = cert, key
    return cert, key


def ensure_totp_enrolled(reset=False):
    """后台登录强制 TOTP：首启自动绑定，密钥只落 0600 文件供用户录入。

    必须在后台进程起来（建好 admin_2fa 表）之后调用。已绑定则不动；
    --reset-2fa 时作废旧绑定重新生成（仅本机 shell 能执行）。
    """
    settings_db = os.environ["EBOOK_SETTINGS_DB"]
    enroll_file = os.path.join(data_dir(), "secrets", "totp-enroll.txt")
    conn = sqlite3.connect(settings_db, timeout=10)
    try:
        row = conn.execute("SELECT enabled FROM admin_2fa WHERE id=1").fetchone()
        if row and row[0] and not reset:
            if os.path.exists(enroll_file):
                print("[提醒] TOTP 已绑定；确认验证器能出码后请删除绑定文件：%s"
                      % enroll_file)
            return False
        sys.path.insert(0, os.path.join(HERE, "converters"))
        import admin_security as sec
        from cryptography.fernet import Fernet
        with open(os.environ["ADMIN_TOTP_KEY_FILE"], "rb") as f:
            cipher = Fernet(base64.urlsafe_b64encode(f.read()))
        secret = sec.generate_totp_secret()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with conn:
            conn.execute("DELETE FROM admin_2fa WHERE id=1")
            conn.execute(
                "INSERT INTO admin_2fa (id, secret, enabled, recovery,"
                " created_at, confirmed_at) VALUES (1, ?, 1, '', ?, ?)",
                ("v2:" + cipher.encrypt(secret.encode()).decode(), now, now))
            conn.execute("INSERT OR IGNORE INTO admin_otp VALUES (1, -1)")
            conn.execute("UPDATE admin_otp SET last_step=-1 WHERE id=1")
            conn.execute(
                "INSERT INTO audit_log (action, details, actor, ip, created_at)"
                " VALUES ('enroll_2fa', '{}', 'start.py', '127.0.0.1', ?)", (now,))
    finally:
        conn.close()
    uri = sec.totp_provisioning_uri(secret, "admin")
    fd = os.open(enroll_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (
            "ebook-studio 后台 TOTP 绑定（首次登录前完成，完成后删除本文件）\n"
            "验证器 App 添加方式：手动输入密钥，或粘贴 otpauth 链接生成二维码\n"
            "密钥：%s\n链接：%s\n"
            "登录 = .env 里的 ADMIN_PASSWORD + 验证器 6 位码。\n"
            "丢了绑定：在本机跑 python start.py --reset-2fa 重新绑定。\n"
            % (secret, uri)).encode("utf-8"))
    finally:
        os.close(fd)
    _chmod_private(enroll_file, 0o600)
    print("[初始化] 已完成 TOTP 首次绑定，绑定密钥在：%s" % enroll_file)
    print("         用验证器 App 添加后删除该文件；登录需密码 + 6 位码。")
    return True


# ---------- TLS 反代（公开端口 -> 回环后端） ----------

_HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate",
                "proxy-authorization", "te", "trailer", "transfer-encoding",
                "upgrade", "host", "content-length",
                "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host",
                "x-real-ip"}


def make_proxy_handler(backend_port, origin_netloc):
    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "EbookStudioProxy/1.0"
        sys_version = ""

        def log_message(self, fmt, *args):
            pass

        def _forward(self):
            peer = self.client_address[0]
            length = self.headers.get("Content-Length")
            if self.headers.get("Transfer-Encoding"):
                return self._fail(411, "chunked 请求不支持，请用 Content-Length")
            body = b""
            if length is not None:
                if not length.isdecimal() or int(length) > 64 * 1024 * 1024:
                    return self._fail(413, "请求体过大")
                body = self.rfile.read(int(length))
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in _HOP_HEADERS}
            headers["Host"] = origin_netloc
            headers["X-Forwarded-Proto"] = "https"
            headers["X-Forwarded-For"] = peer
            headers["X-Real-IP"] = peer
            if self.headers.get("Host"):
                headers["X-Forwarded-Host"] = self.headers["Host"]
            if body or length is not None:
                headers["Content-Length"] = str(len(body))
            conn = http.client.HTTPConnection("127.0.0.1", backend_port, timeout=60)
            try:
                conn.request(self.command, self.path, body=body or None,
                             headers=headers)
                resp = conn.getresponse()
                payload = resp.read()
            except (OSError, http.client.HTTPException):
                return self._fail(502, "后端服务未就绪，请稍后重试")
            finally:
                conn.close()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in _HOP_HEADERS:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD" and payload:
                self.wfile.write(payload)

        def _fail(self, status, message):
            body = ('{"ok": false, "error": "%s"}' % message).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = _forward
        do_POST = _forward
        do_HEAD = _forward
        do_PUT = _forward
        do_DELETE = _forward
        do_PATCH = _forward
        do_OPTIONS = _forward

    return ProxyHandler


def start_proxy(bind_host, public_port, backend_port, origin, cert, key):
    server = ThreadingHTTPServer(
        (bind_host, public_port),
        make_proxy_handler(backend_port, urlparse(origin).netloc))
    server.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True,
                              name="tls-proxy-%d" % public_port)
    thread.start()
    return server


# ---------- 进程管理 ----------

def port_open(port, host="127.0.0.1"):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def wait_https_health(public_port, origin, path, timeout=25):
    """经反代走完整 HTTPS 链路探活（Host 用 origin，证书自签不验）。"""
    ctx = ssl._create_unverified_context()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            conn = http.client.HTTPSConnection(
                "127.0.0.1", public_port, timeout=3, context=ctx)
            conn.request("GET", path,
                         headers={"Host": urlparse(origin).netloc})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 200:
                return True
        except (OSError, ssl.SSLError, http.client.HTTPException):
            pass
        time.sleep(0.35)
    return False


def run_doctor():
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
    ap.add_argument("--init-only", action="store_true",
                    help="只初始化配置/密钥/证书，不启动服务")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--dev", action="store_true",
                    help="本地 dev 模式（默认即是：反代仅绑 127.0.0.1，自签证书）")
    ap.add_argument("--host", default="127.0.0.1",
                    help="反代监听地址。默认 127.0.0.1 仅本机；容器/LAN 用 0.0.0.0"
                         "（后端始终只绑回环）")
    ap.add_argument("--reset-2fa", action="store_true",
                    help="作废旧 TOTP 绑定并重新生成（仅本机执行）")
    ap.add_argument("--skip-doctor", action="store_true", help="跳过体检（不推荐）")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    if args.dev and args.host != "127.0.0.1":
        print("[中止] --dev 只允许本机监听，不要与 --host 0.0.0.0 同用。")
        return 1
    print("=" * 60)
    print("ebook-studio 启动中")
    print("=" * 60)
    created = ensure_env()
    if created:
        print("[初始化] 已生成密钥（请妥善保存 %s，不要发给别人）：" % ENV_FILE)
        for key, desc in created:
            print("         %-22s %s" % (key, desc))
    else:
        print("[初始化] 配置已存在：%s" % ENV_FILE)
    ensure_dirs_and_books()
    admin_port = int(os.environ["EBOOK_ADMIN_PORT"])
    orders_port = int(os.environ["EBOOK_ORDERS_PORT"])
    cert, key = ensure_runtime(admin_port, orders_port)
    if not args.skip_doctor:
        if not run_doctor():
            print("\n[中止] 体检有必须先修的问题，见上方 ✗ 项。")
            print("       最常见的两个：① 没装依赖 → pip install -r requirements.txt")
            print("                     ② 端口被占 → 关掉旧进程再启动")
            return 1
    if args.init_only:
        print("\n[完成] 初始化完毕（密钥/证书/Origin 已接线），未启动服务。")
        print("       TOTP 绑定在首次正式启动时自动完成。")
        return 0
    for name, port in (("后台", admin_port), ("订单", orders_port)):
        if port_open(port):
            print("\n[中止] %s端口 %d 已被占用。" % (name, port))
            print("       先关掉占用它的进程，或改 .env 里的端口号。")
            return 1
    if args.host == "0.0.0.0":
        print("\n[提醒] 反代监听 0.0.0.0：同网段可达后台/订单入口（均有 TLS，"
              "后台另有密码+TOTP）。")
        print("       公网部署请在前面套 Caddy/nginx 真证书，并用防火墙限制后台端口。")
    admin_backend = free_port()
    orders_backend = free_port()
    procs, proxies = [], []
    try:
        procs.append(spawn(
            [PY, "-X", "utf8", os.path.join(HERE, "converters", "admin_console.py"),
             "--host", "127.0.0.1", "--port", str(admin_backend),
             "--aff-db", os.environ["EBOOK_AFF_DB"],
             "--orders-db", os.environ["EBOOK_ORDERS_DB"],
             "--settings-db", os.environ["EBOOK_SETTINGS_DB"],
             "--backup-dir", os.environ["EBOOK_BACKUP_DIR"]],
            "后台管理（回环后端）"))
        procs.append(spawn(
            [PY, "-X", "utf8", os.path.join(HERE, "converters", "ebook_orders.py"),
             "--db", os.environ["EBOOK_ORDERS_DB"], "serve",
             "--host", "127.0.0.1", "--port", str(orders_backend)],
            "订单服务（回环后端）"))
        proxies.append(start_proxy(args.host, admin_port, admin_backend,
                                   os.environ["ADMIN_ORIGIN"], cert, key))
        proxies.append(start_proxy(args.host, orders_port, orders_backend,
                                   os.environ["EBOOK_READER_ORIGIN"], cert, key))
        ok_admin = wait_https_health(admin_port, os.environ["ADMIN_ORIGIN"],
                                     "/api/health")
        ok_orders = wait_https_health(orders_port,
                                      os.environ["EBOOK_READER_ORIGIN"], "/health")
        if ok_admin:
            ensure_totp_enrolled(reset=args.reset_2fa)
        print()
        if ok_admin:
            print("[就绪] 后台管理  %s" % os.environ["ADMIN_ORIGIN"])
            print("       登录密码见 %s 里的 ADMIN_PASSWORD，另需验证器 6 位码" % ENV_FILE)
        else:
            print("[失败] 后台 25 秒内没起来，看上面的报错。")
        if ok_orders:
            print("[就绪] 购买页面  %s/buy?book=书名&ref=分销码"
                  % os.environ["EBOOK_READER_ORIGIN"])
        else:
            print("[失败] 订单服务 25 秒内没起来，看上面的报错。")
        if not (ok_admin and ok_orders):
            return 1
        if not args.no_browser and args.host == "127.0.0.1":
            try:
                webbrowser.open(os.environ["ADMIN_ORIGIN"])
            except Exception:
                pass
        print("\n按 Ctrl+C 停止全部服务。")
        while True:
            time.sleep(1)
            for p in procs:
                if p.poll() is not None:
                    print("\n[退出] 有服务已停止（退出码 %s），一并关掉其他服务。"
                          % p.returncode)
                    return 1
    except KeyboardInterrupt:
        print("\n[停止] 正在关闭服务……")
        return 0
    finally:
        for server in proxies:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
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
