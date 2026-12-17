# 📮 Emby 求片 Bot

用户求片 → 自动加入 PikPak 云端离线 → 入库自动通知，一条龙。

## ✨ 功能

| 角色 | 功能 |
|---|---|
| 👤 用户 | `/s 番号` 搜番（遮罩封面 + 中文简介 + 磁力 Top3） |
| 👤 用户 | `/q 番号` 求片，私聊直接发番号也行（每天限 5 部，防刷） |
| 👤 用户 | `/my` 查看自己的求片记录和实时状态 |
| 👤 用户 | 私聊发图以图搜番（仅私聊） |
| 👤 用户 | `@Bot 番号` 内联搜索 |
| 🛠️ 管理员 | `/pending` 查看未完结求片 |
| 🛠️ 管理员 | `/progress` 查看下载进度（进度条+速度） |
| 🛠️ 管理员 | `/retry` 重试下载 |
| 🛠️ 管理员 | `/stats` 求片统计（总量/今日/状态分布/热门番号） |
| 🛠️ 管理员 | 私聊发磁力链接 → 选求片 → 加入 PikPak（可覆盖自动下载），或不关联番号直接下载 |
| 🤖 自动 | 求片后**自动搜索最优磁力（中字优先）加入 PikPak 云端离线**，多个磁力依次重试，无磁力才等管理员手动提供 |
| 🤖 自动 | 求片通知发到反馈群（谁求的 / 中文标题 / 遮罩封面） |
| 🤖 自动 | Emby webhook 即时入库通知（另有 30 分钟轮询兜底） |

## 🚀 快速开始

```bash
git clone https://github.com/你的用户名/emby-request-bot.git
cd emby-request-bot
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填好配置
python bot.py
```

### 依赖工具

```bash
# 搜番数据源（可选，不装则 /s /q 的影片信息不可用）
# https://github.com/FlanChanXwO/javdb-cli
```

PikPak 离线下载走 `pikpak_client.py`（账号密码配在 `.env` 里），本地不落视频文件。

### systemd 常驻

```ini
[Unit]
Description=Emby Request Bot
After=network.target

[Service]
Type=simple
User=embybot
WorkingDirectory=/home/embybot/emby-request-bot
EnvironmentFile=/home/embybot/emby-request-bot/.env
ExecStart=/home/embybot/emby-request-bot/venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

## ⚙️ 配置说明

| 变量 | 说明 |
|---|---|
| `BOT_TOKEN` | @BotFather 申请的 Token |
| `ADMIN_IDS` | 管理员 TG user id，逗号分隔 |
| `FEEDBACK_GROUP_ID` | 求片反馈群组 id（通知发到这里） |
| `EMBY_URL` / `EMBY_API_KEY` | Emby 服务器地址和 API Key |
| `CHECK_INTERVAL_MIN` | 入库检查间隔（分钟），默认 30 |

## 🔔 Emby Webhook（即时入库通知）

除了每 30 分钟轮询，bot 还监听 Emby webhook 实现秒级入库通知：

1. Emby 装好 Webhooks 插件（Emby → 插件 → Webhooks）
2. 添加 webhook：URL 填 `http://你的服务器IP:8080/emby-webhook?token=<WEBHOOK_TOKEN>`，事件选 **library.new**
3. bot 的 `.env` 里配好 `WEBHOOK_PORT`（默认 8080，注意防火墙放行）和 `WEBHOOK_TOKEN`（必填，未配时 webhook 一律拒绝）

收到 `library.new` 后 bot 会立即检查一次入库，不用等轮询。

## 🔧 实现细节

- **求片去重**：同一番号未完结只保留一条；已在 Emby 的直接提示"已在库"
- **离线下载**：最优磁力（中字优先）加入 PikPak 云端，多个磁力依次重试；本地不落视频文件
- **备用源**：JavDB 挂了（token 失效/502）或没找到时，自动走 123av 拿详情（中文标题/封面直链/简介）+ sukebei RSS 拿磁力；JavDB 有片无磁力时也用 sukebei 补磁力。JavBus 因驾考问卷墙（214/144/193 均被拦）暂不可用，见 `jav-tools.md` 备忘
- **封面**：JavDB 图床图片加密，用 `javdb assets download` 解密后 `has_spoiler=True` 发送；TG file_id 缓存复用
- **入库检查**：`GET /emby/Items?SearchTerm=<番号>`，标题命中才算数
- **数据**：SQLite 单文件，求片状态机 pending → pikpak_queued → pikpak_done → fulfilled

## 📝 开源协议

MIT
