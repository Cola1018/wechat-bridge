# testenv — 微信桥接隔离测试

不碰真实微信库、`~/.murmur` 密钥、真实例程和 `state.json`。每次在临时目录（0700）里现造一套假环境，跑完删除。

```bash
/usr/bin/python3 ~/.nia/testenv/run.py            # 测当前 ~/.nia/wechat-db
/usr/bin/python3 ~/.nia/testenv/run.py -v --keep  # 打印 wx_watch 输出、保留临时目录排查
# 改动先在 worktree 里测，过了再合回主干、重启 wx_watch：
git -C ~/.nia worktree add /tmp/wxwt HEAD && (cd /tmp/wxwt && 改代码) \
  && /usr/bin/python3 ~/.nia/testenv/run.py --code /tmp/wxwt/wechat-db
```

## 怎么隔离的

- **数据**：`cases.json` 是合成的假人/假群/假地址。`run.py` 按真库表结构生成 contact / session / message_0，再用随机假密钥按真库同样的页格式（page 4096、reserve 80、AES-256-CBC）加密，放进假的 `xwechat_files/<wxid>/db_storage`。所以 wx_watch 走的是**完整的解密 → 读库 → 过滤 → 格式化 → 推送**路径。
- **配置**：通过 `WX_CONFIG` 指向临时目录里的 `wechat.config.json`，plain、state、密钥文件、push 目录都在临时目录；`mediaUpload` / `snsNotify` 关闭，ASR / locked-use 指向 `/usr/bin/false`。
- **推送**：profile 指向 127.0.0.1 随机端口的 mock 例程（随机 secret，校验 HMAC，记录请求），不出本机。
- **MCP**：以 stdio 起 `wx_mcp.py`（同一个 `WX_CONFIG`），走真实 JSON-RPC。

## 覆盖什么

wx_watch：推送哪些会话（过滤私聊免打扰、免打扰群没 @ 我、公众号、文件传输助手、基线前旧消息、已接通通话）、topicKey、`wake`/`event`（self_reply=false，其余 human）、`source.mcp` 与 `X-Nia-Context-Keys`、正文逐行、`payload.messages` 的 from/avatar、zstd 压缩消息、位置消息三种情况（完整、poiname 为空、解析失败）、第二轮不重复推、无 spool 积压。另起一套环境开 `muteSync` 再跑一遍（`expect_pushes_mute_sync`）：私聊免打扰、免打扰群未 @ 我、折叠群也推，免打扰/折叠会话的首次推送带 `muted: true`、其余不带（只在状态变化时带）；默认模式断言推送不带 `muted`。
snsFeed（朋友圈新动态，另起一套环境）：合成 sns.db（SnsTimeLine + SnsTopItem_1），断言新动态推到发布人的 `wx:<username>` topic、`wake:false`、title「微信私聊 · 名字」、正文含全文/链接/图数/动态ID；不推自己的、不推开关前的旧动态，没有私聊会话的人也推；红点表里没正文的进 pending；第 2 轮不重复推，开 `snsFeedRefresh` 后起刷新子进程（locked-use 指向 /usr/bin/false，子进程直接退出）。
wx_mcp：`wx_recent_messages`（绑定会话 `_meta.niaTopicKey`）、`wx_search_messages`（显式 chatId，含群）、`wx_find_chats`。

没覆盖：图片/视频/表情包上传（需要媒体文件和 message_resource.db）、语音转写、朋友圈互动（snsNotify）、朋友圈配图下载、锁屏 GUI 工具。加新功能时把样例加进 `cases.json` 的 `messages` 和 `expect_*`。

## 真实端到端（可选）

`--live-profile <profile.json>` 改推到真实例程，**只能用专门的测试例程**（会按合成会话建 4 个群）；此模式只检查推送成功和不重复推，渲染要到 Nia Teams 里看。测试例程的 profile 不进 git。
