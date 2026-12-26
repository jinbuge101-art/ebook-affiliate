# 部署与上线检查清单

> 这份文档的每一条都来自实测或审计打回，不是抄模板。
> **红线：不许把后台裸 HTTP 暴露到公网。** 没有 TLS 就收钱，等于把客户密码和订单明文广播。

---

## 一、能不能上线收钱：先过这道闸

Muse01（外部审计）的结论，我认同并抄在这里：

> 代码侧阻断基本清完；能不能上线收钱现在卡在合规与部署（HTTPS/分账/实名），不在代码。
> 小规模熟人试运行可，公网规模化收钱等合规闭环。

### 上线闸门（缺一条就别开公网）

| # | 项 | 判据 | 谁负责 |
|---|---|---|---|
| 1 | TLS | 公网入口只有 443，HTTP 全部 301 跳转；证书有效期 > 30 天 | 部署 |
| 2 | 后台不直连公网 | `admin_console.py` 只绑 `127.0.0.1`，外部只能经反代 | 部署 |
| 3 | 分销合规 | 三级 45% 的话术不得出现「拉人头」「发展下线」；分销员实名 + 协议 + 个税代扣 | 业务 |
| 4 | 资金合规 | 收款走持牌机构分账，**不碰资金池**（二清风险） | 业务 |
| 5 | 备份 | 启动日志出现「自动备份已启用」；备份目录在另一块盘 | 部署 |
| 6 | 密钥 | `EBOOK_ACT_SECRET` / `EBOOK_PAY_SECRET` / `EBOOK_ORDER_TOKEN` 全部随机生成，不是默认值 | 部署 |

第 3、4 条代码解决不了。**规模越大越要先做**，不是等出事再补。

---

## 二、最小可用部署（单机 + 反代）

### 0. 默认路径（推荐先跑通这条）

```bash
python start.py            # 本机：https://127.0.0.1:8902 后台 / :8901 订单
# 或
docker compose up -d       # 端口默认只绑宿主机 127.0.0.1
```

`start.py` 已接齐后端门禁：后端只绑回环内部端口，8902/8901 是 TLS 终结
反代（注入固定 Host/Origin、`X-Forwarded-Proto=https`、`X-Real-IP`，
`EBOOK_TRUSTED_PROXIES` 含 127.0.0.1）；首启自动生成 .env 密钥、自签证书、
TOTP 绑定（`secrets/totp-enroll.txt`，录入验证器后删除）与在线激活/内容
密钥。正式域名：设 `ADMIN_ORIGIN`/`EBOOK_READER_ORIGIN` + 真证书
`EBOOK_TLS_CERT`/`EBOOK_TLS_KEY`，或在宿主机 Caddy/nginx 反代到
127.0.0.1:8901/8902。compose 备份在独立卷 `ebook-backups`。
阅读统计报表/查询/上报共用 `EBOOK_STAT_TOKEN` 鉴权，CORS 默认关闭
（`EBOOK_STAT_CORS_ORIGINS` 白名单）；`create-order` 默认限流
10/IP/分、5/buyer/分、300/全局/分（环境变量可调）。

下面 1–4 节是绕过启动器、手工直跑后端的等价接线（排障时对照）。

### 1. 起后台（只绑本机）

```bash
export EBOOK_ACT_SECRET="$(openssl rand -hex 32)"
export EBOOK_PAY_SECRET="$(openssl rand -hex 32)"
export EBOOK_ORDER_TOKEN="$(openssl rand -hex 32)"
export ADMIN_PASSWORD="<强口令，别用默认>"
# ↓↓ 手工直跑（走反代）时必须这两行，缺了后台请求全线 403 ↓↓
export ADMIN_ORIGIN="https://admin.example.com"   # 后台只认这个 Host；不填=默认只接受 127.0.0.1:8931
export EBOOK_TRUSTED_PROXIES="127.0.0.1"          # 只有列出的来源 IP 发来的 X-Forwarded-Proto 才被信任（判定 https 用）

python converters/admin_console.py \
  --aff-db    /data/ebook/aff.db \
  --orders-db /data/ebook/orders.db \
  --settings-db /data/ebook/admin_settings.db \
  --backup-dir  /backup/ebook \
  --backup-keep 20 \
  --port 8931
```

启动日志必须看到这行，否则备份没生效：

```
自动备份已启用：每 24 小时一次，保留 20 份
```

### 2. 反代加 TLS（Caddy，最省事）

`Caddyfile`：

```
admin.example.com {
    reverse_proxy 127.0.0.1:8931
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options "nosniff"
        X-Frame-Options "DENY"
        Referrer-Policy "no-referrer"
    }
}
```

Caddy 自动申请并续期证书。**不要**把 `8931` 在防火墙放开。
`X-Forwarded-Proto` 由 Caddy 默认注入（nginx 节已显式 `proxy_set_header`），配合上面
`EBOOK_TRUSTED_PROXIES=127.0.0.1` 才能被后台采信为 https。

### 3. nginx 版本（如果已有 nginx）

```nginx
server {
    listen 80;
    server_name admin.example.com;
    return 301 https://$host$request_uri;   # HTTP 一律跳走，不许裸奔
}

server {
    listen 443 ssl http2;
    server_name admin.example.com;

    ssl_certificate     /etc/letsencrypt/live/admin.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/admin.example.com/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;

    location / {
        proxy_pass http://127.0.0.1:8931;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;   # 后台靠这个判断是否 HTTPS
    }
}
```

### 4. 验收（部署完立刻跑，别等出事）

```bash
# 必须 301 到 https，不能返回 200
curl -sI http://admin.example.com | head -1

# 证书有效期
echo | openssl s_client -servername admin.example.com \
  -connect admin.example.com:443 2>/dev/null | openssl x509 -noout -dates

# 安全头必须齐全
curl -sI https://admin.example.com | grep -iE 'strict-transport|x-content-type|x-frame|referrer'

# 后台端口不许从公网可达（应当超时/拒绝）
curl -m 5 -sI http://<公网IP>:8931 && echo "危险：后台裸奔" || echo "OK：后台不可达"
```

---

## 三、出书与交付

```bash
# 1. Markdown 出书（--out 写 .html 就是成品文件，写目录就自动命名）
python md2ebook.py 书稿.md --title "书名" --author "作者" --out 书.html

# 2. 商业化打包（加密付费章 + 激活门）
python converters/commercialize.py 书.html \
  --buyer "u_1001" --buyer-name "买家姓名" \
  --book "书名" --secret "$EBOOK_ACT_SECRET" \
  --lock-chapters 2,3 --drm-cut \
  --out 商业版.html
```

**`--drm-cut` 必须加。** 不加的话锁定章节只是 CSS 遮罩，正文以明文躺在 `const DATA` 里，
Ctrl+U 搜一下就拿走整章 —— 付费书等于没锁。

加了之后：锁定章节正文从 HTML 里彻底删除，只剩密文；读者输章节解锁码才在浏览器端解密。

**`--buyer` 和 `--buyer-name` 都给**：两种绑定算出的码都会写进书里，买家拿哪个都能开。
只给一个也行——v1.0.3 起订单服务会直接读你书里写死的码，不会猜错。

### 商品配置（订单服务靠它找书）

`books.json`：

```json
{
  "书名": {
    "title": "书名",
    "amount_cents": 9900,
    "description": "一句话简介",
    "file": "商业版.html"
  }
}
```

注意字段是 **`file`** 不是 `filename`（写错了会被静默读成空，然后按 `<书名>.html` 找文件，找不到就 404）。

```bash
export EBOOK_BOOKS_FILE=/data/ebook/books.json
export EBOOK_BOOK_DIR=/data/ebook/books
```

---

## 四、验收：怎么确认这套东西真能收钱

**别信任何自检声明，跑端到端。** 在项目根目录：

```bash
python verify/verify_affiliate.py     # 12/12
python verify/verify_money.py         # 5/5
python verify/verify_concurrency.py   # 4/4
python verify/e2e_orders.py           # 21/21
python verify/e2e_admin.py            # 23/23
python verify/final_unlock.py         # 10/10  ← 真起浏览器输码
python verify/e2e_drm_cut.py          # 16/16  ← 真切割防泄漏
```

`final_unlock` 和 `e2e_drm_cut` 是唯一两条「真跑用户动作」的测试：
真打包 → 真起订单服务 → 真支付回调 → 真 Playwright 输码 → 确认书真的打开了/真的锁住了。

**如果只跑两条，就跑这两条。** 其他测试都可能在「同一套假设」下假绿——这个项目已经因此连续两版误判「已修复」。

---

## 五、日常运维

### 备份

自动：每 24 小时一次，保留 20 份，写 `backup_log` + `audit`。
手动：后台「创建备份」，或 `POST /api/backups/create`。

**备份目录必须和数据库不在同一块盘。** 同一块盘坏了，备份和原件一起没。

### 恢复

后台 `/api/backups/restore`，或：

```bash
sqlite3 /data/ebook/orders.db ".restore /backup/ebook/backup_XXXX/orders.db"
```

恢复前先停服务，否则 WAL 会打架。

### 配置体检

后台首页顶部有状态条，五项：可售书目、收款码、佣金比例、订单库、支付密钥。
显示「N 项会挡住成交」就点开看是哪项。未登录访问 `/api/selfcheck` 返回 401（正常）。

### 端口被占

```
[ABORT] 端口 18903 已被占用
```

这是**故意的**。曾经有个 6 月遗留的 `ebook_stat_server.py` 占着端口，测试连到旧进程上，21 项全 404，看起来像代码全坏了，实际是连错对象。现在被占直接退出，不静默连别人的服务。

查占用者：

```bash
# Windows
netstat -ano | findstr :18903
# Linux
ss -lptn 'sport = :18903'
```

---

## 六、已知限制（别指望它做）

| 限制 | 说明 |
|---|---|
| 无异地容灾 | 自动备份只在本机另一目录。异地副本需部署方自己同步（rsync/S3） |
| 无 RBAC | 后台只有单一口令，没有角色权限。多人运营需前置 SSO 或自己加 |
| 无微信支付直连 | 需持牌分账机构，代码里没有自研 SDK |
| 激活码无吊销 | 码一旦发出无法作废。退款时靠订单状态拦下载，不拦已下载的书 |
| 无发票/税务 | 分销员个税需业务侧处理 |

---

## 七、这份文档的来历

每条都对应一次真实踩坑：

- 「不许裸 HTTP」→ 后台曾只绑 127.0.0.1 但部署文档没写死，容易被反代成公网
- 「字段是 `file` 不是 `filename`」→ 我自己写错过，被静默读成空字符串
- 「端口被占就 ABORT」→ 6 月遗留进程占 18903，21 项全 404
- 「只跑 final_unlock」→ 连续两版「修了但没修透」，都是被这条测试打出来的
- 「备份目录另一块盘」→ 同盘备份等于没备份

License: MIT
