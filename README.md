# 出书工作室 · ebook-studio

把原始素材变成**能卖的 HTML 电子书**：出书 → 加密交付 → 收款 → 分钱，一条链路跑完。

> 交付物是**单文件 HTML 电子书**（同屏/多屏同步滚动、全文搜索、目录、高亮、问答、朗读），
> 不是 PDF。PDF 做不到这些交互，所以不做成主格式。

---

## 一、5 分钟上手

### Windows

```
1. 装 Python 3.10+（安装时勾选 "Add Python to PATH"），再 `pip install -r requirements.txt`
2. 双击 启动.bat（或 `python start.py`）
3. 浏览器自动打开 https://127.0.0.1:8902（自签证书警告点继续）；
   先按数据目录 `secrets/totp-enroll.txt` 把 TOTP 绑定加进验证器 App 并删除该文件，
   再用 .env 里的 ADMIN_PASSWORD + 验证器 6 位码登录
```

### Linux / macOS / Docker

```bash
# 本机（默认仅本机可达，后端只绑回环，入口是 TLS 反代）
./start.sh

# 或 Docker（.env 可选：不提供时密钥在数据卷 /data/.env 自动生成）
docker compose up -d
open https://127.0.0.1:8902
# 密码与 TOTP 绑定：docker compose exec app sh -c 'grep ADMIN_PASSWORD /data/.env; cat /data/secrets/totp-enroll.txt'
# 两个端口默认只发布到宿主机 127.0.0.1，后台不裸暴露；公网部署见 DEPLOYMENT.md
```

第一次启动会自动完成这些事，**不需要你设任何环境变量**：

| 自动做的事 | 说明 |
|---|---|
| 生成 `.env` | 6 把随机密钥（管理员密码、支付验签、激活码签名、订单令牌、正文加密、统计令牌） |
| 接齐安全门禁 | 自签 TLS 证书、TOTP 首次绑定、在线激活/内容密钥、固定 Origin 与可信回环代理；后端只绑回环，8902/8901 为 TLS 反代入口 |
| 建数据目录 | 默认 `~/.ebook-studio/`（books / backups / output 子目录） |
| 生成 `books.json` | 从 `books.example.json` 复制，改成你的书名价格即可 |
| 体检 | 6 组检查，缺什么直接告诉你装哪一条 |
| 拉起服务 | 后台 https://127.0.0.1:8902 + 订单 https://127.0.0.1:8901，等 HTTPS 健康检查通过后开浏览器 |

单独跑体检：

```bash
python scripts/doctor.py        # 只体检
python scripts/doctor.py --fix  # 缺的目录和配置自动补齐
```

---

## 二、跑通第一单（4 步）

| 步骤 | 在哪做 | 做什么 |
|---|---|---|
| ① 上传你的书 | 把 HTML 放进 `~/.ebook-studio/books/` | 在 `books.json` 里写书名、价格（`amount_cents` 单位是**分**，99 元 = 9900）、文件名 |
| ② 传收款码 | 后台「💰 收款码直收」 | 传微信/支付宝收款码图片，**不需要商户号、不需要营业执照、零费率** |
| ③ 建分销员 | 后台「分销员管理」 | 填名字，系统生成推广码 |
| ④ 发链接 | 复制推广链接 | `https://你的地址:8901/buy?book=书名&ref=推广码`（正式域名部署设 `EBOOK_READER_ORIGIN`，见 `.env.example`） |

买家侧流程：打开链接 → 填邮箱/昵称 → 点「生成订单号」→ 扫码付款（备注填订单号后 6 位）
→ 点「我已付款」→ 你在后台点「确认收款」→ 订单转 `paid`、激活码自动生成、佣金自动计算。

---

## 三、模块清单

### 出书链路

| 输入 | 转换器 | 说明 |
|---|---|---|
| Markdown | `md2ebook.py` | 主链路，单文件 HTML |
| Word / PDF / EPUB | `converters/doc2md.py` | 需 pandoc / pdftotext |
| 音频 / 视频 | `converters/audio2book.py` | 需转录器 |
| 微信群聊 | `converters/chat2book.py` | 群记录成书 |
| 公众号合集 | `converters/gzh2book.py` | 文章合集成书 |

### 增强与输出

| 功能 | 脚本 | 依赖 |
|---|---|---|
| AI 摘要 / 导读 / 复习卡 | `converters/ai_enhance.py` | 任一 OpenAI 兼容接口（`EB_API`） |
| 听书版（分章 mp3 + 播放器） | `converters/tts2book.py` | `edge-tts` |
| 激活码锁书 + 章节付费 + 阅读统计 | `converters/commercialize.py` | 无 |
| EPUB / PDF / 连载推文 | `converters/exporters.py` | pandoc + wkhtmltopdf（PDF 可选） |

### 售卖链路

| 模块 | 文件 | 作用 |
|---|---|---|
| 订单服务 | `converters/ebook_orders.py` | 下单、支付回调、下载签名、发书 |
| 收款码直收 | `converters/pay_qr.py` | 卖家传码 → 买家扫码 → 卖家确认 → 出书 |
| 分销结算 | `converters/ebook_affiliate.py` | 两级佣金、整数分、幂等、提现台账 |
| 后台管理 | `converters/admin_console.py` | 9 个页面 + 2FA + 备份 + CSV 导出 |
| 加密交付 | `converters/ebook_drm.py` + `.js` | ChaCha20 正文加密 + HMAC 水印，`file://` 可用 |
| 渲染模板 | `ebook_tpl.py` | CSS/JS/HTML 三套模板内置，不依赖外部文件 |

---

## 四、防转售（四层，已实测）

| 层 | 做法 | 防什么 |
|---|---|---|
| 1 | 正文 ChaCha20 加密，密钥按 `买家|订单|指纹` PBKDF2 派生 | 直接转发文件给别人打不开 |
| 2 | 付费章节**真切割**：锁定章节正文不进产物，只留密文 | Ctrl+U 看不到付费内容 |
| 3 | 章节密钥按章派生 `sha256(baseKey + "|chapter|" + N)` | 泄露一章不连累整本 |
| 4 | HMAC-SHA256 隐形水印（meta + 不可见 div） | 泄露后能定位到哪个买家 |

**边界要说清**：水印是隐形的，能**定位泄露源**，但不能**阻止复制**。前端锁不是 DRM，
销售材料里别写成 DRM。

---

## 五、自检

```bash
python run_tests.py
```

10 个模块、229 项检查，任何一项失败退出码非 0。

| 模块 | 项数 |
|---|---|
| 渲染模板 | 31 |
| DRM 加密 | 24 |
| 付费门与章节切割 | 129 |
| 分销引擎 | 25 |
| 订单服务 | 21 |
| 后台管理 | 27 |
| 收款码直收 | 25 |
| 后台运维 | 29 |
| 后台支付 | 33 |
| 后台安全 | 35 |

---

## 六、坑位记录（弯路全记）

1. **`.env` 路径必须用正斜杠** — 写 `C:\Users\...`，被 shell 的 `source` 加载时反斜杠被当转义符吃掉，变成 `C:Usersadmin...`，报 `[Errno 2]`。`start.py` 写入时已自动转换。
2. **模板不能再依赖外部文件** — 原来按固定相对路径 import 开发机上的 `intensivecolearn_book.py`，换机器连 `--help` 都崩。已内置为 `ebook_tpl.py`。
3. **确认收款必须是一个事务** — 分两步（`confirm_paid` + `sync_order_status`）时，中间失败就是「钱收了、书没出」。现在是 `fulfill_order()` 单事务：确认 + 转 paid + 出激活码。
4. **激活码算法只能有一份** — `pay_qr` 必须调用 `ebook_orders.make_activation`，自己另写一套会导致买家拿到的码在阅读器里验不过。
5. **中文字体必须装** — Docker 里不装 `fonts-noto-cjk`，导出 PDF 全是方块。
6. **MSYS 路径**：传给 Windows 程序（pandoc / wkhtmltopdf / pdftotext / ffmpeg）必须 `D:/` 原生路径，`/d/` 会失败。
7. **本地模型互斥锁**：`ai_enhance` 会取锁，占用时退出（≤14B）。
8. **后台单线程会冻死**：已改 `ThreadingHTTPServer` + 1MB body 上限 + 30s 超时。
9. **`ADMIN_PASSWORD` 无默认值**：缺失直接退出（fail-closed），不给弱默认。
10. **加密模式缺参数直接 exit 2**：`--buyer` / `--order` / 密钥任一缺失都不出书。

---

## 七、环境变量

见 `.env.example`。必填 5 个，`start.py` 自动生成：

| 变量 | 用途 |
|---|---|
| `ADMIN_PASSWORD` | 后台登录密码 |
| `EBOOK_PAY_SECRET` | 支付回调验签 |
| `EBOOK_ACT_SECRET` | 激活码 / 统计签名 |
| `EBOOK_ORDER_TOKEN` | 订单查询与下载签名 |
| `EBOOK_DRM_SECRET` | 正文加密主密钥 |
| `EBOOK_STAT_TOKEN` | 阅读统计报表/查询/上报令牌（报表无令牌返回 401） |

可选：`EBOOK_DATA_DIR`、`EBOOK_BOOKS_FILE`、`EBOOK_BOOK_DIR`、`EBOOK_AFF_DB`、
`EBOOK_SETTINGS_DB`、`EBOOK_BACKUP_DIR`、`EBOOK_HOLD_DAYS`、`EBOOK_ADMIN_PORT`、
`EBOOK_ORDERS_PORT`、`EBOOK_PAYMENT_URL`、`ADMIN_ORIGIN`、`EBOOK_READER_ORIGIN`、
`EBOOK_TLS_CERT`、`EBOOK_TLS_KEY`、`EBOOK_STAT_CORS_ORIGINS`（统计 CORS 白名单，
默认不开放）。完整说明见 `.env.example`。丢了 TOTP 绑定：本机跑
`python start.py --reset-2fa` 重绑。

---

## 八、许可证

MIT。见 `LICENSE`。

---

## 九、v1.1.0 新增（2026-12-23）

| 能力 | 文件 | 说明 |
|---|---|---|
| 密文切割（真切割） | `converters/commercialize.py` | 锁定章节正文**从 HTML 里彻底移除**，只留密文块；`--lock-titles` 按章节名锁，`--lock-chapters` 按真实章号锁（旧版按 DATA 下标锁，实测锁错章） |
| 付款后补发 | `converters/ebook_orders.py` | 先建单（unpaid）再付回调的老坑：回调不再直接 return 旧行，改为补发激活码并翻 paid |
| 一键总控 | `studio.py` | `python studio.py md 书稿.md --title 书名 --enhance ai,lock,epub` 五种来源类型一条命令出书 |
| 文章转书 | `article2book.py` | 单篇文章（公众号/网页/MD）直接出书，自带排版预处理 |
| 批量精修 | `repolish_all.py` | 已有书稿批量重排版 |
| 密文切割验收 | `verify/e2e_drm_cut.py` | 真浏览器验：Ctrl+U 拿不到付费章正文、阅读器不崩 |
| 部署文档 | `DEPLOYMENT.md` | HTTPS 红线、反代 TLS 样例、对账导出 |
| 样板 | `samples/` | 一篇文章 → 纯电子书 + 商业版锁 3 章（含截图） |

自检与验收（本机实测，v1.1.0）：

```
run_tests.py        10/10
verify_affiliate    12/12
verify_money         5/5
verify_concurrency   4/4
e2e_orders          21/21
e2e_admin           23/23
final_unlock        10/10
e2e_drm_cut         16/16   ← 新增
```

---

## 十、v1.2.0 终稿（2026-12-24 冻结）

**这一版是最终交付版。** 之前每一版都在滚动升级，v1.2.0 之后不再改代码，
只按下面「验收表」出实测数字。

### 1. 相比 v1.1.0 多了什么

| 能力 | 文件 | 说明 |
|---|---|---|
| 后台强制真 TLS | `converters/admin_guard.py` | `check_transport` 拒绝「既非 TLS、又非受控回环 HTTPS 代理」的请求；Host / Origin / Referer 锁到 `ADMIN_ORIGIN`；`--gen-cert` 出自签证书（SAN 含 127.0.0.1） |
| 预令牌 + CSRF | `converters/admin_console.py` | 未登录先发 5 分钟预令牌；**所有 POST（含 `/api/login`）必须带 `X-CSRF-Token`**，缺 → 403 |
| 双因素 TOTP | `converters/admin_security.py` | 30 秒窗口，`consume_otp` 一个窗口只许消费一次（防重放）；`--enroll-2fa` 绑定 |
| 资金二次确认 | `converters/admin_guard.py` | 费率 / 退款 / 打款 / 设置类改动：先 428 发一次性票据，再带票据 + 新动态码执行；票据重放 → 409 |
| 退款废码 | `converters/order_events.py` | 退款回调后旧激活码立即失效，买家再也取不到正文（`verify/final_unlock.py` 第 13/14 项实测） |
| 在线读书记录 | `converters/online_reader.py`、`activation_v2.py` | 激活以「书」为唯一权威，码只是一次性凭证 |
| age 备份加密演练 | `verify/drill_age.py`（新增） | 真 age 加密 + 真挂载点异地存放 + 私钥解密回验 + 四个负例 |

### 2. 自检入口收敛成一条命令

```bash
python run_tests.py
```

v1.2.0 起 `run_tests.py` 里**包含单元测试套件**（第 11 项），不用再单独跑。

新增 `tests/__init__.py`：把 `converters/` 挂进 `sys.path`。
之前 `python -m unittest discover -s tests` 在任何机器 clone 后都会
7 个 `ModuleNotFoundError: activation_v2`（Muse01 沙箱实测撞到的），
现在 `-s tests -t .` 直接可跑。

### 3. 验收实测（Windows 本机，2026-12-24）

| 套件 | 结果 |
|---|---|
| `python run_tests.py`（11 项） | 11/11 |
| `python -m unittest discover -s tests -t .` | 38 通过 / 1 跳过 |
| `python verify/e2e_admin.py`（真 TLS + 预令牌 + CSRF + TOTP + 资金票据 + 浏览器） | 31/31 |
| `python verify/final_unlock.py`（浏览器输码解锁 + 退款废码） | 14/14 |
| `python verify/e2e_drm_cut.py`（付费章零泄漏） | 16/16 |
| `python verify/e2e_orders.py` | 15/15 |
| `python verify/verify_affiliate.py` | 12/12 |
| `python verify/verify_money.py` | 5/5 |
| `python verify/verify_concurrency.py` | 4/4 |
| `python verify/drill_age.py`（需装 age） | 10/10 |

唯一跳过项：`test_key_initialization_and_recovery` —— 它断言私钥文件必须是
POSIX 0600 权限，Windows 没有该语义，**在 Windows 上降级不取消**，
Linux（Muse01 沙箱）上应真跑。

### 4. 仓库地址（README 之前写的 `czg86389-hub/...` 是错的，仓不存在）

- 仓库：https://github.com/jinbuge101-art/ebook-affiliate
- Release：https://github.com/jinbuge101-art/ebook-affiliate/releases/tag/v1.2.0
- clone：`git clone https://github.com/jinbuge101-art/ebook-affiliate.git && cd ebook-affiliate && git checkout v1.2.0`

### 5. 上线前仍要你（甲方）拍板的两件事，代码不替你决定

1. **公网收款没放行**：支付宝/微信商户号、实名、分账资质在你手上，
   代码只做「配了就能收」，不替你合规。
2. **`ADMIN_ORIGIN` 必须设成你的真实域名**，否则后台只认 `https://127.0.0.1:端口`，
   反代过来的请求会全部 403（这是有意的，不是坏了）。
