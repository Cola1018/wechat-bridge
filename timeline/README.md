# WeChat Timeline Reader (`timeline/`)

Optional macOS WeChat 4.x local reader (`wx_reader.py`) implementing `wechat.AuthorizedReader`.

Depends one-way on `groupchat-bridge` (`timeline_bridge`) and `wechat.adapter`. `wechat/` itself stays cross-platform and contains no decryption logic.

## Files

- `wx_reader.py`: Reads encrypted local WeChat 4.x SQLite DBs into an isolated `0700` directory (macOS `CommonCrypto` via `ctypes`).
  - Defaults: `config_path` defaults to `WECHAT_CONFIG` env var if set (expanding `~`), otherwise `../wechat.config.json` (override with `WeChatReader(config_path=...)`); `plain_dir` defaults to `~/.config/nia-timeline/wx-plain`.
  - Optional deps/helpers: `zstandard`; `asrPython` (PyAV-enabled Python for `wxgf` HEVC decode / voice transcription); `voiceCacheDb` (optional pre-existing voice transcript SQLite cache) and `wechatDbDir` (optional external folder containing `wx_voice.py` if you want background voice transcription). None of these are required for core timeline sync.
  - Follow-up note: `wx_reader.py` currently imports `CatalogState`, `SessionState`, and private `_stream_key` from `wechat.adapter` for the incremental fast path; promote `_stream_key` to a public symbol when stabilizing the reader API.
- `wx_isaac64.py`: Bundled pure-Python ISAAC64 keystream helper (zero dependencies) used to decrypt Moments CDN media on demand.
- `tests/test_wx_reader.py`: 5 unit tests covering incremental SQLite edge cases, unified self-read, `finderCard` parsing/dedup/media fencing, and `WECHAT_CONFIG` override.

## Config keys read by `wx_reader.py`

`wxid`, `selfId`, `wechatDataDir`, `dbKeysFile` (required); `voiceCacheDb`, `imageKeyFile`, `wechatDbDir`, `asrPython` (optional).

## Verify

```sh
python -W error::RuntimeWarning -m unittest discover -s timeline/tests -v
```
