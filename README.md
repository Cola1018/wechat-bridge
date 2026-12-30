# wechat-bridge

Read-only WeChat timeline bridge for Nia Teams GroupChat, built on [`nia-teams/groupchat-bridge`](https://github.com/nia-teams/groupchat-bridge). Streams personal WeChat timelines over `/api/group-chat-bridge` without creating Webhook routines or storing message bodies/attachments on the Teams server.

> Looking for the archived v1 code (`wx_watch`, `wechat-reply-mcp`, `push`, etc.)? See the [`v1-routine`](https://github.com/Cola1018/wechat-bridge/tree/v1-routine) tag (`34051d7`). Reply/Moments-send MCP tools are unrelated to the read-only timeline bridge and are no longer kept on `main`.

## Layout

- `wechat/` — Pure `AuthorizedReader` adapter package (`python -m wechat`), CLI, synthetic example, and unit tests. Cross-platform with no decryption logic. See [`wechat/README.md`](wechat/README.md).
- `timeline/` — Optional macOS WeChat 4.x local reader (`timeline.wx_reader:create_reader`), bundled `wx_isaac64.py` helper, and unit tests. See [`timeline/README.md`](timeline/README.md).

## Quickstart

Prerequisites: Python 3.11+ (macOS for `timeline.wx_reader`; any OS for custom `AuthorizedReader` implementations or tests).

```sh
# 1. Clone and install
git clone https://github.com/Cola1018/wechat-bridge.git
cd wechat-bridge
pip install -e .

# 2. Pair using the built-in macOS reader (approve URL in Teams within 5 minutes)
python -m wechat --reader timeline.wx_reader:create_reader pair --url https://YOUR-TEAMS-HOST

# 3. Run
python -m wechat --reader timeline.wx_reader:create_reader run
```

To revoke a connection and remove its local config:

```sh
python -m wechat --config ~/.config/nia-timeline/wechat.json unpair
```

## Common Options

Place `--config` before the subcommand (`pair`, `run`, `unpair`).

| Option | Default | Description |
| --- | --- | --- |
| `--reader MODULE:FACTORY` | *(required for `pair`/`run`)* | Zero-arg factory returning an `AuthorizedReader` (e.g. `timeline.wx_reader:create_reader`) |
| `--config PATH` | `~/.config/nia-timeline/wechat.json` | Owner-only (`0600`) pairing credential file |
| `--title TITLE` | `微信消息` | Display title shown in Nia Teams |
| `--icon PATH` | *(optional bundled `icon.png`)* | Path to a custom PNG adapter icon (`<= 64 KiB`) |
| `--enable-actions` | `false` | Optional experimental action capability (off by default; CLI requires embedding a custom `action_runner`) |
| `--action-actor USER_ID` | *(none)* | Authorized Nia Teams `userId` when actions are enabled |

For `timeline.wx_reader:create_reader`, set `WECHAT_CONFIG` to override the default `wechat.config.json` path (e.g. `WECHAT_CONFIG=~/.config/nia-timeline/wechat.config.json`). Adapter icon is optional (`--icon PATH` or a `128×128` `icon.png` next to `wechat/adapter.py`).

## Privacy & Local Storage

- **Read-only upstream**: Reads never modify WeChat read receipts; Nia Teams tracks read progress separately.
- **No server-side retention**: Message bodies stream on demand and media (up to 32 MiB) streams in memory; attachments are not stored on the Teams server.
- **Local credentials & decrypted cache**: Pairing credentials are stored `0600`. `timeline/wx_reader.py` decrypts WeChat 4.x SQLite DBs locally on macOS into an isolated `0700` directory (`~/.config/nia-timeline/wx-plain` by default).

## Testing

```sh
python -W error::RuntimeWarning -m unittest discover -s wechat/tests -v
python -m wechat.example
python -W error::RuntimeWarning -m unittest discover -s timeline/tests -v
```
