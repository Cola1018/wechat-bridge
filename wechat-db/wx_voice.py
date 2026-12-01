#!/usr/bin/env python3
"""wx_voice.py — 微信本地语音 SILK 解码 + faster-whisper (turbo int8) 离线转写与缓存。

输入（stdin JSON 或命令行）：
  1) stdin JSON:
     {"items": [{"chatId": "wxid_xxx", "svrId": 1234567890123456789, "localId": 100, "createTime": 1700000000}],
      "mediaDb": "/path/to/plain/media_0.db",
      "refresh": true}
     - 若 refresh=true 且未显式指定 mediaDb，则在独立临时目录解密最新 message/media_0.db（不与 wx_watch 争抢 plain/）。
     - 转写结果持久化到 voiceCacheDb（默认 wechat-db/voice_cache.db） (SQLite WAL, 0600)，二次查询 O(1) 秒回。
     - 输出 stdout 单行 JSON: {"ok": true, "transcripts": {"wxid_xxx:1234567890123456789": {"text": "...", "duration": 4.5}}}

  2) 兼容旧 CLI:
     wx_voice.py <username> <since_unix>
     输出最近语音的转写 JSON 列表。
"""
import hashlib, importlib.util, json, os, shutil, sqlite3, sys, tempfile, time

HOME = os.path.expanduser('~')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
BASE = wxconf.path('wechatDbDir')
PLAIN = wxconf.plain_dir()
CACHE_DB = wxconf.path('voiceCacheDb')
MODEL_DIR = wxconf.path('asrModelDir')
MODEL_NAME = os.environ.get('WX_ASR_MODEL', 'turbo')

_model = None


def get_model():
    global _model
    if _model is None:
        os.environ.setdefault('HF_ENDPOINT', 'https://hf-mirror.com')
        from faster_whisper import WhisperModel
        try:
            _model = WhisperModel(MODEL_NAME, device='cpu', compute_type='int8',
                                  download_root=MODEL_DIR, local_files_only=True)
        except Exception:
            _model = WhisperModel(MODEL_NAME, device='cpu', compute_type='int8',
                                  download_root=MODEL_DIR)
    return _model


def open_cache():
    os.makedirs(BASE, exist_ok=True)
    db = sqlite3.connect(CACHE_DB, timeout=10)
    try:
        os.chmod(CACHE_DB, 0o600)
    except Exception:
        pass
    db.execute("""CREATE TABLE IF NOT EXISTS transcripts (
        cache_key TEXT PRIMARY KEY,
        chat_id TEXT,
        svr_id INTEGER,
        local_id INTEGER,
        create_time INTEGER,
        duration REAL,
        text TEXT,
        updated_at INTEGER
    )""")
    return db


def make_key(chat_id, svr_id, local_id, create_time):
    if svr_id:
        return f"{chat_id}:s:{int(svr_id)}"
    return f"{chat_id}:l:{int(create_time)}:{int(local_id or 0)}"


def decode_and_transcribe(voice_blob):
    import numpy as np
    import pilk
    if not voice_blob or len(voice_blob) < 10:
        return '', 0.0
    td = tempfile.mkdtemp(prefix='wx_silk_')
    try:
        sp = os.path.join(td, 'v.silk')
        pp = os.path.join(td, 'v.pcm')
        with open(sp, 'wb') as f:
            f.write(voice_blob[1:] if voice_blob[:1] == b'\x02' else voice_blob)
        pilk.decode(sp, pp, pcm_rate=16000)
        pcm = open(pp, 'rb').read()
        if not pcm:
            return '', 0.0
        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        dur = round(len(arr) / 16000.0, 1)
        m = get_model()
        segs, info = m.transcribe(arr, language='zh', beam_size=5, vad_filter=True,
                                  initial_prompt='以下是普通话的微信语音消息。')
        txt = ''.join(s.text for s in segs).strip()
        if not txt and dur >= 0.4:
            segs, _ = m.transcribe(arr, language='zh', beam_size=5, vad_filter=False,
                                   initial_prompt='以下是普通话的微信语音消息。')
            txt = ''.join(s.text for s in segs).strip()
        return txt, round(getattr(info, 'duration', dur) or dur, 1)
    finally:
        shutil.rmtree(td, ignore_errors=True)


def decrypt_fresh_media(tmp_dir):
    old_argv = sys.argv[:]
    old_plain = os.environ.get('WX_PLAIN')
    try:
        sys.argv = ['wx_watch.py']
        os.environ['WX_PLAIN'] = tmp_dir
        spec = importlib.util.spec_from_file_location('wx_watch_mod', os.path.join(BASE, 'wx_watch.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.decrypt('message/media_0.db')
    finally:
        sys.argv = old_argv
        if old_plain is None:
            os.environ.pop('WX_PLAIN', None)
        else:
            os.environ['WX_PLAIN'] = old_plain


def lookup_blob(con, nid_cache, chat_id, svr_id, local_id, create_time):
    if chat_id not in nid_cache:
        row = con.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (chat_id,)).fetchone()
        nid_cache[chat_id] = row[0] if row else None
    nid = nid_cache[chat_id]
    if nid is None:
        return None
    if svr_id:
        r = con.execute("SELECT voice_data FROM VoiceInfo WHERE chat_name_id=? AND svr_id=? ORDER BY data_index",
                        (nid, int(svr_id))).fetchall()
        if r:
            return b''.join(x[0] for x in r if x[0])
    if create_time and local_id:
        r = con.execute("SELECT voice_data FROM VoiceInfo WHERE chat_name_id=? AND create_time=? AND local_id=? ORDER BY data_index",
                        (nid, int(create_time), int(local_id))).fetchall()
        if r:
            return b''.join(x[0] for x in r if x[0])
    if create_time:
        r = con.execute("SELECT voice_data FROM VoiceInfo WHERE chat_name_id=? AND create_time=? ORDER BY data_index",
                        (nid, int(create_time))).fetchall()
        if r:
            return b''.join(x[0] for x in r if x[0])
    return None


def transcribe_batch(items, media_db=None, refresh=False):
    cache = open_cache()
    out = {}
    missing = []
    try:
        for it in items:
            cid = str(it.get('chatId') or '').strip()
            sid = int(it.get('svrId') or 0)
            lid = int(it.get('localId') or 0)
            ct = int(it.get('createTime') or 0)
            req_id = str(it.get('id') or make_key(cid, sid, lid, ct))
            ck = make_key(cid, sid, lid, ct)
            row = cache.execute("SELECT text, duration FROM transcripts WHERE cache_key=?", (ck,)).fetchone()
            if row is not None and row[0]:
                out[req_id] = {'text': row[0], 'duration': row[1]}
            else:
                missing.append((req_id, ck, cid, sid, lid, ct))

        if not missing:
            return out

        tmp_dir = None
        try:
            db_path = media_db
            if not db_path:
                cand = os.path.join(PLAIN, 'media_0.db')
                if not refresh and os.path.exists(cand):
                    db_path = cand
                else:
                    tmp_dir = tempfile.mkdtemp(prefix='wx_media_')
                    db_path = decrypt_fresh_media(tmp_dir)

            def fetch_from(path):
                if not path or not os.path.exists(path):
                    return {}
                con = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=10)
                nid_cache = {}
                blobs = {}
                try:
                    for req_id, ck, cid, sid, lid, ct in missing:
                        if req_id in blobs:
                            continue
                        b = lookup_blob(con, nid_cache, cid, sid, lid, ct)
                        if b:
                            blobs[req_id] = b
                finally:
                    con.close()
                return blobs

            blobs = fetch_from(db_path)
            if len(blobs) < len(missing) and refresh and tmp_dir is None:
                tmp_dir = tempfile.mkdtemp(prefix='wx_media_')
                fresh_path = decrypt_fresh_media(tmp_dir)
                more = fetch_from(fresh_path)
                blobs.update(more)

            now = int(time.time())
            for req_id, ck, cid, sid, lid, ct in missing:
                b = blobs.get(req_id)
                if not b:
                    continue
                txt, dur = decode_and_transcribe(b)
                out[req_id] = {'text': txt, 'duration': dur}
                if txt:
                    cache.execute("""INSERT OR REPLACE INTO transcripts
                        (cache_key, chat_id, svr_id, local_id, create_time, duration, text, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (ck, cid, sid, lid, ct, dur, txt, now))
            cache.commit()
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        return out
    finally:
        cache.close()


def cli_legacy(username, since_ts):
    tmp_dir = tempfile.mkdtemp(prefix='wx_media_')
    try:
        mp = decrypt_fresh_media(tmp_dir)
        con = sqlite3.connect(f'file:{mp}?mode=ro', uri=True)
        row = con.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (username,)).fetchone()
        if not row:
            print(json.dumps({'ok': True, 'items': []}, ensure_ascii=False))
            return 0
        rs = con.execute("SELECT create_time, local_id, svr_id FROM VoiceInfo WHERE chat_name_id=? AND create_time>? ORDER BY create_time",
                         (row[0], since_ts)).fetchall()
        con.close()
        req = [{'id': str(ct), 'chatId': username, 'createTime': ct, 'localId': lid, 'svrId': sid} for ct, lid, sid in rs]
        tr = transcribe_batch(req, media_db=mp, refresh=False)
        res = []
        for ct, lid, sid in rs:
            info = tr.get(str(ct), {})
            res.append({'createTime': ct, 'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ct)),
                        'localId': lid, 'svrId': sid, 'duration': info.get('duration'), 'text': info.get('text', '')})
        print(json.dumps({'ok': True, 'chatId': username, 'count': len(res), 'items': res}, ensure_ascii=False))
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main():
    if len(sys.argv) >= 3 and not sys.argv[1].startswith('-'):
        return cli_legacy(sys.argv[1], int(sys.argv[2]))
    payload = json.loads(sys.stdin.read() or '{}')
    res = transcribe_batch(payload.get('items') or [],
                           media_db=payload.get('mediaDb'),
                           refresh=bool(payload.get('refresh', True)))
    print(json.dumps({'ok': True, 'transcripts': res}, ensure_ascii=False), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
