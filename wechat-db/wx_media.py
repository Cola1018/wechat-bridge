"""wx_media.py — 给 wx_watch 推送的单条消息找出对应的图片，并上传到 Nia Teams 例程附件入口。

2026-11-30 用户同意：微信图片 / 表情包 / 视频封面存进 Nia Teams 私有附件存储（群成员登录可见）。
接口（服务端 !7424）：POST /api/webhook/routine/:routineId/attachments，X-Webhook-Secret，multipart 字段 file，≤10MiB，
可选 X-Idempotency-Key；返回 {url,name,mimeType,size}，原样放进 payload.messages[i].attachments。

- 图片（type 3）：message_resource.db 的 packed_info 里有文件 md5 → msg/attach/<md5(会话)>/<YYYY-MM>/Img/<md5>[ _h| _t].dat，
  优先原图 > 高清 > 缩略图；用 wx_img.dec 解密（wxgf 用 ffmpeg 转 jpg）。
- 表情包（type 47）：消息 XML 的 cdnurl（微信 CDN 明文图，仅限 qq/qpic/weixin 域名）。
- 视频（type 43）：只传封面 msg/video/<YYYY-MM>/<md5>_thumb.jpg，不传原片。
任何一步失败都返回 None，调用方照常推 [图片] 占位，不影响推送。临时文件放 0700 目录，用完即删。
"""
import glob, hashlib, html, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request, uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
import wx_img

MAX_UP = 2 * 1024 * 1024        # 本机压缩目标；服务端上限 10MiB
STICKER_MAX = 5 * 1024 * 1024
STICKER_HOSTS = re.compile(r'^https?://[A-Za-z0-9.-]+\.(qpic\.cn|weixin\.qq\.com|wechat\.com|qq\.com)(:\d+)?/')
MEDIA_TYPES = (3, 43, 47)


def sniff(b):
    if b[:3] == b'\xff\xd8\xff':
        return 'image/jpeg', 'jpg'
    if b[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png', 'png'
    if b[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif', 'gif'
    if b[:4] == b'RIFF' and b[8:12] == b'WEBP':
        return 'image/webp', 'webp'
    return None, None


def _acc():
    xw = wxconf.path('wechatDataDir')
    c = [d for d in glob.glob(os.path.join(xw, wxconf.wxid() + '*')) if os.path.isdir(os.path.join(d, 'msg'))]
    return c[0] if c else os.path.join(xw, wxconf.wxid())


def _shrink(raw, tmp):
    """超过 MAX_UP 的静态图用 sips 缩到 2048px / jpeg 75。gif 太大就放弃（返回 None）。"""
    if len(raw) <= MAX_UP:
        return raw
    mime, ext = sniff(raw)
    if mime == 'image/gif' or not os.path.exists('/usr/bin/sips'):
        return None
    src = os.path.join(tmp, 'big.' + (ext or 'bin'))
    out = os.path.join(tmp, 'small.jpg')
    open(src, 'wb').write(raw)
    for px, q in ((2048, 75), (1280, 65)):
        r = subprocess.run(['/usr/bin/sips', '-Z', str(px), '-s', 'format', 'jpeg', '-s', 'formatOptions', str(q), src, '--out', out],
                           capture_output=True, timeout=30)
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) <= MAX_UP:
            return open(out, 'rb').read()
    return None


def _res_rows(res_db, chat_id, keys):
    """keys: [(local_id, create_time, type)] -> {(lid, ctime): md5}"""
    import sqlite3
    out = {}
    c = sqlite3.connect('file:%s?mode=ro' % res_db, uri=True)
    try:
        row = c.execute('select rowid from ChatName2Id where user_name=?', (chat_id,)).fetchone()
        for lid, ctime, lt in keys:
            q = c.execute('select packed_info from MessageResourceInfo where message_local_type=? and message_local_id=? and message_create_time=?'
                          + (' and chat_id=?' if row else ''), (lt, lid, ctime) + ((row[0],) if row else ())).fetchone()
            m = re.search(rb'([0-9a-f]{32})', (q[0] or b'') if q else b'')
            if m:
                out[(lid, ctime)] = m.group(1).decode()
    finally:
        c.close()
    return out


def _image_bytes(chat_id, md5, ctime, tmp):
    d = os.path.join(_acc(), 'msg/attach', hashlib.md5(chat_id.encode()).hexdigest())
    months = [time.strftime('%Y-%m', time.localtime(ctime)), time.strftime('%Y-%m', time.localtime(ctime - 86400))]
    key, xor = wx_img.load_key()
    for suf in ('', '_h', '_t'):
        for mon in months:
            f = os.path.join(d, mon, 'Img', md5 + suf + '.dat')
            if not os.path.exists(f):
                continue
            raw = wx_img.dec(open(f, 'rb').read(), key, xor)
            if sniff(raw)[0]:
                return raw, {'': 'orig', '_h': 'hd', '_t': 'thumb'}[suf]
            p = wx_img.to_jpg(raw, os.path.join(tmp, md5 + suf))  # wxgf -> jpg
            if p and p.endswith('.jpg') and os.path.exists(p):
                return open(p, 'rb').read(), {'': 'orig', '_h': 'hd', '_t': 'thumb'}[suf]
    return None, None


def _video_thumb(md5, ctime):
    vd = os.path.join(_acc(), 'msg', 'video')
    for mon in (time.strftime('%Y-%m', time.localtime(ctime)), time.strftime('%Y-%m', time.localtime(ctime - 86400))):
        f = os.path.join(vd, mon, md5 + '_thumb.jpg')
        if os.path.exists(f):
            return open(f, 'rb').read()
    return None


def _sticker(xml):
    attrs = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', xml or ''))
    url = html.unescape(attrs.get('cdnurl') or '')
    if not url or not STICKER_HOSTS.match(url):
        return None
    with urllib.request.urlopen(url, timeout=15) as r:
        raw = r.read(STICKER_MAX + 1)
    return raw if len(raw) <= STICKER_MAX else None


def upload(profile_path, raw, name, idem):
    p = json.load(open(profile_path))
    mime, _ = sniff(raw)
    if not mime and raw[4:8] == b'ftyp':  # 2026-12-19：朋友圈视频原片
        mime = 'video/mp4'
    b = uuid.uuid4().hex
    body = (('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\nContent-Type: %s\r\n\r\n' % (b, name, mime)).encode()
            + raw + ('\r\n--%s--\r\n' % b).encode())
    req = urllib.request.Request(p['serverUrl'].rstrip('/') + '/api/webhook/routine/' + p['routineId'] + '/attachments', data=body, method='POST',
                                 headers={'Content-Type': 'multipart/form-data; boundary=' + b, 'X-Webhook-Secret': p['webhookSecret'],
                                          'X-Idempotency-Key': idem[:128]})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def attach(chat_id, items, res_db_fn, profile_path, log, limit=6, uploader=None):
    """items：wx_watch 的消息 dict，内部字段 _lid/_ctime/_xml/_svr。成功的就加 attachments=[resp]。"""
    want = [m for m in items if m.get('type') in MEDIA_TYPES][-limit:]
    if not want:
        return
    tmp = tempfile.mkdtemp(prefix='wxmedia-')
    os.chmod(tmp, 0o700)
    try:
        md5s = {}
        need = [(m['_lid'], m['_ctime'], m['type']) for m in want if m['type'] in (3, 43)]
        if need:
            try:
                md5s = _res_rows(res_db_fn(), chat_id, need)
            except Exception as e:
                log({'event': 'media_error', 'stage': 'resource', 'error': repr(e)[:200]})
        for m in want:
            t = m['type']
            src = None
            try:
                if t == 3:
                    h = md5s.get((m['_lid'], m['_ctime']))
                    raw, src = _image_bytes(chat_id, h, m['_ctime'], tmp) if h else (None, None)
                elif t == 43:
                    h = md5s.get((m['_lid'], m['_ctime']))
                    raw = _video_thumb(h, m['_ctime']) if h else None
                else:
                    raw = _sticker(m.get('_xml'))
                if not raw:
                    log({'event': 'media_skip', 'type': t, 'reason': 'not_found'}); continue
                raw = _shrink(raw, tmp)
                mime, ext = sniff(raw or b'')
                if not mime:
                    log({'event': 'media_skip', 'type': t, 'reason': 'format_or_size'}); continue
                kind = {3: 'img', 43: 'video-cover', 47: 'sticker'}[t]
                idem = 'wx-%s' % hashlib.sha256(('%s|%s|%s|%s' % (chat_id, m.get('_svr'), m['_lid'], m['_ctime'])).encode()).hexdigest()[:40]
                resp = (uploader or upload)(profile_path, raw, '%s-%s.%s' % (kind, time.strftime('%Y%m%d-%H%M%S', time.localtime(m['_ctime'])), ext), idem)
                if isinstance(resp, dict) and resp.get('url'):
                    m['attachments'] = [resp]
                    log({'event': 'media_uploaded', 'type': t, 'bytes': len(raw), **({'src': src} if src else {})})
            except Exception as e:
                log({'event': 'media_error', 'type': t, 'error': repr(e)[:200]})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
