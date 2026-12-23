# -*- coding: utf-8 -*-
"""commercialize.py — 商业化包装（出书工作室 ④）

把 md2ebook 生成的单文件 HTML 电子书包一层商业化外壳：
  1. 激活码锁书：打开需输入激活码，连续输错 5 次后锁定。
  2. 章节解锁：按正文中 h1/h2 出现的序号锁定指定章节。
  3. 阅读统计：可选上报阅读事件到 webhook，包含买家标识和签名。
  4. 离线自检：验证激活码、章节码、签名和 HTML 注入逻辑。

用法:
  python commercialize.py <电子书.html> --buyer 买家ID --book 书名 \
      [--secret 密钥] [--lock-chapters 2,3] \
      [--webhook https://...] [--out 商业版.html]

  python commercialize.py --selftest

说明:
  - 激活码、章节码和统计签名均在打包阶段生成，签名密钥不写入 HTML。
  - 章节序号从 1 开始，h1/h2 按正文中的实际出现顺序统一编号。
  - 每个受保护章节使用独立解锁码，打包完成后在终端打印。
  - 阅读时长 dur 的单位为毫秒，activeDur 为页面可见的累计时长。
  - 单文件离线 HTML 无法提供服务端级别的鉴权和防篡改能力。
    本地尝试次数限制、章节遮罩仅用于提高普通盗用门槛。
  - 统计签名用于校验买家与书名的绑定关系，不代表事件本身不可伪造。
  - 启用统计时，应事先向读者说明统计内容和数据用途。
  - 正式出书时请通过 --secret 指定自己的独立密钥。
"""

import argparse
import base64
import hashlib
import hmac
import html as html_lib
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
from urllib.parse import urlsplit


# 安全：不再内置可用默认密钥。
# 旧版这里是一个硬编码字符串，任何人都能据此算出任意买家×书名的激活码。
# 现在默认值是哨兵，CLI 检测到就拒绝运行，必须显式传 --secret 或设 EBOOK_ACT_SECRET。
DEFAULT_SECRET = "__UNSET__"
MAX_ATTEMPTS = 5
HEARTBEAT_MS = 30000

BODY_RE = re.compile(
    r"""<body\b(?:[^>"']|"[^"]*"|'[^']*')*>""",
    re.IGNORECASE,
)


def make_activation(buyer, book, secret):
    """激活码 = hmac_sha256(secret, buyer|book) 前 12 位。

    保持原有算法不变，兼容已经发放的激活码。
    """
    msg = f"{buyer}|{book}".encode("utf-8")
    return hmac.new(
        secret.encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()[:12].upper()


def make_chapter_code(buyer, book, chapter, secret):
    """为买家、书名和章节生成独立的 12 位章节解锁码。"""
    msg = json.dumps(
        ["chapter-v1", buyer, book, int(chapter)],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    return hmac.new(
        secret.encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()[:12].upper()


def make_stat_signature(buyer, book, secret):
    """生成统计身份签名，与激活码、章节码使用不同的签名消息。

    webhook 接收端可使用相同规则重新计算签名，并通过
    hmac.compare_digest 校验 buyer、book 与 sig 的绑定关系。

    签名不包含动态事件字段，因为离线 HTML 不应持有签名密钥。
    """
    msg = json.dumps(
        ["stat-v1", buyer, book],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    return hmac.new(
        secret.encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()


def js_literal(value):
    """生成可以安全放入内联 <script> 的 JSON 字面量。

    json.dumps 负责处理中文、引号、换行、反斜杠等特殊字符。
    额外转义 HTML 敏感字符，防止 </script> 提前结束脚本。
    """
    return (
        json.dumps(
            value,
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def resolve_lock_targets(html, chapter_numbers=None, titles=None):
    """把「章号」或「章节标题」统一解析成 DATA 里的真实章号（gi）。

    为什么需要这层：`--lock-chapters 2` 的「2」是 DATA 里的第 2 条记录，
    而 md2ebook 把 `#` 和 `##` 都当章节，所以第 2 条往往是一个 `## 小节`，
    不是用户以为的「第二章」。实测锁「第二章」实际锁掉了「1.1 成本结构」，
    付费章正文照旧明文可读 —— 这种错最危险，因为界面看着「已锁定」。

    `--lock-titles` 按名字匹配才是用户能理解的语义。
    """
    data = _extract_data(html)
    if data is None:
        if _is_encrypted_book(html):
            raise ValueError(
                "这本是 --encrypt 全本加密书，整本正文都在密文里，"
                "不能再做章节锁。章节锁只对明文书有意义。"
            )
        raise ValueError("未找到 DATA 数据块，无法解析章节（不是 md2ebook 产出的书？）")

    chapters = data.get("chapters") or []
    if not chapters:
        raise ValueError("这本书没有任何章节")

    # 建立 gi → 章节 的映射（gi 缺失时按数组下标）
    by_number = {}
    for idx, ch in enumerate(chapters, start=1):
        by_number[int(ch.get("gi") or idx)] = ch

    result = []

    for number in (chapter_numbers or []):
        number = int(number)
        if number not in by_number:
            raise ValueError(
                f"第 {number} 章不存在（本书共 {len(chapters)} 章）。"
                f"现有章号: {sorted(by_number)}"
            )
        result.append(number)

    for wanted in (titles or []):
        wanted = (wanted or "").strip()
        if not wanted:
            continue
        # 先精确匹配，再包含匹配（用户常只写「第二章 用 AI 搭团队」的前半段）
        hit = [
            int(ch.get("gi") or i)
            for i, ch in enumerate(chapters, start=1)
            if (ch.get("name") or "").strip() == wanted
        ]
        if not hit:
            hit = [
                int(ch.get("gi") or i)
                for i, ch in enumerate(chapters, start=1)
                if wanted in (ch.get("name") or "")
            ]
        if not hit:
            names = [ch.get("name") or "" for ch in chapters]
            raise ValueError(
                f"找不到章节「{wanted}」。本书章节：\n  "
                + "\n  ".join(f"{n}. {nm}" for n, nm in zip(sorted(by_number), names))
            )
        result.extend(hit)

    # 去重保序
    seen = set()
    out = []
    for n in result:
        if n not in seen:
            seen.add(n)
            out.append(n)

    if not out:
        raise ValueError("没有指定要锁定的章节（用 --lock-chapters 或 --lock-titles）")

    return out


def list_chapters(html):
    """列出书的真实章节，供卖家确认要锁哪几章。"""
    data = _extract_data(html)
    if data is None:
        return []
    return [
        (
            int(ch.get("gi") or i),
            (ch.get("name") or "").strip(),
            len((ch.get("notes") or [{}])[0].get("content") or ""),
        )
        for i, ch in enumerate(data.get("chapters") or [], start=1)
    ]


def parse_lock_chapters(value):
    """解析逗号分隔的章节号，去重并按升序排列。"""
    if not value or not value.strip():
        return []

    chapters = set()

    for item in value.split(","):
        item = item.strip()

        if not item:
            continue

        if not re.fullmatch(r"[0-9]+", item):
            raise ValueError(
                f"无效的章节号: {item!r}，请使用正整数，例如 2,3,5"
            )

        chapter = int(item)

        if chapter < 1:
            raise ValueError("章节号必须从 1 开始")

        if chapter > 9007199254740991:
            raise ValueError(f"章节号过大: {item}")

        chapters.add(chapter)

    return sorted(chapters)


def is_public_ip(address):
    """判断 IP 是否为可公开路由的单播地址。"""
    ip = ipaddress.ip_address(address)

    # IPv4 映射的 IPv6 地址按实际 IPv4 地址检查。
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped

    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
        and not getattr(ip, "is_site_local", False)
    )


def is_fake_ip(address):
    """判断是否为本机 DNS 代理的 fake-ip 地址（198.18.0.0/15 保留段）。

    这类地址不是真实公网 IP，而是 Clash/sing-box 等 DNS 代理分配占位符。
    在此环境下按解析结果做公网校验必然误判，只能跳过。
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address):
        return False
    return ip in ipaddress.ip_network("198.18.0.0/15")


def validate_webhook(webhook, resolve_dns=True):
    """校验 webhook 地址，仅允许 HTTP(S) 公网地址。

    打包时同时检查域名解析结果，拒绝回环、内网、链路本地等地址。
    离线自检时可关闭 DNS 查询，只验证地址格式和字面 IP。

    注意：打包阶段的 DNS 检查不能保证域名未来始终指向公网。
    """
    if not webhook:
        return ""

    if webhook != webhook.strip():
        raise ValueError("webhook 地址首尾不能包含空白字符")

    if re.search(r"[\x00-\x20\x7f]", webhook):
        raise ValueError("webhook 地址不能包含空白字符或控制字符")

    if "\\" in webhook:
        raise ValueError("webhook 地址不能包含反斜杠")

    if not re.match(r"^https?://", webhook, re.IGNORECASE):
        raise ValueError("webhook 必须以 http:// 或 https:// 开头")

    try:
        parsed = urlsplit(webhook)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"webhook 地址格式错误: {exc}") from exc

    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("webhook 仅支持 HTTP 或 HTTPS")

    if not parsed.netloc or not host:
        raise ValueError("webhook 缺少有效的主机名")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("webhook 地址不能包含用户名或密码")

    if parsed.fragment or "#" in webhook:
        raise ValueError("webhook 地址不能包含 URL 片段")

    if port is not None and not 1 <= port <= 65535:
        raise ValueError("webhook 端口必须在 1 到 65535 之间")

    if "%" in host:
        raise ValueError("webhook 主机名不能包含百分号或 IPv6 区域标识")

    host = host.rstrip(".").lower()

    if not host:
        raise ValueError("webhook 主机名不能为空")

    # 优先检查标准 IPv4 / IPv6 字面地址。
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        # 测试放行：本地接收端联调时用 EBOOK_ALLOW_LOCAL_WEBHOOK=1（生产不设此变量）
        if not is_public_ip(ip) and not os.environ.get("EBOOK_ALLOW_LOCAL_WEBHOOK"):
            raise ValueError(f"webhook 不允许使用非公网 IP: {host}")
        return webhook

    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("webhook 域名格式错误") from exc

    blocked_suffixes = (
        ".localhost",
        ".local",
        ".localdomain",
        ".internal",
        ".intranet",
        ".lan",
        ".home",
        ".home.arpa",
        ".invalid",
    )

    if (
        ascii_host == "localhost"
        or ascii_host.endswith(blocked_suffixes)
        or "." not in ascii_host
    ):
        raise ValueError(f"webhook 不允许使用本地域名: {host}")

    if len(ascii_host) > 253:
        raise ValueError("webhook 域名过长")

    for label in ascii_host.split("."):
        if not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
            label,
        ):
            raise ValueError(f"webhook 域名格式错误: {host}")

    # 拒绝浏览器可能解释为非常规数字 IP 的主机名。
    last_label = ascii_host.rsplit(".", 1)[-1]
    if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", last_label):
        raise ValueError(f"webhook 不允许使用非常规数字地址: {host}")

    if resolve_dns:
        target_port = port or (443 if parsed.scheme.lower() == "https" else 80)

        try:
            results = socket.getaddrinfo(
                ascii_host,
                target_port,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise ValueError(
                f"webhook 域名解析失败: {host} ({exc})"
            ) from exc

        addresses = {
            result[4][0]
            for result in results
            if result[0] in (socket.AF_INET, socket.AF_INET6)
        }

        if not addresses:
            raise ValueError(f"webhook 域名没有可用的 IP 地址: {host}")

        for address in addresses:
            if not is_public_ip(address):
                # 2026-12-20 hermes99 修：本机 DNS 走 fake-ip（所有域名解析到 198.18.0.0/15），
                # 此时解析结果不代表真实公网地址，不能据此拒绝——否则任何 webhook 都用不了。
                # 判据：解析结果落在 fake-ip 保留段时，只拦字面内网/环回，其余放行。
                if is_fake_ip(address):
                    continue
                raise ValueError(
                    f"webhook 域名解析到非公网 IP: {host} -> {address}"
                )

    return webhook


def make_storage_id(activation, book, buyer):
    """生成稳定的本地存储命名空间，避免不同书籍共用状态。"""
    msg = json.dumps(
        [activation.lower(), book, buyer],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    return hashlib.sha256(msg).hexdigest()[:24]


def make_stat_js():
    """生成阅读统计脚本。

    - 所有事件统一通过 reportStat 构建 payload。
    - 页面隐藏时停止心跳，恢复可见时立即补发。
    - 使用单次定时器和时间戳去重，避免多个定时器重复运行。
    - pagehide 时优先使用 sendBeacon，失败后回退到 keepalive。
    - 兼容浏览器前进/后退缓存恢复。
    """
    return r"""
// ---------- 阅读统计 ----------
var __openTs = Date.now();
var __activeSince = document.visibilityState === 'visible'
    ? __openTs
    : null;
var __activeTotal = 0;
var __heartbeatTimer = null;
var __lastHeartbeatTs = null;
var __closed = false;
var __wasVisible = document.visibilityState === 'visible';
var __sessionId = makeSessionId();
var __ref = '';

// 2026-12-20 hermes99 加：读取分销归因参数（v2，按 6.3 审计修 5 个 bug）。
// 优先级：URL 上的 ?ref= > sessionStorage 里记下的（应对页面内跳转丢 query）。
// 用 sessionStorage 而非 localStorage：同一人换本书应重新算归因。
// 存储 key 带书标识，否则同一浏览器里看第二本书会继承第一本的推荐人。
function readRef(bookKey) {
    var KEY = '__ebook_ref__' + String(bookKey || '').slice(0, 40);
    var fromUrl = '';

    try {
        var q = (location.search || '').replace(/^\?/, '');
        if (q) {
            var pairs = q.split('&');
            for (var i = 0; i < pairs.length; i++) {
                // 按首个 '=' 拆分，值里的 '=' 要保留（base64 类 ref 常见）
                var raw = pairs[i];
                var eq = raw.indexOf('=');
                var k = eq < 0 ? raw : raw.slice(0, eq);
                var v = eq < 0 ? '' : raw.slice(eq + 1);

                // 单个参数解码失败不能拖垮整个循环（坏的可能是别的参数）
                try {
                    if (decodeURIComponent(k) !== 'ref') {
                        continue;
                    }
                    v = decodeURIComponent(v.replace(/\+/g, ' '));
                } catch (e) {
                    continue;
                }

                // 重复 ref 取第一个非空值
                if (v) {
                    fromUrl = v;
                    break;
                }
            }
        }
    } catch (e) {}

    // 白名单过滤：只留字母数字和 _-.@ 与中文。
    // 必须放行中文——推荐人 ID 可能是中文昵称，全清掉等于归因失效。
    // 过滤而非整体拒绝：避免一个脏字符就丢掉整条归因。
    if (fromUrl) {
        fromUrl = String(fromUrl).replace(/[^0-9A-Za-z_\-.@\u4e00-\u9fa5]/g, '').slice(0, 64);
    }

    if (fromUrl) {
        try {
            window.sessionStorage.setItem(KEY, fromUrl);
        } catch (e) {}
        return fromUrl;
    }

    try {
        return window.sessionStorage.getItem(KEY) || '';
    } catch (e) {
        return '';
    }
}

function makeSessionId() {
    try {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
            return window.crypto.randomUUID();
        }
    } catch (e) {}

    return Date.now().toString(36) + '-' +
        Math.random().toString(36).slice(2) + '-' +
        Math.random().toString(36).slice(2);
}

function elapsedSince(start, now) {
    if (typeof start !== 'number' || !Number.isFinite(start)) {
        return 0;
    }

    return Math.max(0, now - start);
}

function activeDuration(now) {
    var total = __activeTotal;

    if (__activeSince !== null) {
        total += elapsedSince(__activeSince, now);
    }

    return Math.max(0, Math.round(total));
}

function pauseActive(now) {
    if (__activeSince !== null) {
        __activeTotal += elapsedSince(__activeSince, now);
        __activeSince = null;
    }
}

function resumeActive(now) {
    if (__activeSince === null) {
        __activeSince = now;
    }
}

function reportStat(ev, useBeacon) {
    if (!__WEBHOOK) {
        return;
    }

    try {
        var now = Date.now();

        // 身份字段统一在这里写入，不能被事件自带字段覆盖。
        var payload = Object.assign({}, ev, {
            book: __BOOK,
            buyer: __BUYER,
            sig: __SIG,
            ts: now,
            sessionId: __sessionId,
            page: location.protocol === 'file:'
                ? location.pathname.split('/').pop()
                : location.pathname,
            visible: document.visibilityState,
            dur: elapsedSince(__openTs, now),
            activeDur: activeDuration(now)
        });

        // 2026-12-20 hermes99 加：分销渠道归因。
        // ref 记录"这本书是谁分享出去的"，取 URL 上的 ?ref= 值。
        // 首次上报时固化，之后沿用，避免页面内跳转丢 query 后归因归零。
        try {
            if (!__ref) {
                __ref = readRef(__BOOK);
            }
        } catch (e) {}
        if (__ref) {
            payload.ref = __ref;
        }

        var body = JSON.stringify(payload);

        // 使用 text/plain 发送 JSON，减少跨域预检对离线 HTML 的影响。
        // webhook 接收端应将请求体按 UTF-8 JSON 解析。
        if (useBeacon && typeof navigator.sendBeacon === 'function') {
            try {
                var blob = new Blob([body], {
                    type: 'text/plain;charset=UTF-8'
                });

                if (navigator.sendBeacon(__WEBHOOK, blob)) {
                    return;
                }
            } catch (e) {}
        }

        if (typeof window.fetch === 'function') {
            window.fetch(__WEBHOOK, {
                method: 'POST',
                // 2026-12-20 hermes99 修：no-cors 必须配 redirect:'follow'，
                // 否则 Chromium 直接拒绝请求（实测报错：
                // "Request mode is no-cors but the redirect mode is not follow"）。
                mode: 'no-cors',
                credentials: 'omit',
                redirect: 'follow',
                referrerPolicy: 'no-referrer',
                headers: {
                    'Content-Type': 'text/plain;charset=UTF-8'
                },
                body: body,
                keepalive: !!useBeacon
            }).catch(function() {
                // 统计失败不能影响离线阅读。
            });
        }
    } catch (e) {
        // 浏览器禁用网络、离线或拒绝请求时静默降级。
    }
}

function stopHeartbeat() {
    if (__heartbeatTimer !== null) {
        window.clearTimeout(__heartbeatTimer);
        __heartbeatTimer = null;
    }
}

function sendHeartbeat(reason) {
    if (__closed || document.visibilityState !== 'visible') {
        return;
    }

    var now = Date.now();

    // 定时回调和可见性回调可能在极短时间内连续触发。
    // 同一活动时刻只上报一次，避免重复计数。
    if (
        __lastHeartbeatTs !== null &&
        now >= __lastHeartbeatTs &&
        now - __lastHeartbeatTs < 1000
    ) {
        return;
    }

    __lastHeartbeatTs = now;

    reportStat({
        type: 'heartbeat',
        reason: reason,
        activityId: __sessionId + '-' + String(now)
    });
}

function scheduleHeartbeat() {
    stopHeartbeat();

    if (__closed || document.visibilityState !== 'visible') {
        return;
    }

    __heartbeatTimer = window.setTimeout(function() {
        __heartbeatTimer = null;

        if (__closed || document.visibilityState !== 'visible') {
            return;
        }

        sendHeartbeat('timer');
        scheduleHeartbeat();
    }, __HEARTBEAT_MS);
}

function handleVisibilityChange() {
    if (__closed) {
        return;
    }

    var now = Date.now();
    var visible = document.visibilityState === 'visible';

    // 忽略重复的可见性通知。
    if (visible === __wasVisible) {
        return;
    }

    __wasVisible = visible;

    if (!visible) {
        pauseActive(now);
        stopHeartbeat();
        return;
    }

    resumeActive(now);
    sendHeartbeat('resume');

    // 恢复后重新计时，避免旧定时器立即产生重复心跳。
    scheduleHeartbeat();
}

function closeSession() {
    if (__closed) {
        return;
    }

    __closed = true;
    stopHeartbeat();

    var now = Date.now();
    pauseActive(now);

    // dur 和 activeDur 统一由 reportStat 计算。
    // 这里不使用 Date.now() - window.__openTs || 0。
    reportStat({
        type: 'close'
    }, true);
}

function restoreSession(ev) {
    // 从浏览器前进/后退缓存恢复时建立新的阅读会话。
    if (!ev.persisted || !__closed) {
        return;
    }

    __closed = false;
    __sessionId = makeSessionId();
    __openTs = Date.now();
    __activeTotal = 0;
    __lastHeartbeatTs = null;
    __wasVisible = document.visibilityState === 'visible';
    __activeSince = __wasVisible ? __openTs : null;

    reportStat({
        type: 'open',
        restored: true
    });

    scheduleHeartbeat();
}

document.addEventListener('visibilitychange', handleVisibilityChange);
window.addEventListener('pagehide', closeSession);
window.addEventListener('pageshow', restoreSession);

// pagehide 比 beforeunload 更适合离开页面时发送统计。
// 对不支持 pagehide 的旧浏览器保留兼容处理。
if (!('onpagehide' in window)) {
    window.addEventListener('beforeunload', closeSession);
}

reportStat({
    type: 'open',
    restored: false
});

scheduleHeartbeat();
"""


GATE_TEMPLATE = r"""
<!-- 电子书商业化包装：激活门、章节解锁、阅读统计 -->
<style id="__commercialStyle">
html.__ebook-gated {
    overflow: hidden !important;
}

html.__ebook-gated body > *:not(#__gate):not(script):not(style) {
    visibility: hidden !important;
    pointer-events: none !important;
}

html.__ebook-gated body > *:not(#__gate) * {
    visibility: hidden !important;
    pointer-events: none !important;
}

#__gate {
    position: fixed !important;
    inset: 0 !important;
    z-index: 2147483647 !important;
    background: #1a1a1a !important;
    color: #fff !important;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 20px;
    box-sizing: border-box;
    overflow: auto;
    visibility: visible !important;
    pointer-events: auto !important;
    font-family: system-ui, -apple-system, "Microsoft YaHei", sans-serif;
}

#__gate[hidden] {
    display: none !important;
}

#__gate .__ebook-gate-card {
    width: 100%;
    max-width: 420px;
    padding: 30px 24px;
    text-align: center;
    box-sizing: border-box;
    background: #242424;
    border: 1px solid #393939;
    border-radius: 18px;
    box-shadow: 0 12px 48px rgba(0, 0, 0, .3);
}

#__gate .__ebook-gate-title {
    color: #fff !important;
    line-height: 1.5;
    margin: 0 0 8px;
    font-size: 1.35em;
    font-weight: 700;
    overflow-wrap: anywhere;
}

#__gate .__ebook-gate-desc {
    color: #aaa !important;
    margin: 10px 0 20px;
    font-size: .9em;
}

#__gate .__ebook-stat-notice {
    margin: 18px 0 0;
    color: #aaa !important;
    font-size: .78em;
    line-height: 1.6;
}

#__gate input,
.__ebook-chapter-mask input {
    display: block;
    width: 100%;
    max-width: 320px;
    margin: 0 auto;
    padding: 12px;
    background: #fff;
    color: #1a1a1a;
    border: 1px solid #ccc;
    border-radius: 8px;
    text-align: center;
    font-family: inherit;
    font-size: 16px;
    line-height: 1.4;
    letter-spacing: 2px;
    box-sizing: border-box;
}

#__gate button,
.__ebook-chapter-mask button {
    display: inline-block;
    margin: 14px auto 0;
    padding: 12px 36px;
    background: #e8b64c;
    color: #1a1a1a;
    border: none;
    border-radius: 8px;
    font-family: inherit;
    font-size: 16px;
    line-height: 1.4;
    cursor: pointer;
}

#__gate button:disabled,
#__gate input:disabled,
.__ebook-chapter-mask button:disabled,
.__ebook-chapter-mask input:disabled {
    opacity: .55;
    cursor: not-allowed;
}

#__gateMsg,
.__ebook-chapter-msg {
    min-height: 1.5em;
    margin: 12px 0 0;
    color: #ef7777 !important;
    font-size: .85em;
    line-height: 1.5;
}

.__ebook-chapter-mask {
    position: relative;
    display: block;
    margin: 20px auto 32px;
    padding: 28px 20px;
    box-sizing: border-box;
    text-align: center;
    border: 1px solid #d9b76b;
    border-radius: 12px;
    background: #faf5e9;
    color: #493d27;
    font-family: system-ui, -apple-system, "Microsoft YaHei", sans-serif;
    break-inside: avoid;
}

.__ebook-chapter-mask[hidden] {
    display: none !important;
}

.__ebook-chapter-mask .__ebook-chapter-title {
    margin: 0 0 8px;
    font-size: 1.12em;
    font-weight: 700;
    color: #493d27 !important;
}

.__ebook-chapter-mask .__ebook-chapter-desc {
    margin: 0 0 16px;
    font-size: .9em;
    line-height: 1.6;
    color: #75613e !important;
}

.__ebook-chapter-mask .__ebook-chapter-msg {
    color: #b53737 !important;
}

/* 仅隐藏尚未解锁的章节内容，保留原始 DOM 和事件绑定。 */
[data-ebook-chapter-locked] {
    display: none !important;
}

@media print {
    html.__ebook-gated body > *:not(#__gate) {
        display: none !important;
    }

    [data-ebook-chapter-locked] {
        display: none !important;
    }
}
</style>

<div id="__gate"
     role="dialog"
     aria-modal="true"
     aria-labelledby="__gateTitle">
    <div class="__ebook-gate-card">
        <div id="__gateTitle" class="__ebook-gate-title">
            🔒 @@BOOK_HTML@@
        </div>
        <p class="__ebook-gate-desc">请输入激活码以解锁本书</p>
        <form id="__gateForm" novalidate>
            <input id="__act"
                   type="text"
                   placeholder="激活码"
                   aria-label="激活码"
                   autocomplete="off"
                   autocapitalize="characters"
                   spellcheck="false"
                   maxlength="64">
            <button id="__actBtn" type="submit">解锁</button>
        </form>
        <p id="__gateMsg" role="status" aria-live="polite"></p>
        @@STAT_NOTICE@@
    </div>
</div>

@@DRM_BLOCK@@<script>
(function() {
    'use strict';

    var __ACT = @@ACT@@;
    var __ACT_ALIAS = @@ACT_ALIAS@@;
    var __LOCKED = @@LOCKED@@;
    var __CHAPTER_VERIFIERS = @@CHAPTER_VERIFIERS@@;
    var __WEBHOOK = @@WEBHOOK@@;
    var __BUYER = @@BUYER@@;
    var __BOOK = @@BOOK@@;
    var __SIG = @@SIG@@;
    var __STORAGE_ID = @@STORAGE_ID@@;
    var __MAX_ATTEMPTS = @@MAX_ATTEMPTS@@;
    var __HEARTBEAT_MS = @@HEARTBEAT_MS@@;
    var __HAS_CIPHER = @@HAS_CIPHER@@;
    var __CHAPTER_CIPHER = @@CHAPTER_CIPHER@@;

    // 真切割模式下，正文不在 DOM 里，必须用本章解锁码现解。
    // __ENC__ 里只有公开派生参数（每章 salt/ctx/iter/buyer/order），
    // 解锁码混入 PBKDF2 且不写入本文件；无码/错码在 MAC 处失败。
    // 章节码本身也不再内嵌（旧版 __CHAPTER_CODES 明文，Ctrl+U 即得）。
    function __decryptChapterBody(number, code) {
        var payload = __CHAPTER_CIPHER[String(number)];
        if (!payload) { throw new Error('DECRYPT_FAILED'); }
        if (!window.__ENC__ || !window.EbookDRM || !code) {
            throw new Error('DECRYPT_FAILED');
        }
        var pkg = window.__ENC__;
        if (pkg.v !== 2 || !pkg.chapters || !pkg.chapters[String(number)]) {
            throw new Error('DECRYPT_FAILED');
        }
        var meta = pkg.chapters[String(number)];
        var salt = window.EbookDRM.b64ToBytes(meta.salt);
        var iter = parseInt(pkg.iter, 10) || 50000;
        var baseKey = window.EbookDRM.deriveKey(
            pkg.buyer, pkg.order, meta.ctx, salt, iter, code);
        return window.EbookDRM.decryptChapter(payload, baseKey, number);
    }

    function __verifyChapterCode(number, code) {
        // 遮罩模式校验：只比 PBKDF2 哈希，文件里没有码本身。
        var v = __CHAPTER_VERIFIERS[String(number)];
        if (!v || !window.EbookDRM) { return false; }
        var dk = window.EbookDRM.pbkdf2(
            window.EbookDRM.utf8Bytes(code),
            window.EbookDRM.b64ToBytes(v.salt),
            parseInt(v.iter, 10) || 50000, 32);
        var got = window.EbookDRM.bytesToHex(dk);
        if (got.length !== v.hash.length) { return false; }
        var diff = 0;
        for (var i = 0; i < got.length; i++) {
            diff |= got.charCodeAt(i) ^ v.hash.charCodeAt(i);
        }
        return diff === 0;
    }

    function __restoreChapterBody(number, code) {
        var box = document.querySelector('.__ebook-locked[data-chapter="' + number + '"]');
        if (!box) { throw new Error('DECRYPT_FAILED'); }
        if (box.getAttribute('data-restored') === '1') { return; }
        var text = __decryptChapterBody(number, code);
        var holder = document.createElement('div');
        holder.className = '__ebook-chapter-body';
        // 解密结果来自我们自己的签名产物，不是用户输入；仍用 textContent 之外的
        // 方式还原会破坏书稿排版，因此这里显式信任并保留 HTML 结构。
        holder.innerHTML = text;
        // 占位符 <p>本章为付费内容…</p> 必须清掉，否则解锁后正文顶上还挂着一句
        // 「本章为付费内容，请输入本章解锁码阅读」，读者会以为没解开。
        Array.prototype.forEach.call(box.children, function(child) {
            if (child.tagName === 'P' && !child.classList.contains('__ebook-chapter-body')) {
                child.parentNode.removeChild(child);
            }
        });
        box.appendChild(holder);
        var lockbox = box.querySelector('.__ebook-lockbox');
        if (lockbox) { lockbox.style.display = 'none'; }
        box.setAttribute('data-restored', '1');
    }

    var __gate = document.getElementById('__gate');
    var __act = document.getElementById('__act');
    var __actBtn = document.getElementById('__actBtn');
    var __gateForm = document.getElementById('__gateForm');
    var __gateMsg = document.getElementById('__gateMsg');

    var __storagePrefix = '__ebook_v2_' + __STORAGE_ID + '_';
    var __memoryStorage = Object.create(null);
    var __chapterStates = Object.create(null);
    var __chaptersReady = false;
    var __bookUnlocked = false;

    // 在正文解析完成前保持激活门开启，避免受锁章节短暂显示。
    document.documentElement.classList.add('__ebook-gated');

    // ---------- 本地状态 ----------
    function storageGet(key) {
        var fullKey = __storagePrefix + key;

        try {
            var value = window.localStorage.getItem(fullKey);

            if (value !== null) {
                return value;
            }
        } catch (e) {}

        // file:// 或隐私模式可能禁用 localStorage，回退到当前页面内存。
        return Object.prototype.hasOwnProperty.call(__memoryStorage, fullKey)
            ? __memoryStorage[fullKey]
            : null;
    }

    function storageSet(key, value) {
        var fullKey = __storagePrefix + key;
        var text = String(value);

        __memoryStorage[fullKey] = text;

        try {
            window.localStorage.setItem(fullKey, text);
        } catch (e) {}
    }

    function storageRemove(key) {
        var fullKey = __storagePrefix + key;

        delete __memoryStorage[fullKey];

        try {
            window.localStorage.removeItem(fullKey);
        } catch (e) {}
    }

    function getAttempts(key) {
        var raw = storageGet(key);

        if (raw === null || !/^[0-9]+$/.test(raw)) {
            return 0;
        }

        var count = parseInt(raw, 10);

        if (!Number.isFinite(count)) {
            return __MAX_ATTEMPTS;
        }

        return Math.max(0, Math.min(__MAX_ATTEMPTS, count));
    }

    function normalizeCode(value) {
        // 与 ebook_drm.normalize_unlock_code 一致：去空白/连字符、转小写。
        return String(value || '').replace(/\s+/g, '').replace(/-/g, '').toLowerCase();
    }

    function disableUnlock(input, button, message, label) {
        input.disabled = true;
        button.disabled = true;
        message.textContent = label + '错误次数已达上限，请联系卖家。';
    }

    function checkCode(options) {
        var attempts = getAttempts(options.attemptKey);

        if (attempts >= __MAX_ATTEMPTS) {
            disableUnlock(
                options.input,
                options.button,
                options.message,
                options.label
            );
            return false;
        }

        var value = normalizeCode(options.input.value);

        // 空输入只提示，不计入错误次数。
        if (!value) {
            options.message.textContent = '请输入' + options.label + '。';
            options.input.focus();
            return false;
        }

        if (options.verify && options.verify(value)) {
            storageRemove(options.attemptKey);
            options.message.textContent = '';
            options.input.value = '';
            return true;
        }

        attempts += 1;
        storageSet(options.attemptKey, attempts);
        options.input.value = '';

        if (attempts >= __MAX_ATTEMPTS) {
            disableUnlock(
                options.input,
                options.button,
                options.message,
                options.label
            );
        } else {
            options.message.textContent =
                options.label + '错误，还可尝试 ' +
                (__MAX_ATTEMPTS - attempts) + ' 次。';

            options.input.focus();
        }

        return false;
    }

    // ---------- 阅读统计 ----------
    @@STAT_JS@@

    // ---------- 整书激活 ----------
    function showBook() {
        // 必须等待章节遮罩全部安装完毕，再展示正文。
        if (!__chaptersReady || !__bookUnlocked) {
            return;
        }

        __gate.hidden = true;
        __gate.setAttribute('aria-hidden', 'true');
        document.documentElement.classList.remove('__ebook-gated');
    }

    function __unlock() {
        if (__bookUnlocked) {
            showBook();
            return;
        }

        if (!checkCode({
            input: __act,
            button: __actBtn,
            message: __gateMsg,
            label: '激活码',
            verify: function(value) {
                return value === __ACT || __ACT_ALIAS.indexOf(value) !== -1;
            },
            attemptKey: 'activation_attempts'
        })) {
            return;
        }

        __bookUnlocked = true;
        storageSet('book_unlocked', '1');

        showBook();

        reportStat({
            type: 'unlock'
        });
    }

    __gateForm.addEventListener('submit', function(ev) {
        ev.preventDefault();
        __unlock();
    });

    // 使用稳定的命名空间保存激活状态，避免不同买家、不同书籍串用。
    if (storageGet('book_unlocked') === '1') {
        __bookUnlocked = true;
    } else if (getAttempts('activation_attempts') >= __MAX_ATTEMPTS) {
        disableUnlock(__act, __actBtn, __gateMsg, '激活码');
    } else {
        try {
            __act.focus({preventScroll: true});
        } catch (e) {
            __act.focus();
        }
    }

    // ---------- 章节锁 ----------
    function isChapterHeading(element) {
        return element.tagName === 'H1' || element.tagName === 'H2';
    }

    function isIgnoredElement(element) {
        // 排除包装器本身、目录导航以及非正文内容。
        if (
            element === __gate ||
            element.id === '__commercialStyle' ||
            element.classList.contains('__ebook-chapter-mask')
        ) {
            return true;
        }

        return /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|LINK|META|NAV)$/.test(
            element.tagName
        );
    }

    function getChapterState(number) {
        return __chapterStates[String(number)] || null;
    }

    function markChapterNode(node, state) {
        if (!state || state.unlocked || !node) {
            return;
        }

        if (node.nodeType === 1) {
            node.setAttribute(
                'data-ebook-chapter-locked',
                String(state.number)
            );
            state.nodes.push(node);
            return;
        }

        // 处理直接位于标题后、没有 p/div 包裹的纯文本。
        if (
            node.nodeType === 3 &&
            node.nodeValue &&
            node.nodeValue.trim() &&
            node.parentNode
        ) {
            var span = document.createElement('span');

            span.setAttribute(
                'data-ebook-chapter-locked',
                String(state.number)
            );

            node.parentNode.insertBefore(span, node);
            span.appendChild(node);

            state.nodes.push(span);
            state.textWrappers.push(span);
        }
    }

    function restoreChapter(state, code) {
        if (!state || state.unlocked) {
            return;
        }

        // 真切割模式：先用本章解锁码试解密（验 MAC），成功才算解锁。
        // 失败直接抛错且不置 unlocked，不能假装解锁成功。
        // 解锁码不落 localStorage：每次打开文件都要重输付费章码，
        // 避免文件+浏览器存储一起被拿走时无码还原（fail-closed 取舍）。
        if (__HAS_CIPHER) {
            __restoreChapterBody(state.number, code);
        }
        state.unlocked = true;

        // 删除包装器增加的隐藏属性，不修改原有 display、class 或 hidden。
        state.nodes.forEach(function(node) {
            node.removeAttribute('data-ebook-chapter-locked');
        });

        // 将纯文本恢复为原始结构。
        state.textWrappers.forEach(function(span) {
            if (!span.parentNode) {
                return;
            }

            var parent = span.parentNode;

            while (span.firstChild) {
                parent.insertBefore(span.firstChild, span);
            }

            parent.removeChild(span);
        });

        state.nodes.length = 0;
        state.textWrappers.length = 0;

        if (state.mask && state.mask.parentNode) {
            state.mask.parentNode.removeChild(state.mask);
        }

        if (!__HAS_CIPHER) {
            // 遮罩模式正文本来就在 DOM 里，记住已解锁只是免重复输码。
            storageSet('chapter_' + state.number + '_unlocked', '1');
        }
        storageRemove('chapter_' + state.number + '_attempts');

        reportStat({
            type: 'chapter_unlock',
            chapter: state.number
        });
    }

    // 真切割专用：把解锁 UI 挂到 data-chapter 占位容器上。
    // 不走「按 DOM 标题编号」那套逻辑，因为章号来自 DATA.gi。
    function __attachLockUI(state, box) {
        // 真切割模式不做「记住已解锁」：没有码就解不出正文，
        // 每次打开都必须输本章解锁码（见 restoreChapter 注释）。
        state.unlocked = false;
        var mask = createChapterMask(state);
        box.appendChild(mask);
    }

    function createChapterMask(state) {
        var mask = document.createElement('div');

        mask.className = '__ebook-chapter-mask';
        mask.setAttribute('data-ebook-chapter', String(state.number));
        mask.setAttribute('role', 'region');
        mask.setAttribute(
            'aria-label',
            '第 ' + state.number + ' 章解锁'
        );

        var title = document.createElement('div');
        title.className = '__ebook-chapter-title';
        title.textContent = '🔒 第 ' + state.number + ' 章尚未解锁';

        var desc = document.createElement('p');
        desc.className = '__ebook-chapter-desc';
        desc.textContent = '本章为付费内容，请输入本章解锁码。';

        var form = document.createElement('form');
        form.noValidate = true;

        var input = document.createElement('input');
        input.type = 'text';
        input.placeholder = '章节解锁码';
        input.autocomplete = 'off';
        input.spellcheck = false;
        input.maxLength = 64;
        input.setAttribute('autocapitalize', 'characters');
        input.setAttribute(
            'aria-label',
            '第 ' + state.number + ' 章解锁码'
        );

        var button = document.createElement('button');
        button.type = 'submit';
        button.textContent = '解锁本章';

        var message = document.createElement('p');
        message.className = '__ebook-chapter-msg';
        message.setAttribute('role', 'status');
        message.setAttribute('aria-live', 'polite');

        form.appendChild(input);
        form.appendChild(button);

        mask.appendChild(title);
        mask.appendChild(desc);
        mask.appendChild(form);
        mask.appendChild(message);

        state.mask = mask;
        state.input = input;
        state.button = button;
        state.message = message;

        var attemptKey = 'chapter_' + state.number + '_attempts';

        if (getAttempts(attemptKey) >= __MAX_ATTEMPTS) {
            disableUnlock(input, button, message, '章节解锁码');
        }

        form.addEventListener('submit', function(ev) {
            ev.preventDefault();

            if (
                !__bookUnlocked ||
                !__chaptersReady ||
                state.unlocked
            ) {
                return;
            }

            var entered = normalizeCode(input.value);
            if (!checkCode({
                input: input,
                button: button,
                message: message,
                label: '章节解锁码',
                verify: function(value) {
                    if (__HAS_CIPHER) {
                        // 试解密验 MAC 即校验：对码才解得开，
                        // 文件里没有任何可比对的码/校验器。
                        try {
                            __decryptChapterBody(state.number, value);
                            return true;
                        } catch (e) {
                            return false;
                        }
                    }
                    return __verifyChapterCode(state.number, value);
                },
                attemptKey: attemptKey
            })) {
                return;
            }

            restoreChapter(state, entered);
        });

        return mask;
    }

    // 真切割模式下章节是逐页/逐屏渲染的，installChapterLocks 在初始化时
    // DOM 里还没有占位容器，所以必须每次渲染后重新扫一遍。
    // 幂等：已建过 state 的章节直接跳过。
    function __rescanLocks() {
        if (!__HAS_CIPHER) {
            return;
        }
        var boxes = document.querySelectorAll('.__ebook-locked[data-chapter]');
        if (!boxes.length) {
            return;
        }
        Array.prototype.forEach.call(boxes, function(box) {
            var number = parseInt(box.getAttribute('data-chapter'), 10);
            if (!number || __chapterStates[String(number)]) {
                return;
            }
            var state = {
                number: number,
                heading: null,
                unlocked: false,
                nodes: [],
                textWrappers: [],
                mask: null,
                input: null,
                button: null,
                message: null
            };
            __chapterStates[String(number)] = state;
            __attachLockUI(state, box);
        });
    }

    // 必须挂到 window：ebook_tpl 的 showChapter/renderScroll 在另一个 <script> 里，
    // 闭包内的函数它们看不见，typeof 判定永远 undefined，锁 UI 永远不挂。
    window.__rescanLocks = __rescanLocks;

    function installChapterLocks() {
        if (!__LOCKED.length) {
            return;
        }

        var lockedSet = Object.create(null);

        __LOCKED.forEach(function(number) {
            lockedSet[String(number)] = true;
        });

        // 真切割模式：锁定章节在 DOM 里就是一个带 data-chapter 的占位容器，
        // 章号是 DATA 里的 gi，不是「DOM 里第几个 h1/h2」。
        // 两套编号不一样：# 和 ## 都算章，所以 DOM 第 3 个标题可能是 ## 小节。
        // 这里必须优先按 data-chapter 认领，否则解锁码对了也解不到那一章。
        if (__HAS_CIPHER) {
            var boxes = Array.prototype.slice.call(
                document.querySelectorAll('.__ebook-locked[data-chapter]')
            );
            boxes.forEach(function(box) {
                var number = parseInt(box.getAttribute('data-chapter'), 10);
                if (!lockedSet[String(number)] || __chapterStates[String(number)]) {
                    return;
                }
                var state = {
                    number: number,
                    heading: null,
                    unlocked: false,
                    nodes: [],
                    textWrappers: [],
                    mask: null,
                    input: null,
                    button: null,
                    message: null
                };
                __chapterStates[String(number)] = state;
                __attachLockUI(state, box);
            });
            return;
        }

        // 收集需要参与编号的正文标题。
        // 使用 DOM 实际顺序，而不是用正则分析 HTML 嵌套结构。
        var allHeadings = Array.prototype.slice.call(
            document.body.querySelectorAll('h1,h2')
        );

        var headings = allHeadings.filter(function(heading) {
            var parent = heading;

            while (parent && parent !== document.body) {
                if (isIgnoredElement(parent)) {
                    return false;
                }

                parent = parent.parentElement;
            }

            return parent === document.body;
        });

        // 标记标题及其祖先，以便遍历跨 section/div 的章节边界。
        var headingNumbers = new Map();
        var headingAncestors = new Set();

        headings.forEach(function(heading, index) {
            var number = index + 1;

            headingNumbers.set(heading, number);

            var parent = heading.parentElement;

            while (parent && parent !== document.body) {
                headingAncestors.add(parent);
                parent = parent.parentElement;
            }

            if (!lockedSet[String(number)]) {
                return;
            }

            __chapterStates[String(number)] = {
                number: number,
                heading: heading,
                unlocked: storageGet(
                    'chapter_' + number + '_unlocked'
                ) === '1',
                nodes: [],
                textWrappers: [],
                mask: null,
                input: null,
                button: null,
                message: null
            };
        });

        var currentState = null;

        function walkContainer(container) {
            // 创建快照，避免包装纯文本时改变正在遍历的节点列表。
            var children = Array.prototype.slice.call(
                container.childNodes
            );

            children.forEach(function(node) {
                if (node.nodeType === 3) {
                    markChapterNode(node, currentState);
                    return;
                }

                if (node.nodeType !== 1 || isIgnoredElement(node)) {
                    return;
                }

                if (
                    isChapterHeading(node) &&
                    headingNumbers.has(node)
                ) {
                    var number = headingNumbers.get(node);

                    // 每个 h1/h2 都是新的章节边界。
                    // 标题始终保留，便于定位和展示章节解锁入口。
                    currentState = getChapterState(number);

                    if (currentState && currentState.unlocked) {
                        currentState = null;
                    }

                    return;
                }

                if (headingAncestors.has(node)) {
                    // 当前容器内部存在后续章节，不能直接隐藏整个容器。
                    walkContainer(node);
                    return;
                }

                // 当前子树没有下一个章节标题，可直接整体隐藏。
                markChapterNode(node, currentState);
            });
        }

        walkContainer(document.body);

        // 完成内容标记后再安装遮罩，避免遮罩自身被当作正文锁定。
        __LOCKED.forEach(function(number) {
            var state = getChapterState(number);

            if (!state) {
                if (
                    window.console &&
                    typeof window.console.warn === 'function'
                ) {
                    window.console.warn(
                        '[电子书] 未找到第 ' + number +
                        ' 个 h1/h2 标题，正文共 ' +
                        headings.length + ' 个章节标题。'
                    );
                }
                return;
            }

            if (state.unlocked) {
                // 仅遮罩模式会走到这里（真切割不记已解锁状态）。
                return;
            }

            var mask = createChapterMask(state);
            var heading = state.heading;

            if (heading.parentNode) {
                heading.parentNode.insertBefore(
                    mask,
                    heading.nextSibling
                );
            }
        });
    }

    function initializeBook() {
        if (__chaptersReady) {
            return;
        }

        try {
            installChapterLocks();
            __chaptersReady = true;
            showBook();
        } catch (err) {
            // 章节初始化失败时不直接展示可能尚未锁定的正文。
            __act.disabled = true;
            __actBtn.disabled = true;
            __gateMsg.textContent =
                '电子书初始化失败，请联系卖家获取新的电子书文件。';

            if (
                window.console &&
                typeof window.console.error === 'function'
            ) {
                window.console.error('[电子书] 章节初始化失败:', err);
            }
        }
    }

    // 注入点位于 body 开头，必须等待后续正文解析完成。
    if (document.readyState === 'loading') {
        document.addEventListener(
            'DOMContentLoaded',
            initializeBook,
            {once: true}
        );
    } else {
        initializeBook();
    }
})();
</script>
<!-- 电子书商业化包装结束 -->
"""



# ============================================================================
# 付费章节真切割
# ============================================================================

_H_TAG_RE = re.compile(r"<(h1|h2)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)


def _read_drm_js(path=None):
    """读取 ebook_drm.js 全文，内嵌进产物，保证 file:// 也能解密。"""
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ebook_drm.js")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def split_chapters(html):
    """按 h1/h2 把 body 切成 [(章节号, 标题, 起始偏移, 结束偏移)]。

    只在 <body> 内部找标题，跳过 script/style 里的内容，
    返回的偏移是相对于整个 html 字符串的绝对位置。
    """
    body = BODY_RE.search(html)
    if not body:
        return []
    start = body.end()
    masked = _SCRIPT_STYLE_RE.sub(lambda m: " " * len(m.group(0)), html)

    heads = []
    for m in _H_TAG_RE.finditer(masked):
        if m.start() < start:
            continue
        heads.append((m.start(), m.end()))

    out = []
    for idx, (hs, he) in enumerate(heads):
        number = idx + 1
        title = re.sub(r"<[^>]+>", "", html[hs:he]).strip()
        if idx + 1 < len(heads):
            end = heads[idx + 1][0]
        else:
            # 最后一章必须停在 </body> 之前，不能切到 len(html)。
            # 原来切到文件末尾，会把 </body> 后面的 UI 元素（目录抽屉、
            # 遮罩、关闭按钮）一起当成章节正文加密移除，
            # 导致 `$('#drawerClose')` 返回 null、整页 JS 抛错。
            m_body_end = re.search(r"</body\s*>", html[hs:], re.IGNORECASE)
            end = hs + m_body_end.start() if m_body_end else len(html)
        out.append((number, title, hs, end))
    return out


def build_chapter_cipher(html, lock_chapters, buyer, book, chapter_codes=None):
    """为锁定章节生成真切割密文，返回 (envelope, {章节号: base64密文})。

    密文来源是 `const DATA = {...}` 里的真实章节正文（chapters[].notes[].content），
    不是 HTML 里的 <h1>/<h2>。原因见 scrub_data_payload 的注释：
    md2ebook 产出的书，正文由 JS 从 DATA 渲染，DOM 里的 h1/h2 全是 UI 面板标题。

    安全口径（P0-1 修复）：每章主密钥 = PBKDF2(buyer|book|ctx|**该章解锁码**)。
    envelope 里只有公开派生参数（随机 salt/iter/buyer/order/ctx），
    解锁码不进 HTML；无码/错码在章节 MAC 校验处 fail-closed。
    chapter_codes 缺任何一章直接抛错，绝不退回无码派生。
    """
    import ebook_drm as drm

    data = _extract_data(html)
    if data is None:
        raise ValueError("未找到 DATA 数据块，无法真切割（这本不是 md2ebook 产出的书？）")

    wanted = {int(n) for n in lock_chapters}
    codes = {}
    for number in wanted:
        code = None
        if chapter_codes:
            code = chapter_codes.get(number, chapter_codes.get(str(number)))
        if not drm.normalize_unlock_code(code):
            raise ValueError(
                f"第 {number} 章缺少解锁码，拒绝无码加密（fail-closed）："
                "请把 make_chapter_code() 的结果经 chapter_codes 传入")
        codes[number] = code

    # ctx 是随机上下文标识（只作域分离），salt 每章随机：
    # 不再用 sha256(书名) 这类可预测派生，杜绝跨书预计算。
    ctx = os.urandom(16).hex()
    chapters_meta = {}
    cipher = {}
    for idx, ch in enumerate(data.get("chapters") or [], start=1):
        number = int(ch.get("gi") or idx)
        if number not in wanted:
            continue
        plain = "\n".join(
            (note.get("content") or "") for note in (ch.get("notes") or [])
        )
        salt = os.urandom(16)
        base_key = drm.chapter_base_key(buyer, book, ctx, salt,
                                        unlock_code=codes[number])
        cipher[number] = drm.encrypt_chapter(plain, base_key, number)
        chapters_meta[str(number)] = {
            "salt": base64.b64encode(salt).decode("ascii"),
            "ctx": ctx,
        }

    missing = wanted - set(cipher)
    if missing:
        raise ValueError(f"这些章节不存在，无法切割: {sorted(missing)}")

    envelope = build_drm_envelope(buyer, book, chapters_meta)
    return envelope, cipher


def _has_cipher_payload(html):
    """确认书里确实有加密占位，没有就说明真切割没生效。"""
    return "__ebook-locked" in html


def build_drm_envelope(buyer, order, chapters_meta, iterations=50000):
    """生成真切割解密所需的 `window.__ENC__` 信封（v2）。

    只含公开派生参数：每章随机 salt + ctx + iter + buyer/order。
    真正的秘密输入是各章解锁码（混入 PBKDF2，不写入 HTML），
    所以信封明文不再等于无码可解。v1 信封（确定性 salt/fp、无码
    派生）已废弃，新读者不兼容，旧包必须重新打包。
    """
    return {
        "v": 2,
        "alg": "chacha20-pbkdf2-sha256-hmac-v2",
        "iter": iterations,
        "buyer": buyer,
        "order": order,
        "chapters": chapters_meta,
    }


def make_code_verifier(code, iterations=50000):
    """章节码校验器（遮罩模式用）：只存 PBKDF2 哈希，不存码本身。

    真切割模式不需要校验器——试解密验 MAC 本身就是校验，
    多存一份校验器只是多给攻击者一个离线爆破靶子。
    """
    norm = "".join(str(code or "").split()).replace("-", "").lower()
    if not norm:
        raise ValueError("解锁码为空，无法生成校验器")
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", norm.encode("utf-8"), salt,
                                 iterations, 32)
    return {
        "salt": base64.b64encode(salt).decode("ascii"),
        "iter": iterations,
        "hash": digest.hex(),
    }


_DATA_ASSIGN_RE = re.compile(r"const\s+DATA\s*=\s*")


def _scan_json_object(html, start):
    """从 start（须为 '{'）扫描出完整 JSON 对象，返回结束下标（不含）。

    字符串感知：跳过双引号字符串与转义，所以正文里出现 `};`、
    `}`、`\"` 都不会截断。旧实现用非贪婪正则（大括号非贪婪匹配到首个 `};`），
    遇正文 `};` 就截断——截断后要么解析失败被上层吞掉返回原文
    （付费正文原样保留，fail-open），要么截出一个恰好合法的前缀
    只 scrub 前半、后半明文残留。扫描不到配平的 '}' 返回 -1。
    """
    depth = 0
    in_str = False
    escaped = False
    i = start
    while i < len(html):
        ch = html[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def _extract_data_span(html):
    """定位 `const DATA = {...};`，返回 (data_dict, json_start, json_end)。

    没有 DATA 赋值、或 DATA 是解密表达式（--encrypt 全本加密书）
    时返回 None；DATA 字面量存在但扫描/解析失败时抛 ValueError
    （fail-closed：宁可打包失败，也不许带着未 scrub 的正文出货）。
    """
    if _is_encrypted_book(html):
        return None
    m = _DATA_ASSIGN_RE.search(html)
    if not m:
        return None
    start = m.end()
    if start >= len(html) or html[start] != "{":
        # const DATA = (function(){...})() 一类表达式：不是明文书，
        # 交给调用方按「无 DATA 字面量」处理。
        return None
    end = _scan_json_object(html, start)
    if end < 0:
        raise ValueError(
            "DATA 数据块不完整（括号不配平），拒绝继续打包（fail-closed）")
    tail = html[end:end + 16]
    if not re.match(r"\s*;", tail):
        raise ValueError(
            "DATA 数据块后缺少分号，结构异常，拒绝继续打包（fail-closed）")
    try:
        data = json.loads(html[start:end])
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"DATA 数据块 JSON 解析失败（{exc}），拒绝继续打包（fail-closed）"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError("DATA 数据块不是对象，拒绝继续打包（fail-closed）")
    return data, start, end


def _extract_data(html):
    """取出 `const DATA = {...}` 解析成 dict，无 DATA 字面量返回 None。

    注意：这只对「明文书」有效。`md2ebook --encrypt` 产出的书里
    `const DATA` 是一个解密表达式，正文整包在 `window.__ENC__`
    的密文里，没有可解析的 JSON 字面量。那种书本来就是全本加密，
    不需要再做章节切割。DATA 存在但损坏时抛 ValueError，不吞。
    """
    span = _extract_data_span(html)
    return span[0] if span else None


def _is_encrypted_book(html):
    """判断是不是 md2ebook --encrypt 产出的全本加密书。"""
    return "window.__ENC__" in html and "decryptPackage" in html


def scrub_data_payload(html, lock_chapters):
    """把 md2ebook 生成的 `const DATA = {...}` 里锁定章节的正文换成占位。

    为什么必须做：md2ebook 产出的书，正文由 JS 从 DATA 渲染，
    `chapters[].notes[].content` 是真正的源；只切 DOM 切不到它，
    付费章正文会在 DATA 里明文原样保留，Ctrl+U 直接拿走。

    fail-closed 口径（P0-1 修复）：DATA 找不到/损坏、锁定章不存在、
    任一锁定章没 scrub 成功，一律抛 ValueError 拒绝出货；
    旧实现解析失败静默 return html（原文），是 fail-open 泄漏。
    """
    locked = {int(n) for n in lock_chapters}
    if not locked:
        return html

    span = _extract_data_span(html)
    if span is None:
        raise ValueError(
            "未找到 DATA 数据块，无法 scrub 锁定章节正文，"
            "拒绝产出可能泄漏付费正文的书（fail-closed）")
    data, start, end = span

    chapters = data.get("chapters") or []
    scrubbed = set()
    for idx, ch in enumerate(chapters, start=1):
        number = int(ch.get("gi") or idx)
        if number not in locked:
            continue
        placeholder = (
            '<div class="__ebook-locked" data-chapter="%d">'
            '<p>本章为付费内容，请输入本章解锁码阅读。</p></div>' % number
        )
        notes = ch.get("notes") or []
        if not notes:
            notes = [{"content": placeholder}]
            ch["notes"] = notes
        for note in notes:
            note["content"] = placeholder
        ch["locked"] = True
        scrubbed.add(number)

    missing = locked - scrubbed
    if missing:
        raise ValueError(
            f"锁定章节 {sorted(missing)} 在 DATA 中不存在，"
            "拒绝产出（fail-closed）")

    new_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    # JSON 里若含 </script> 会提前结束脚本块；md2ebook 原产物同理，
    # 这里顺手转义，浏览器 JSON 解析结果不变。
    new_json = new_json.replace("</", "<\\/")
    out = html[:start] + new_json + html[end:]

    # 复验：重新解析 scrub 后的 DATA，锁定章内容必须只剩占位符。
    check = _extract_data(out)
    for idx, ch in enumerate((check or {}).get("chapters") or [], start=1):
        number = int(ch.get("gi") or idx)
        if number not in locked:
            continue
        for note in ch.get("notes") or []:
            content = note.get("content") or ""
            if "__ebook-locked" not in content:
                raise ValueError(
                    f"第 {number} 章 scrub 复验失败，拒绝产出（fail-closed）")
    return out


def cut_locked_chapters(html, locked_numbers, cipher_map):
    """把锁定章节的正文替换成占位容器 + 密文，正文彻底离开 HTML。

    cipher_map: {章节号: base64(nonce||密文)}，由 ebook_drm.encrypt_chapter 产出。
    返回新 html；未锁章节原样保留。
    """
    locked = {int(n) for n in locked_numbers}
    if not locked:
        return html

    chapters = split_chapters(html)
    if not chapters:
        raise ValueError("未找到任何章节标题（h1/h2），无法切割付费章节")

    pieces = []
    cursor = 0
    for number, title, hs, he_end in chapters:
        if number not in locked:
            continue
        payload = cipher_map.get(number) or cipher_map.get(str(number))
        if not payload:
            raise ValueError(f"第 {number} 章缺少密文，拒绝产出可破解的付费书")
        pieces.append(html[cursor:hs])
        pieces.append(
            '<div class="__ebook-locked" data-chapter="%d" data-title="%s" '
            'data-cipher="%s"><h1>%s</h1>'
            '<div class="__ebook-lockbox" style="padding:24px;border:1px dashed #bbb;'
            'border-radius:8px;text-align:center;color:#666">'
            '🔒 本章为付费章节，请输入解锁码</div></div>'
            % (number, html_lib.escape(title, quote=True),
               html_lib.escape(payload, quote=True),
               html_lib.escape(title))
        )
        cursor = he_end
    pieces.append(html[cursor:])
    return "".join(pieces)


def inject_gate(
    html,
    activation,
    book,
    lock_chapters,
    webhook,
    buyer="",
    sig=None,
    chapter_codes=None,
    secret=DEFAULT_SECRET,
    chapter_cipher=None,
    drm_base_key=None,
    drm_js_path=None,
    buyer_name="",
    buyer_id="",
):
    """在 <body> 后注入激活门、章节锁和阅读统计脚本。

    保持原有前五个位置参数兼容，新增参数可通过关键字传入。

    chapter_cipher / drm_base_key 给出时进入「真切割」模式：
    锁定章节的正文会从 HTML 中删除，替换成密文，解锁时在浏览器端
    用本章解锁码解密（码混入 KDF、不写入 HTML，见 build_chapter_cipher）。
    不给则退回「遮罩」模式 —— 那种模式正文是明文，只能挡君子；
    但章节码本身也不再明文内嵌，只存 PBKDF2 校验器。
    """
    if not isinstance(html, str):
        raise TypeError("html 必须为字符串")

    if not isinstance(activation, str) or not activation.strip():
        raise ValueError("激活码不能为空")

    if not isinstance(book, str) or not book.strip():
        raise ValueError("书名不能为空")

    if not isinstance(buyer, str):
        raise TypeError("买家标识必须为字符串")

    if webhook and not buyer.strip():
        raise ValueError("启用 webhook 时必须提供买家标识")

    # 此处只做离线格式检查，CLI 入口另行检查域名实际解析结果。
    webhook = validate_webhook(webhook or "", resolve_dns=False)

    if isinstance(lock_chapters, str):
        chapters = parse_lock_chapters(lock_chapters)
    else:
        chapters = parse_lock_chapters(
            ",".join(str(c) for c in (lock_chapters or []))
        )

    if sig is None:
        sig = make_stat_signature(buyer, book, secret)

    # ---- 多绑定兼容（2026-12-21 修）----
    # 致命问题：出书端 --buyer 卖家实际填姓名/邮箱，订单服务历史上按 buyer_id 发码，
    # 两个码不同 → 买家付钱打不开书。单靠「订单侧优先用 buyer_name」只解决一半：
    # 已经按 buyer_id 打包的书，遇到带姓名的回调仍然打不开（final_unlock 实测 FAIL）。
    #
    # 正确做法是让「书」接受所有可能绑定，而不是猜订单侧会用哪个：
    #   --buyer-name / --buyer-id 显式给出别名时，把每个别名算出的码都收进白名单。
    # 白名单只影响「哪些码能开这本书」，不改变主激活码算法，老码继续有效。
    alias_codes = []
    for alias in (buyer_name or "").strip(), (buyer_id or "").strip():
        if alias and alias != buyer.strip():
            code = make_activation(alias, book, secret)
            if code not in alias_codes:
                alias_codes.append(code)

    if not isinstance(sig, str) or not re.fullmatch(
        r"[0-9a-fA-F]{64}",
        sig,
    ):
        raise ValueError("统计签名必须为 64 位 SHA-256 十六进制字符串")

    if chapter_codes is None:
        chapter_codes = {
            chapter: make_chapter_code(buyer, book, chapter, secret)
            for chapter in chapters
        }

    normalized_codes = {}

    for chapter in chapters:
        code = chapter_codes.get(chapter)

        if code is None:
            code = chapter_codes.get(str(chapter))

        if not isinstance(code, str) or not code.strip():
            raise ValueError(f"第 {chapter} 章缺少有效的章节解锁码")

        normalized_codes[str(chapter)] = (
            "".join(code.split()).replace("-", "").lower())

    if not BODY_RE.search(html):
        raise ValueError("未找到有效的 <body> 标签，请提供完整的 HTML 电子书")

    # ---- 真切割：把锁定章节正文从 HTML 里彻底删掉，换成密文 ----
    # 旧实现只加遮罩，正文和每章解锁码都在 <script> 里，Ctrl+U 就能拿走。
    if chapter_cipher is not None:
        if drm_base_key is None:
            raise ValueError("真切割模式必须提供 drm_base_key")
        # 正文在 DATA 里，调用方已经用 scrub_data_payload 清过并加密。
        # 这里不再切 DOM：md2ebook 的书 DOM 里全是 UI 面板 h1/h2，
        # 按它们切会切掉 drawerClose/dlist 等元素导致整页 JS 崩。
        if not _has_cipher_payload(html):
            raise ValueError("真切割模式缺少密文占位，拒绝产出可破解的付费书")
        # 真切割做的是「明文书 + 只加密锁定章节」，整本没有加密包。
        # 但模板解密需要 window.__ENC__ 提供派生参数，所以这里自己注入一个。
        # 没有它，章节码输对了也只会抛 DECRYPT_FAILED（实测踩过）。
        if _is_encrypted_book(html):
            raise ValueError(
                "这本已经是 --encrypt 全本加密书，整本正文都在密文里，"
                "不需要再做章节真切割。\n"
                "章节锁（--lock-chapters）只对明文书有意义："
                "md2ebook.py 书.md --out 书.html（不加 --encrypt），"
                "再跑 commercialize.py --lock-chapters N --drm-cut"
            )
        if (not isinstance(drm_base_key, dict)
                or drm_base_key.get("v") != 2
                or not isinstance(drm_base_key.get("chapters"), dict)):
            raise ValueError(
                "真切割模式需要 v2 __ENC__ 信封（每章 salt/ctx + iter/buyer/order），"
                "请用 build_chapter_cipher() 的返回值；v1 信封无码可解，已废弃"
            )
        cipher_keys = {int(k) for k in chapter_cipher}
        if cipher_keys != set(chapters):
            raise ValueError(
                f"真切割密文章节 {sorted(cipher_keys)} 与锁定章节 "
                f"{sorted(chapters)} 不一致，拒绝产出（fail-closed）")
        meta_keys = {int(k) for k in drm_base_key["chapters"]}
        if meta_keys != set(chapters):
            raise ValueError(
                "真切割信封派生参数章节与锁定章节不一致，拒绝产出（fail-closed）")
        # DATA 若存在，锁定章必须已 scrub 成占位符，否则明文还在文件里。
        data = _extract_data(html)
        if data is not None:
            locked_set = set(chapters)
            seen = set()
            for idx, ch in enumerate(data.get("chapters") or [], start=1):
                number = int(ch.get("gi") or idx)
                if number not in locked_set:
                    continue
                seen.add(number)
                for note in ch.get("notes") or []:
                    if "__ebook-locked" not in (note.get("content") or ""):
                        raise ValueError(
                            f"第 {number} 章 DATA 正文未 scrub，"
                            "拒绝产出泄漏付费正文的书（fail-closed）")
            if seen != locked_set:
                raise ValueError(
                    "锁定章节在 DATA 中缺失，拒绝产出（fail-closed）")

    if re.search(
        r"""<style\b[^>]*\bid\s*=\s*["']__commercialStyle["']""",
        html,
        re.IGNORECASE,
    ):
        raise ValueError("该 HTML 已包含商业化包装，请使用原始电子书重新打包")

    storage_id = make_storage_id(activation, book, buyer)

    if webhook:
        stat_js = make_stat_js()
        stat_notice = (
            '<p class="__ebook-stat-notice">'
            "本书启用了阅读统计，将上报买家标识、书名、"
            "阅读事件及阅读时长。"
            "</p>"
        )
    else:
        # 未启用统计时不生成网络请求、计时器和页面生命周期监听。
        stat_js = "function reportStat(ev, useBeacon) {}"
        stat_notice = ""

    replacements = {
        "BOOK_HTML": html_lib.escape(book, quote=True),
        "ACT": js_literal(activation.strip().lower()),
        "ACT_ALIAS": js_literal([c.lower() for c in alias_codes]),
        "LOCKED": js_literal(chapters),
        # 章节码永不明文进 HTML：遮罩模式只存 PBKDF2 校验器，
        # 真切割模式连校验器都不存（试解密验 MAC 即校验）。
        "CHAPTER_VERIFIERS": js_literal(
            {} if chapter_cipher else {
                num: make_code_verifier(code)
                for num, code in normalized_codes.items()
            }),
        "WEBHOOK": js_literal(webhook),
        "BUYER": js_literal(buyer),
        "BOOK": js_literal(book),
        "SIG": js_literal(sig.lower()),
        "STORAGE_ID": js_literal(storage_id),
        "MAX_ATTEMPTS": str(MAX_ATTEMPTS),
        "HEARTBEAT_MS": str(HEARTBEAT_MS),
        "STAT_NOTICE": stat_notice,
        "STAT_JS": stat_js,
        "CHAPTER_CIPHER": js_literal(chapter_cipher or {}),
        "HAS_CIPHER": "true" if chapter_cipher else "false",
        # DRM 库常驻注入：真切割解密要用，遮罩模式校验器验码也要用
        # （PBKDF2 纯 JS 实现，file:// 下 WebCrypto 不可用）。
        # __ENC__ 信封只在真切割模式注入，且只含公开派生参数。
        "DRM_BLOCK": (
            "<script>\n" + _read_drm_js(drm_js_path) + "\n</script>\n"
            + (
                "<script>window.__ENC__ = "
                + js_literal(drm_base_key)
                + ";</script>\n"
                if chapter_cipher and isinstance(drm_base_key, dict) else ""
            )
        ),
    }

    # 单次替换模板变量，避免买家或书名中出现占位符时被二次替换。
    def replace_token(match):
        name = match.group(1)

        if name not in replacements:
            raise ValueError(f"未知模板变量: {name}")

        return replacements[name]

    gate = re.sub(
        r"@@([A-Z_]+)@@",
        replace_token,
        GATE_TEMPLATE,
    )

    return BODY_RE.sub(
        lambda match: match.group(0) + "\n" + gate,
        html,
        count=1,
    )


def atomic_write_text(path, content):
    """先在目标目录写入临时文件，再使用 os.replace 原子替换。

    临时文件与目标文件位于同一目录，避免跨文件系统替换失败。
    发生异常时清理临时文件，保留原有目标文件。
    """
    target = os.path.abspath(os.fspath(path))
    directory = os.path.dirname(target)
    filename = os.path.basename(target)

    if not filename:
        raise ValueError("输出文件名不能为空")

    if not os.path.isdir(directory):
        raise ValueError(f"输出目录不存在: {directory}")

    tmp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=directory,
            prefix=f".{filename}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())

        os.replace(tmp_path, target)
        tmp_path = None

    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                print(
                    f"[警告] 临时文件清理失败: {tmp_path} ({exc})",
                    file=sys.stderr,
                )


def default_out_path(src):
    """生成默认输出路径，避免非 .html 扩展名导致覆盖原文件。"""
    root, ext = os.path.splitext(src)

    if ext.lower() in (".html", ".htm"):
        return root + "_商业版.html"

    return src + "_商业版.html"


def selftest():
    """执行离线自检，不读取电子书文件，不访问网络，不依赖第三方库。"""
    checks = 0

    def check(condition, message):
        nonlocal checks

        if not condition:
            raise AssertionError(message)

        checks += 1

    def expect_value_error(func, message):
        try:
            func()
        except ValueError:
            check(True, message)
        else:
            check(False, message)

    buyer = '测试买家 "张三" \\ 特殊字符\n</script> & \u2028\u2029'
    book = '测试书名《示例》 "A&B" </script><b>标题</b>'
    secret = "selftest-secret-仅用于离线自检"
    webhook = "https://example.com/stat?source=ebook&version=1"

    print("[自检] 开始离线自检……")

    # ---------- 激活码稳定性 ----------
    activation1 = make_activation(buyer, book, secret)
    activation2 = make_activation(buyer, book, secret)

    check(activation1 == activation2, "相同输入未生成稳定的激活码")
    check(
        bool(re.fullmatch(r"[0-9A-F]{12}", activation1)),
        "激活码格式错误",
    )

    expected_activation = hmac.new(
        secret.encode("utf-8"),
        f"{buyer}|{book}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:12].upper()

    check(
        activation1 == expected_activation,
        "激活码与旧版 HMAC 算法不兼容",
    )

    check(
        activation1 != make_activation(buyer + "2", book, secret),
        "更换买家后激活码未变化",
    )
    check(
        activation1 != make_activation(buyer, book + "2", secret),
        "更换书名后激活码未变化",
    )
    check(
        activation1 != make_activation(buyer, book, secret + "2"),
        "更换密钥后激活码未变化",
    )

    print("[自检] 激活码稳定性与兼容性通过")

    # ---------- 章节解锁码 ----------
    code2 = make_chapter_code(buyer, book, 2, secret)
    code3 = make_chapter_code(buyer, book, 3, secret)

    check(
        code2 == make_chapter_code(buyer, book, 2, secret),
        "章节解锁码不稳定",
    )
    check(code2 != code3, "不同章节使用了相同解锁码")
    check(code2 != activation1, "章节解锁码与整书激活码相同")
    check(
        bool(re.fullmatch(r"[0-9A-F]{12}", code2)),
        "章节解锁码格式错误",
    )
    check(
        code2 != make_chapter_code(buyer + "2", book, 2, secret),
        "章节解锁码未绑定买家",
    )

    check(
        parse_lock_chapters(" 3,2,2, 5, ") == [2, 3, 5],
        "章节号排序或去重错误",
    )
    check(parse_lock_chapters("") == [], "空章节配置解析错误")

    expect_value_error(
        lambda: parse_lock_chapters("0,2"),
        "未拒绝章节号 0",
    )
    expect_value_error(
        lambda: parse_lock_chapters("2,-3"),
        "未拒绝负章节号",
    )
    expect_value_error(
        lambda: parse_lock_chapters("2,abc"),
        "未拒绝非数字章节号",
    )

    print("[自检] 章节解锁码与章节参数解析通过")

    # ---------- 买家签名与安全字面量 ----------
    sig = make_stat_signature(buyer, book, secret)

    check(
        sig == make_stat_signature(buyer, book, secret),
        "统计身份签名不稳定",
    )
    check(
        bool(re.fullmatch(r"[0-9a-f]{64}", sig)),
        "统计签名格式错误",
    )
    check(
        sig != make_stat_signature(buyer + "2", book, secret),
        "统计签名未绑定买家",
    )
    check(
        sig != make_stat_signature(buyer, book + "2", secret),
        "统计签名未绑定书名",
    )
    check(
        json.loads(js_literal(buyer)) == buyer,
        "买家 JSON 字面量无法正确还原",
    )
    check(
        json.loads(js_literal(book)) == book,
        "书名 JSON 字面量无法正确还原",
    )
    check(
        "</script>" not in js_literal(buyer).lower(),
        "买家内容可能提前结束内联脚本",
    )
    check(
        "<" not in js_literal(book),
        "书名包含未转义的 HTML 敏感字符",
    )
    check(
        "\u2028" not in js_literal(buyer)
        and "\u2029" not in js_literal(buyer),
        "JavaScript 行分隔符未转义",
    )

    print("[自检] 买家签名与特殊字符处理通过")

    # ---------- webhook 基本校验 ----------
    check(
        validate_webhook("", resolve_dns=False) == "",
        "未启用统计时应允许空 webhook",
    )
    check(
        validate_webhook(webhook, resolve_dns=False) == webhook,
        "合法 HTTPS webhook 被错误拒绝",
    )
    check(
        validate_webhook(
            "http://example.com:8080/stat",
            resolve_dns=False,
        ) == "http://example.com:8080/stat",
        "合法 HTTP webhook 被错误拒绝",
    )

    invalid_webhooks = [
        "javascript:alert(1)",
        "file:///tmp/stat",
        "ftp://example.com/stat",
        "data:text/plain,hello",
        "//example.com/stat",
        "https://",
        "https://localhost/stat",
        "http://localhost.localdomain/stat",
        "https://internal.local/stat",
        "http://127.0.0.1/stat",
        "http://127.1/stat",
        "http://2130706433/stat",
        "http://10.0.0.1/stat",
        "http://172.16.0.1/stat",
        "http://192.168.1.1/stat",
        "http://169.254.169.254/stat",
        "http://0.0.0.0/stat",
        "http://[::1]/stat",
        "http://[fc00::1]/stat",
        "http://[fe80::1]/stat",
        "http://[::ffff:127.0.0.1]/stat",
        "https://user:password@example.com/stat",
        "https://example.com:99999/stat",
        "https://example.com/stat#fragment",
        "https://example.com/\nstat",
        " https://example.com/stat",
        "https://example.com\\@localhost/stat",
    ]

    for url in invalid_webhooks:
        expect_value_error(
            lambda url=url: validate_webhook(url, resolve_dns=False),
            f"未拒绝非法 webhook: {url!r}",
        )

    print("[自检] webhook 格式及非公网地址校验通过")

    # ---------- HTML 注入 ----------
    source = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>离线自检</title></head>
<BODY class="ebook" data-test="a>b">
<nav><h2>目录</h2></nav>
<main>
    <h1>第一章</h1>
    <p>第一章正文</p>
    <section>
        <h2>第二章</h2>
        <p>第二章受保护正文</p>
    </section>
    <section>
        <h1>第三章</h1>
        第三章纯文本正文
        <div><p>第三章受保护正文</p></div>
    </section>
    <h2>第四章</h2>
    <p>第四章公开正文</p>
</main>
</BODY>
</html>"""

    output = inject_gate(
        source,
        activation1,
        book,
        [2, 3],
        webhook,
        buyer=buyer,
        sig=sig,
        chapter_codes={2: code2, 3: code3},
        secret=secret,
    )

    required_fragments = [
        'id="__gate"',
        'id="__gateForm"',
        'id="__act"',
        'id="__gateMsg"',
        "var __ACT = " + js_literal(activation1.lower()),
        "var __LOCKED = [2,3]",
        "var __BUYER = " + js_literal(buyer),
        "var __BOOK = " + js_literal(book),
        "var __SIG = " + js_literal(sig),
        "var __WEBHOOK = " + js_literal(webhook),
        "var __MAX_ATTEMPTS = 5",
        "var __HEARTBEAT_MS = 30000",
        "function __unlock()",
        "function checkCode(options)",
        "activation_attempts",
        "错误次数已达上限，请联系卖家",
        "function installChapterLocks()",
        "querySelectorAll('h1,h2')",
        "function createChapterMask(state)",
        "function restoreChapter(state, code)",
        "function markChapterNode(node, state)",
        "data-ebook-chapter-locked",
        "__ebook-chapter-mask",
        "chapter_unlock",
        "var __CHAPTER_VERIFIERS =",
        "function __verifyChapterCode(number, code)",
        "function reportStat(ev, useBeacon)",
        "buyer: __BUYER",
        "sig: __SIG",
        "type: 'open'",
        "type: 'unlock'",
        "type: 'heartbeat'",
        "type: 'close'",
        "navigator.sendBeacon",
        "keepalive: !!useBeacon",
        "function elapsedSince(start, now)",
        "dur: elapsedSince(__openTs, now)",
        "activeDur: activeDuration(now)",
        "document.visibilityState",
        "visibilitychange",
        "sendHeartbeat('resume')",
        "__lastHeartbeatTs",
        "function stopHeartbeat()",
        "function scheduleHeartbeat()",
        "window.clearTimeout",
        "window.setTimeout",
        "pagehide",
        "pageshow",
        "DOMContentLoaded",
        "第一章正文",
        "第二章受保护正文",
        "第三章纯文本正文",
        "第四章公开正文",
    ]

    for fragment in required_fragments:
        check(
            fragment in output,
            f"HTML 注入缺少关键片段: {fragment!r}",
        )

    check(
        output.count('id="__gate"') == 1,
        "激活门被重复注入",
    )
    check(
        '<BODY class="ebook" data-test="a>b">' in output,
        "原始 body 属性被破坏",
    )
    check(
        output.index('id="__gate"') < output.index("第一章正文"),
        "激活门未注入到正文之前",
    )
    check(
        html_lib.escape(book, quote=True) in output,
        "激活门标题未进行 HTML 转义",
    )
    check(
        secret not in output,
        "签名密钥不应写入 HTML",
    )
    check(
        buyer not in output,
        "含特殊字符的原始买家字符串被直接写入 HTML",
    )
    check(
        output.lower().count("</script>") == 2,
        "用户输入导致内联脚本提前结束（应为 DRM 库 + 门脚本共 2 个）",
    )
    check(
        code2.lower() not in output.lower()
        and code3.lower() not in output.lower(),
        "章节解锁码明文写入了 HTML（P0-1）",
    )
    check(
        "setInterval(" not in output,
        "统计脚本仍在使用无条件 setInterval",
    )
    check(
        "Date.now()-window.__openTs||0" not in output,
        "仍然存在旧版时长计算表达式",
    )
    check(
        not re.search(r"@@[A-Z_]+@@", output),
        "HTML 模板存在未替换的占位符",
    )

    print("[自检] 激活门、章节锁和阅读统计关键片段通过")

    # ---------- 无统计、无章节模式 ----------
    plain_output = inject_gate(
        source,
        activation1,
        book,
        [],
        "",
        buyer=buyer,
        secret=secret,
    )

    check(
        "var __LOCKED = []" in plain_output,
        "空章节列表生成错误",
    )
    check(
        "navigator.sendBeacon" not in plain_output,
        "未配置 webhook 时不应生成 Beacon 请求",
    )
    check(
        "window.fetch(" not in plain_output,
        "未配置 webhook 时不应生成 fetch 请求",
    )
    check(
        "window.setTimeout(" not in plain_output,
        "未配置 webhook 时不应启动统计定时器",
    )
    check(
        'id="__gate"' in plain_output,
        "无统计模式下激活门缺失",
    )

    expect_value_error(
        lambda: inject_gate(
            "<html><head></head></html>",
            activation1,
            book,
            [],
            "",
            buyer=buyer,
            secret=secret,
        ),
        "缺少 body 的 HTML 未被拒绝",
    )

    expect_value_error(
        lambda: inject_gate(
            output,
            activation1,
            book,
            [],
            "",
            buyer=buyer,
            secret=secret,
        ),
        "未拒绝重复商业化包装",
    )

    expect_value_error(
        lambda: inject_gate(
            source,
            activation1,
            book,
            [],
            webhook,
            buyer="",
            secret=secret,
        ),
        "启用统计但缺少买家标识时未报错",
    )

    check(
        default_out_path("book.HTML") == "book_商业版.html",
        "大写 HTML 扩展名输出路径错误",
    )
    check(
        default_out_path("book.htm") == "book_商业版.html",
        "HTM 扩展名输出路径错误",
    )
    check(
        default_out_path("book") == "book_商业版.html",
        "无扩展名输入可能覆盖原文件",
    )

    print("[自检] 无统计模式、异常输入和默认输出路径通过")

    # ---------- P0-1：DATA 扫描 / scrub fail-closed / 章节码绑定 ----------
    import base64 as _b64
    import ebook_drm as _drm

    def _book_html(chapters):
        data = {"date": "2026-12-23", "total": len(chapters),
                "chapters": chapters}
        return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"></head>"
                "<body><main></main><script>const DATA = "
                + json.dumps(data, ensure_ascii=False)
                + ";\nconst N = DATA.chapters.length;</script></body></html>")

    # 正文含 `};` 与转义引号：旧非贪婪正则会在此截断
    tricky = _book_html([
        {"gi": 1, "name": "第一章", "notes": [{"content": "<p>免费 }; 正文</p>"}]},
        {"gi": 2, "name": "第二章", "notes": [
            {"content": '<p>付费 SECRET-MARK }; \"引号\" 与 } 括号</p>'}]},
        {"gi": 3, "name": "第三章", "notes": [{"content": "<p>尾章 TAIL-MARK</p>"}]},
    ])
    parsed = _extract_data(tricky)
    check(parsed is not None and len(parsed["chapters"]) == 3,
          "DATA 含 }; 时被截断解析")
    check("TAIL-MARK" in parsed["chapters"][2]["notes"][0]["content"],
          "DATA 截断后尾章丢失")

    ch_code = make_chapter_code(buyer, book, 2, secret)
    envelope, cipher = build_chapter_cipher(
        tricky, [2], buyer, book, chapter_codes={2: ch_code})
    check(envelope["v"] == 2 and "2" in envelope["chapters"],
          "真切割信封不是 v2")
    check(ch_code.lower() not in json.dumps(envelope).lower(),
          "章节解锁码进了 __ENC__ 信封")
    expect_value_error(
        lambda: build_chapter_cipher(tricky, [2], buyer, book),
        "无章节码仍能真切割加密（应 fail-closed）",
    )
    meta = envelope["chapters"]["2"]
    good_base = _drm.chapter_base_key(
        buyer, book, meta["ctx"], _b64.b64decode(meta["salt"]),
        envelope["iter"], unlock_code=ch_code)
    check("SECRET-MARK" in _drm.decrypt_chapter(cipher[2], good_base, 2),
          "对码解不出付费章节")
    wrong_base = _drm.chapter_base_key(
        buyer, book, meta["ctx"], _b64.b64decode(meta["salt"]),
        envelope["iter"], unlock_code="000000000000")
    try:
        _drm.decrypt_chapter(cipher[2], wrong_base, 2)
        check("错码解不开付费章节", False)
    except Exception:
        check("错码解不开付费章节", True)
    # 只拿信封明文参数按旧法（无码）派生，必须解不出
    legacy_base = _drm.derive_key(buyer, book, meta["ctx"],
                                  _b64.b64decode(meta["salt"]), envelope["iter"])
    try:
        _drm.decrypt_chapter(cipher[2], legacy_base, 2)
        check("无码旧法解不开付费章节", False)
    except Exception:
        check("无码旧法解不开付费章节", True)

    scrubbed = scrub_data_payload(tricky, [2])
    check("SECRET-MARK" not in scrubbed, "scrub 后付费正文仍在 HTML 里")
    check("免费" in scrubbed and "TAIL-MARK" in scrubbed,
          "scrub 误伤免费/尾章正文")
    check("__ebook-locked" in scrubbed, "scrub 后缺锁定占位符")

    # DATA 损坏 / 缺失 / 锁定章不存在：一律抛错，不许返回原文
    expect_value_error(
        lambda: scrub_data_payload(
            "<html><body><script>const DATA = {\"chapters\": [};</script>"
            "</body></html>", [2]),
        "DATA 损坏时 scrub 未 fail-closed",
    )
    expect_value_error(
        lambda: scrub_data_payload(
            "<html><body><p>无 DATA</p></body></html>", [2]),
        "无 DATA 时 scrub 未 fail-closed",
    )
    expect_value_error(
        lambda: scrub_data_payload(tricky, [99]),
        "锁定章不存在时 scrub 未 fail-closed",
    )
    expect_value_error(
        lambda: _extract_data(
            "<script>const DATA = {\"a\": \"未闭合};</script>"),
        "DATA 不配平时未抛错",
    )

    # 真切割整包：付费正文与章节码都不在产物里，信封在
    cut_html = inject_gate(
        scrubbed, activation1, book, [2], "",
        buyer=buyer, secret=secret,
        chapter_codes={2: ch_code},
        chapter_cipher=cipher, drm_base_key=envelope,
    )
    check("SECRET-MARK" not in cut_html, "真切割产物泄漏付费正文")
    check(ch_code.lower() not in cut_html.lower(),
          "真切割产物内嵌章节解锁码明文")
    check("window.__ENC__" in cut_html, "真切割产物缺 __ENC__ 信封")
    check("var __HAS_CIPHER = true" in cut_html, "真切割标志未置真")
    # 未 scrub 就注入必须被拒
    expect_value_error(
        lambda: inject_gate(
            tricky, activation1, book, [2], "",
            buyer=buyer, secret=secret,
            chapter_codes={2: ch_code},
            chapter_cipher=cipher, drm_base_key=envelope,
        ),
        "未 scrub 的 DATA 仍能注入真切割（应 fail-closed）",
    )
    print("[自检] P0-1 DATA 扫描/scrub/章节码绑定通过")
    print(f"[OK] 离线自检全部通过，共 {checks} 项检查")
    print("[说明] 自检验证 Python 逻辑和 HTML 关键片段，不执行浏览器 JS。")

    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="电子书商业化包装：激活码锁书、章节解锁、阅读统计",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python commercialize.py ebook.html "
            "--buyer 买家ID --book 书名 --secret 自定义密钥 "
            "--lock-chapters 2,3 "
            "--webhook https://example.com/stat "
            "--out 商业版.html\n\n"
            "  python commercialize.py --selftest"
        ),
    )

    # 使用可选位置参数，确保 --selftest 不依赖任何外部文件。
    ap.add_argument(
        "src",
        nargs="?",
        help="md2ebook 生成的电子书 HTML",
    )
    ap.add_argument(
        "--buyer",
        default=None,
        help="买家ID",
    )
    ap.add_argument(
        "--buyer-name",
        default="",
        help="买家姓名/邮箱别名；与 --buyer 同时给出时，两种绑定算出的码都能开这本书",
    )
    ap.add_argument(
        "--buyer-id",
        default="",
        help="买家ID别名；用于兼容订单侧按 buyer_id 发码的历史订单",
    )
    ap.add_argument(
        "--book",
        default=None,
        help="书名",
    )
    ap.add_argument(
        "--secret",
        default=os.environ.get("EBOOK_ACT_SECRET", DEFAULT_SECRET),
        help="激活码、章节解锁码和统计签名密钥（也可用环境变量 EBOOK_ACT_SECRET）",
    )
    ap.add_argument(
        "--lock-chapters",
        default="",
        help=("逗号分隔的需解锁章号，例如 2,3,5。"
              "注意：章号是书内记录序号，# 和 ## 标题都算一章，"
              "所以「2」可能是某个 ## 小节而不是第二章。"
              "拿不准就先跑 --list-chapters 看真实章号，或用 --lock-titles 按名字锁"),
    )
    ap.add_argument(
        "--lock-titles",
        default="",
        help=("按章节名锁定，分号分隔，支持只写前半段，例如 "
              "\"第二章 用 AI 搭团队;第三章 收款与交付\"。"
              "比 --lock-chapters 更不容易锁错章，推荐用这个"),
    )
    ap.add_argument(
        "--list-chapters",
        action="store_true",
        help="只列出这本书的真实章节（章号 + 标题 + 字数）后退出，用来确认该锁哪几章",
    )
    ap.add_argument(
        "--webhook",
        default="",
        help="阅读统计上报地址（可选，仅支持 HTTP(S) 公网地址）",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="商业版 HTML 输出路径",
    )
    ap.add_argument(
        "--drm-cut",
        action="store_true",
        help="真切割模式：把锁定章节正文从 HTML 里彻底删除换成密文（推荐，防 Ctrl+U）",
    )
    ap.add_argument(
        "--selftest",
        action="store_true",
        help="执行离线自检，无需提供电子书、买家或书名",
    )

    args = ap.parse_args(argv)

    if args.selftest:
        try:
            return selftest()
        except Exception as exc:
            print(f"[自检失败] {exc}", file=sys.stderr)
            return 1

    if not args.src:
        ap.error("请提供电子书 HTML 文件路径 src")

    # --list-chapters 是**只读查询**：看这本书有哪些章、各多少字，好决定锁哪几章。
    # 它不需要买家ID/书名/密钥，因此必须排在那些校验之前并直接返回。
    # 早期版本把它放在校验之后，导致「先列章再决定锁谁」这条最常用的命令直接报错。
    if args.list_chapters:
        try:
            with open(args.src, "r", encoding="utf-8-sig", newline="") as probe_file:
                probe_html = probe_file.read()
        except OSError as exc:
            ap.error(f"无法读取电子书文件：{exc}")
        try:
            rows = list_chapters(probe_html)
        except ValueError as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 1
        if not rows:
            print("[错误] 这本书里没找到章节数据", file=sys.stderr)
            return 1
        probe_title = (
            args.book.strip()
            if (args.book and args.book.strip())
            else os.path.splitext(os.path.basename(args.src))[0]
        )
        print(f"《{probe_title}》共 {len(rows)} 章：")
        print(f"{'章号':<6}{'字数':<8}标题")
        for number, name, chars in rows:
            print(f"{number:<6}{chars:<8}{name}")
        print(
            "\n锁哪几章用：--lock-chapters 章号,章号"
            " 或 --lock-titles \"章节名;章节名\"（推荐后者，不易锁错）"
        )
        return 0

    if args.buyer is None or not args.buyer.strip():
        ap.error("必须提供非空的 --buyer 买家ID")

    if args.book is None or not args.book.strip():
        ap.error("必须提供非空的 --book 书名")

    if not args.secret or not args.secret.strip():
        ap.error("--secret 密钥不能为空")

    if args.out is not None and not args.out.strip():
        ap.error("--out 输出路径不能为空")

    try:
        # 章号/标题的解析要读 HTML 才知道真实章节，所以这里只解析格式，
        # 真正的 resolve_lock_targets() 在读到文件之后做。
        lock = parse_lock_chapters(args.lock_chapters)
        lock_titles = [
            t.strip() for t in (args.lock_titles or "").split(";") if t.strip()
        ]
        # 不加 --lock-chapters/--lock-titles 时只做水印+激活门，不锁章，属合法用法。
        # 早期版本在这里 ap.error 强制要求锁章，把「只加水印」的普通打包也挡住了。
        if not lock and not lock_titles and not args.list_chapters and args.drm_cut:
            ap.error("--drm-cut 必须配 --lock-chapters 或 --lock-titles，否则没有章节可切割")
        webhook = validate_webhook(
            args.webhook,
            resolve_dns=not os.environ.get("EBOOK_ALLOW_LOCAL_WEBHOOK"),
        )
    except ValueError as exc:
        ap.error(str(exc))

    out_path = args.out or default_out_path(args.src)

    if os.path.normcase(os.path.realpath(args.src)) == os.path.normcase(
        os.path.realpath(out_path)
    ):
        ap.error("输出文件不能与原始电子书相同，请通过 --out 指定其他路径")

    if args.secret == DEFAULT_SECRET or not args.secret:
        print(
            "[错误] 未指定激活码密钥。\n"
            "  内置默认密钥已移除：它会被所有拿到本脚本的人算出任意买家的激活码。\n"
            "  请二选一：\n"
            "    export EBOOK_ACT_SECRET='<你的随机密钥>'   # 推荐，不落命令行历史\n"
            "    --secret '<你的随机密钥>'\n"
            "  生成一个：python -c \"import secrets;print(secrets.token_urlsafe(32))\"",
            file=sys.stderr,
        )
        sys.exit(2)

    if webhook and webhook.lower().startswith("http://"):
        print(
            "[警告] 当前 webhook 使用明文 HTTP，建议改用 HTTPS 保护买家信息。",
            file=sys.stderr,
        )

    try:
        with open(args.src, "r", encoding="utf-8-sig", newline="") as src_file:
            source_html = src_file.read()

        # 章号/标题解析：必须在读到 HTML 之后做（--lock-titles 要匹配书里的章节名）。
        # 注：--list-chapters 已在参数校验之前只读早退，不在这里处理。
        if lock or lock_titles:
            lock = resolve_lock_targets(source_html, lock, lock_titles)

        activation = make_activation(
            args.buyer,
            args.book,
            args.secret,
        )

        sig = make_stat_signature(
            args.buyer,
            args.book,
            args.secret,
        )

        chapter_codes = {
            chapter: make_chapter_code(
                args.buyer,
                args.book,
                chapter,
                args.secret,
            )
            for chapter in lock
        }

        # 真切割：把锁定章节正文从 HTML 里彻底删掉换成密文。
        # 默认关闭是历史遗留问题——CLI 从来没传过 chapter_cipher/drm_base_key，
        # 导致「锁定章节」一直只是遮罩，正文是明文，Ctrl+U 直接拿走。
        # 现在 --drm-cut 显式开启。
        _cipher = None
        _base_key = None
        if getattr(args, "drm_cut", False):
            if not lock:
                print("[警告] --drm-cut 需要配合 --lock-chapters 才有意义，已忽略",
                      file=sys.stderr)
            else:
                # 顺序绝对不能反（这里踩过致命坑）：
                #   ✗ 先 scrub 再 build → build 从已被清空的 DATA 里取正文，
                #     加密到的是「本章为付费内容」那句占位符本身，
                #     读者输对章节码解出来还是占位符，正文永久丢失。
                #   ✓ 先 build（从原始 DATA 取真实正文加密）再 scrub（清掉明文）。
                _base_key, _cipher = build_chapter_cipher(
                    source_html, lock, args.buyer, args.book,
                    chapter_codes=chapter_codes,
                )
                source_html = scrub_data_payload(source_html, lock)
                # 这里只打印「已加密」，不打印 [OK]：真正的校验在 inject_gate 里，
                # 校验不过会抛错并退出 1。提前打 [OK] 会让人以为已经成功，
                # 实测出现过「[错误] 缺 __ENC__」紧跟「[OK] 真切割」的误导输出。

        output_html = inject_gate(
            source_html,
            activation,
            args.book,
            lock,
            webhook,
            buyer=args.buyer,
            sig=sig,
            chapter_codes=chapter_codes,
            secret=args.secret,
            buyer_name=getattr(args, "buyer_name", ""),
            buyer_id=getattr(args, "buyer_id", ""),
            chapter_cipher=_cipher,
            drm_base_key=_base_key,
        )

        atomic_write_text(out_path, output_html)

        if _cipher:
            # 只有整本书真的写盘成功后才报真切割结果，避免假 OK。
            print(f"[OK] 真切割：{len(_cipher)} 个章节正文已加密移除")

    except UnicodeDecodeError as exc:
        print(
            f"[错误] 无法按 UTF-8 读取电子书: {exc}",
            file=sys.stderr,
        )
        return 1

    except (OSError, ValueError, TypeError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    print(f"[OK] 商业版: {out_path}")
    print(f"[OK] 买家: {args.buyer}")
    print(f"[OK] 书名: {args.book}")
    print(f"[OK] 激活码: {activation}")

    if lock:
        print(f"[OK] 锁定章节: {lock}")

        for chapter in lock:
            print(f"[OK] 第 {chapter} 章解锁码: {chapter_codes[chapter]}")

    if webhook:
        print(f"[OK] 统计上报: {webhook}")
        print(f"[OK] 买家统计签名: {sig}")
        print(f"[OK] 可见页面心跳间隔: {HEARTBEAT_MS // 1000} 秒")

    print(f"[OK] 激活码及章节码尝试次数上限: {MAX_ATTEMPTS} 次")

    return 0


if __name__ == "__main__":
    sys.exit(main())
