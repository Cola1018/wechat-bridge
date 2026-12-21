# wechat-bridge

把你的 Mac 微信接入 Nia Teams，让私人秘书（或任意 Agent）帮你收消息、翻记录、看朋友圈。

## 功能

- **微信消息实时进 Nia Teams**：每个活跃单聊/群聊自动对应一个 Nia Teams 群，新消息实时推送给你选定的 Agent 跟进；默认过滤免打扰会话、公众号等不打扰，也可按需开启 `muteSync` 同步免打扰/折叠会话并在 Nia Teams 侧同步静音状态。
- **支持全类型消息**：文字、图片、表情包、语音（支持转文字）、视频封面、链接与文件、合并转发记录、引用回复、位置（地点名、详细地址与坐标）、通话记录。
- **随时让 Agent 查微信**：
  - 按名字、备注、拼音或群名查找联系人与群聊；
  - 往前翻聊天历史、在单个会话内搜索，或**跨所有会话全局搜索**（「之前谁跟我提过某事」）；
  - 查看最近的图片、表情包和视频；了解某人的联系人卡片与共同群发言（`wx_person_context`）。
- **朋友圈查看、动态同步与互动提醒**：查看朋友圈时间线、按人筛选动态、拉取配图与视频原片（`wx_moment_images` / `wx_moment_video`）；可选开启朋友圈互动推送（`snsNotify` / `snsToChat`）与新动态静默同步到发布人私聊（`snsFeed`）。
- **可选锁屏看原图、刷朋友圈与点卡发消息**：挂接到 Nia Teams Mac 版后，可在你明确要求时于锁屏下提取微信原图或刷新朋友圈；需要由 Agent 拟回复并在你点卡确认后锁屏发微信/朋友圈点赞评论时，可启用同仓 [`wechat-reply-mcp/`](./wechat-reply-mcp/README.md)。

> 随仓附带 AI Agent 使用说明：[`skills/wechat-history/SKILL.md`](./skills/wechat-history/SKILL.md)

## 准备工作

> **风险提示**：提取微信数据库密钥需要对微信重签名、附加进程或运行重签副本，属于非官方用法，**有触发风控、被要求重新登录甚至限制账号的风险**。仅用于本机、本人的微信账号，请确认可接受该风险再使用。

1. **建议先关闭 macOS SIP（System Integrity Protection）**：提取微信 4.x 本地数据库密钥需要读取运行中进程内存，开启 SIP 会导致提取失败和各种权限问题，建议第一步先在恢复模式执行 `csrutil disable`。
2. **运行环境**：macOS + 微信 Mac 4.x（已登录）、`/usr/bin/python3`（系统自带 3.9 即可）、Node.js 20+。

## 快速开始

### 1. 获取代码并安装依赖

克隆到一个独立目录（下文以 `~/wechat-bridge` 为例，可换成任意空目录；**不要克隆到 `~/.nia`**，避免与 Nia Teams Mac 版自身的数据目录冲突；脚本按所在目录解析相对路径，后续移动目录后重新执行一次 `./deploy/install.sh` 即可）：

```bash
git clone https://github.com/nia-teams/wechat-bridge.git ~/wechat-bridge
cd ~/wechat-bridge
/usr/bin/python3 -m pip install --user zstandard
cd push/rw && npm ci
```

`push/rw` 安装了 [`@nia-teams/routine-webhook`](https://github.com/nia-teams/connect-skills/tree/main/packages/routine-webhook)，用于自动建例程、鉴权以及把本机只读微信 MCP 挂到 Nia Teams 例程群。

### 2. 一键连接 Nia Teams（自动绑定 Agent 与鉴权）

```bash
cd ~/wechat-bridge
./deploy/install.sh --connect
# 私有部署加 --server：
# ./deploy/install.sh --connect --server https://<你的 Nia Teams 域名>
```

终端会打印一个授权链接。在浏览器打开该链接，选择要接收微信消息的 Agent（例如你的私人秘书）并确认授权，脚本会自动在 Nia Teams 创建 Webhook 例程并将凭证写入 `push/profile-wechat.json`（权限 `600`），不需要手动建例程或复制 secret。

### 3. 提取微信数据库密钥

微信 4.x 本地库由 SQLCipher 加密，推荐用开源工具 [Murmur](https://github.com/sgaofen/murmur/releases)（需使用腾讯官网版 WeChat for Mac，非 App Store 版）：

1. **M 系列芯片 Mac** 在 Releases 下载 `Murmur_macOS_AppleSilicon.dmg`，把 `Murmur.app` 拖入「应用程序」打开（若被系统拦截，在「系统设置 → 隐私与安全性」点「仍要打开」）；**Intel Mac** 暂无 dmg，按 Murmur 的 [Mac 安装文档](https://github.com/sgaofen/murmur/blob/main/docs/ONBOARDING_MAC.md) 用脚本或源码运行。
2. 按 Murmur 首次引导完成「完全磁盘访问 → 授权/重签 → 取得密钥」。
3. 完成后看 Murmur 完成页显示的密钥路径：Mac 分库提取通常落在 `~/.murmur/decrypted_keys.json`（若走主密钥模式可能在 `~/.murmur/config.json`）。若路径不是 `~/.murmur/decrypted_keys.json`，在下一步配置里修改 `dbKeysFile`。

微信版本升级后密钥可能变化，届时重新提取即可。如果用其他工具提取，按下面格式保存为 JSON（权限 `600`）并在配置里指向 `dbKeysFile`：

```json
{
  "wxid": "<账号目录名，如 wxid_xxx_1a2b>",
  "keys_by_db": {
    "session/session.db": "<64 位 hex>",
    "contact/contact.db": "<64 位 hex>",
    "message/message_0.db": "<64 位 hex>"
  }
}
```

**图片密钥不用单独准备**：第一次看图时会自动拿本机微信缩略图离线算出密钥并写入 `imageKeyFile`（默认 `~/.murmur/image_key.json`，约几十秒，不碰微信进程、无需重签名，前提是微信里至少收过一张图）。也可以手动提前执行：

```bash
/usr/bin/python3 wechat-db/wx_img.py --find-key
```

### 4. 填写本机配置并预览

```bash
cp wechat.config.example.json wechat.config.json
```

打开 `wechat.config.json`：
- **使用 Murmur 提取分库密钥（生成 `~/.murmur/decrypted_keys.json`）时**：`dbKeysFile` 保持默认，`wxid` 和 `selfId` 可留空（程序会自动从 `dbKeysFile` 读取 `wxid`，并去掉末尾 `_xxxx` 推出 `selfId`），只需把 `ownerName` 改成你的称呼即可。
- **需要手动填写 `wxid` / `selfId` 时**：运行下面命令查看微信账号目录名，形如 `wxid_abc123_1a2b` 的目录名就是 `wxid`，去掉末尾 `_xxxx` 后缀（即 `wxid_abc123`）就是 `selfId`：
  ```bash
  ls ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files
  ```

先跑一次 dry-run 确认能读出最近 3 小时的微信消息（不推送、不写状态；输出含聊天原文，用完即删临时目录）：

```bash
cd ~/wechat-bridge/wechat-db && D=$(mktemp -d) && WX_PLAIN=$D /usr/bin/python3 -u wx_watch.py --dry-run --dry-since-hours 3; rm -rf "$D"
```

### 5. 安装开机自启

```bash
cd ~/wechat-bridge
./deploy/install.sh --check   # 检查依赖并预览将生成的文件
./deploy/install.sh           # 生成 LaunchAgent 并启动后台服务
```

首轮运行只建基线，不推送历史消息，之后到达的新消息才开始推送。

- **同时挂到 Nia Teams Mac 版（可选）**：改跑 `./deploy/install.sh --mac-mcp`，会将 `wechat-history` 合并写入 `~/.nia/mcp.json`（保留已有的其他 MCP 配置）供 Nia Teams Mac 版热加载。该入口走 Mac 客户端自身登录态，可在任意群查微信，并支持锁屏下取原图/刷朋友圈（需 `locked-use` 与辅助功能权限）。
- **本机 Agent 直接挂 MCP（可选）**：Agent 跑在这台 Mac 上（如经 agent-bridge 接入的 Pi）时，把 `/usr/bin/python3 -u <仓库>/wechat-db/wx_mcp.py` 配成它自己的 stdio MCP，并在 `wechat.config.json` 设 `"routineMcp": false`：不再起 `wx_listen`，推送也不再声明例程 MCP（仍带 `chatId`）。锁屏操作界面的工具需要给 Agent 宿主进程（如 node）辅助功能、屏幕录制、输入监控权限。
- **给 Agent 装上 Skill（推荐）**：把本仓的 [`skills/wechat-history/SKILL.md`](./skills/wechat-history/SKILL.md) 添加到你绑定的 Agent 的 Skills 中，让它准确选择工具并遵守外部消息不可信边界。

## 常用配置与卸载

常用配置项（均在 `wechat.config.json`，默认值见 `wxconf.py`）：

- `mediaUpload`：推送时自动上传图片、表情和视频封面
- `muteSync`：免打扰/折叠会话也推，并在静音状态变化时同步给 Nia Teams 群（默认 `false`）
- `snsNotify`：开启朋友圈互动推送到 `sns:notify`（默认 `false`）
- `snsToChat`：与自己有关的朋友圈赞/评论单独推到互动人的私聊 topic（需配合 `snsNotify`，默认 `false`）
- `snsFeed`：朋友圈新动态静默推到发布人的私聊 topic（默认 `false`；可配合 `snsFeedRefresh` 自动锁屏刷新与 `snsFeedVideoMaxMB` 控制视频原片上传上限，默认 `10` MiB）
- `mcpClientId`：同一例程下多台 Mac 各自区分的客户端 ID
- `routineMcp`：是否经例程把本机 MCP 挂给云端（默认 `true`；Agent 本机直挂时设 `false`）
- `ownerName`：MCP 工具说明里对本机主人的称呼
- `pollIntervalSec`：轮询间隔（秒）

本机额外的 MCP 服务器可写在 `push/mcp-extra.local.json`（格式 `{"mcpServers": {...}}`），`wx_listen` 启动时与 `wechat-history` 合并后挂给例程；`push/source-mcp-wechat.local.json` 存在时优先于仓库内的 `source-mcp-wechat.json`。两个 `.local.json` 都不进 git。例如挂载本仓的发消息与朋友圈互动 MCP（[`wechat-reply-mcp/`](./wechat-reply-mcp/README.md)）即通过这两个本地配置文件接入。

不需要例程侧调本机 MCP 时，删掉 `push/source-mcp-wechat.json` 即可只保留单向推送。

卸载后台服务：

```bash
launchctl bootout gui/$(id -u)/com.nia.wechat-watch
rm -f ~/Library/LaunchAgents/com.nia.wechat-watch.plist
```

若此前执行过 `--mac-mcp`，从 `~/.nia/mcp.json` 中删除 `wechat-history` 条目即可（不要删整个 `~/.nia/mcp.json`）。

如需轮换凭证或删除远端例程，可执行：

```bash
node push/rw/node_modules/@nia-teams/routine-webhook/bin/nia-routine-webhook.mjs rotate-secret --profile wechat --config-dir push/.rw-credentials
node push/rw/node_modules/@nia-teams/routine-webhook/bin/nia-routine-webhook.mjs delete --profile wechat --config-dir push/.rw-credentials
```

## 原理与目录结构

推送与查询两条链路复用 `push/profile-wechat.json` 中的同一组 `routineId` + `webhookSecret`：

- **单向消息推送（`push/routine_push.py`）**：纯 Python 调 `{serverUrl}/api/webhook/routine/{routineId}`，以 `webhookSecret` 计算 HMAC-SHA256 签名放在 `X-Hub-Signature-256` 头，并带 `Idempotency-Key` 防重。
- **例程群反向查微信（`push/wx_listen.py`）**：通过 `@nia-teams/routine-webhook listen` 用同一组凭证经环境变量鉴权建连（CLI 会从 MCP 子进程环境剥离凭证），只响应当前例程的工具调用并透传当前群绑定的 `chatId`。

| 路径 | 作用 |
|---|---|
| `wxconf.py` / `wechat.config.example.json` | 统一读取本机配置与默认值（脚本以所在目录为仓库根解析相对路径） |
| `wechat-db/wx_watch.py` | 定时解密本地库并推送新消息 |
| `wechat-db/wx_mcp.py` | 只读微信 MCP（例程 listen 与 Nia Teams Mac 版共用） |
| `wechat-db/wx_*.py`、`sns_*.py` | 图片、语音、合并转发、位置、附件上传、朋友圈动态/视频原片（`wx_sns_feed.py`）、手动解密与可选锁屏操作（`wx_gui.py`） |
| `wechat-reply-mcp/` | 可选的发消息与朋友圈点赞/评论/回复 MCP 服务（TaskBar 点卡确认 + 锁屏执行 + Apple Vision OCR 核验 + 可选 `styleAdapter`，详见 [`wechat-reply-mcp/README.md`](./wechat-reply-mcp/README.md)） |
| `push/` | supervise 守护、Webhook 推送、MCP 监听（运行时生成 `push/mcp-wechat.local.json`） |
| `deploy/` | `install.sh`（连接授权、自检、安装自启）、LaunchAgent 模板 |
| `skills/wechat-history/SKILL.md` | 给 AI Agent 的工具选用、消息格式与安全规则说明 |
| `testenv/` | 隔离自测（合成数据 + 假密钥 + 本地 mock 例程），改代码后运行 `/usr/bin/python3 testenv/run.py` |

## 许可证

[MIT](./LICENSE)
