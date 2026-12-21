# wechat-reply-mcp

Local Streamable HTTP MCP server for `wechat-bridge` that sends Mac WeChat messages and interacts with Moments through Nia Teams TaskBar confirmation cards.

## Security model

- Every outbound action uses a draft-then-confirm pair: `draft_wechat_reply` / `execute_wechat_send`, `draft_sns_reply` / `execute_sns_reply`, `draft_sns_like` + `draft_sns_comment` / `execute_sns_interact`.
- Execution requires either a valid RS256 `nia/confirmationToken` or a Routine Local MCP `_meta["nia/confirmation"]` injected by Nia Teams, matching `WECHAT_REPLY_ALLOWED_USER_ID`, `boundContext.chatId`, and an unconsumed single-use draft stored in `~/.cache/wechat-reply-mcp/ledger.json`.
- Python executors verify both the parent `node` process launching sibling `server.mjs` and the 256-bit local secret in `WECHAT_REPLY_SECRET_FILE`.
- GUI actions run **only while the Mac screen is locked** via `locked-use` (fail-closed) and verify chat headers / comment targets / paste contents via Apple Vision OCR before clicking send.

## Requirements

- macOS with WeChat 4.x and a working `wechat-bridge` checkout (providing `wxconf.py`, `wx_gui.py`, `locked-use`, and decrypted plain SQLite DBs).
- Node.js 20+ (run `server.mjs` with the same `node` binary granted Accessibility, Screen Recording, and Input Monitoring permissions).
- Python 3 (`/usr/bin/python3` by default; `zstandard` optional for compressed message content).

## Setup

```bash
npm install
cp .env.example .env
# Edit .env: set WECHAT_REPLY_ALLOWED_USER_ID (required) and optional STYLE_ADAPTER_URL.
set -a && source .env && set +a
node server.mjs
```

On first start, `server.mjs` creates `WECHAT_REPLY_SECRET_FILE` (`0600`) if missing. Copy that value into `wechat-bridge/push/mcp-extra.local.json` using `mcp-extra.example.json` as template, and optionally customize `wechat-bridge/push/source-mcp-wechat.local.json` from `source-mcp-wechat.example.json`.

## Optional `styleAdapter` contract

`styleAdapter` is configured via `STYLE_ADAPTER_URL`:

- **Empty (default)**: `draft_wechat_reply(content)` uses `content` verbatim to create the confirmation card.
- **Configured (e.g. `http://127.0.0.1:18735`, compatible with `nia-teams/personal-style-lora`)**:
  - Health probe: `GET {STYLE_ADAPTER_URL}{STYLE_ADAPTER_HEALTH_PATH}` (default `/health`)
  - Rewrite request: `POST {STYLE_ADAPTER_URL}{STYLE_ADAPTER_REWRITE_PATH}` (default `/rewrite`)
    ```json
    {
      "content": "...",
      "scene": "私聊-同事",
      "context": [{ "role": "对方", "text": "..." }],
      "num_candidates": 1,
      "temperature": 0
    }
    ```
  - Rewrite response: `{ "messages": ["..."] }` (1–8 non-empty strings)
  - Set `STYLE_ADAPTER_API_KEY` to send `Authorization: Bearer <key>`.

`draft_sns_reply` and `draft_sns_comment` always send `content` verbatim without calling `styleAdapter`.

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `WECHAT_REPLY_ALLOWED_USER_ID` | *(required)* | Nia Teams `userId` authorized to confirm cards |
| `WECHAT_REPLY_OWNER_NAME` | `用户` | Display name used in tool text and `wx_context.py` role labels |
| `WECHAT_BRIDGE_DIR` | parent dir (if `wxconf.py` exists) or `~/wechat-bridge` | Path to local `wechat-bridge` directory |
| `WECHAT_REPLY_SERVER_NAME` | `wechat-reply` | MCP server identifier |
| `WECHAT_REPLY_HOST` | `127.0.0.1` | Local listen host |
| `WECHAT_REPLY_PORT` | `18736` | Local listen port |
| `WECHAT_REPLY_PYTHON` | `/usr/bin/python3` | Python interpreter for helper scripts |
| `WECHAT_REPLY_SECRET_FILE` | `~/.nia/push/wechat-reply-secret` | Shared secret file for `X-Local-Bridge-Secret` |
| `WECHAT_REPLY_STATE_DIR` | `~/.cache/wechat-reply-mcp` | Directory for `ledger.json`, `audit.jsonl`, and GUI lock |
| `NIA_OIDC_ISSUER` | `https://nia-teams.com` | Expected issuer for `nia/confirmationToken` |
| `NIA_JWKS_URL` | `{NIA_OIDC_ISSUER}/oauth2/jwks` | JWKS URL for verifying `nia/confirmationToken` |
| `STYLE_ADAPTER_URL` | *(empty)* | Base URL of optional style rewriting HTTP service |
| `STYLE_ADAPTER_HEALTH_PATH` | `/health` | Health check endpoint path |
| `STYLE_ADAPTER_REWRITE_PATH` | `/rewrite` | Rewrite endpoint path |
| `STYLE_ADAPTER_TIMEOUT_MS` | `180000` | Rewrite HTTP timeout in ms |
| `STYLE_ADAPTER_API_KEY` | *(empty)* | Optional Bearer token for style adapter |
| `STYLE_ADAPTER_TEMPERATURE` | `0` | Sampling temperature passed to style adapter |
| `WECHAT_REPLY_COLLEAGUE_HINTS` | *(empty)* | Extra comma-separated keywords for colleague chat detection |

## Tests

```bash
npm test
```

## Notes

- Moments posting and unlocked-screen sending are intentionally not included.
- UI coordinates in `mac_wechat_sns_reply.py` and `mac_wechat_sns_interact.py` target Mac WeChat 4.x's 440×560 pt standalone Moments window.
