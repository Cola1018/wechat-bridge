#!/usr/bin/env python3
"""wx_sns_feed.py — 朋友圈新动态逐条推到发布人的私聊 topic（wx:<username>，和他的微信私聊同一个群）。

2026-12-19 用户要求（群「朋友圈新动态实时同步」）：每刷到一条新动态就推；推到「我和他私聊」的群，没有就自动建；
静默推（wake=false：不提醒、不唤醒 Agent）。开关 wechat.config.json 的 snsFeed（默认关）。

两张表（sns.db）：
- SnsTopItem_1：朋友圈入口「新动态」红点的数据源，服务端近实时写入（tid / username / create_time），没有正文。
  只用来发现「有新动态还没进正文库」→ 触发一次锁屏刷新。近 7 天约 84% 的动态会出现在这里，其余等下一次刷新。
- SnsTimeLine：正文，只有客户端刷新过朋友圈才会进库。推送以这里为准：新进库、createTime 在开关打开之后、
  且不早于 snsFeedMaxAgeHours 的别人的动态，每条推一次（state.json 的 snsfeed.pushed 去重）。

刷新（snsFeedRefresh，默认关）：红点表里有正文库没有的 tid，最早一条等满 snsFeedDebounceSec 后，若距上次刷新
≥ snsFeedMinGapSec，就起子进程 `wx_sns_feed.py refresh`：已锁屏直接刷；未锁屏且键鼠空闲 ≥ snsFeedIdleSec 先锁屏再刷
（snsFeedLockIfIdle）；否则（有人在用电脑）跳过，下一轮再看。子进程不阻塞 wx_watch 主循环。
配图（mediaUpload 开着时）：按 <media><url|thumb key token> 从微信 CDN 下载、ISAAC64 解密、上传例程附件，
放进 payload.messages[0].attachments（与微信图片消息同一格式，Web 直接渲染）。
视频（2026-12-19）：<media><type>6 的 <url> 在 *.video.qq.com，token 带在 URL 查询串里；下载后用 <enc key> 作种子的
ISAAC64 密钥流 XOR 前 128KB 即得 mp4（封面 <thumb> 同一 key 整文件 XOR）。≤ snsFeedVideoMaxMB 传原片，否则只传封面。
"""
import hashlib, html, json, os, re, sqlite3, subprocess, sys, tempfile, time, urllib.request, shutil

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wxconf

REL = 'sns/sns.db'
SNS_HOSTS = re.compile(r'^https?://[A-Za-z0-9.-]+\.(qpic\.cn|qlogo\.cn|weixin\.qq\.com|wechat\.com|video\.qq\.com)(:\d+)?/')
IMG_MAX = 8 * 1024 * 1024
VIDEO_MAX = 50 * 1024 * 1024
VIDEO_ENC_LEN = 0x20000  # 朋友圈视频只加密前 128KB


def _s(v):
    return v.decode('utf-8', 'replace') if isinstance(v, bytes) else (v or '')


def _xml(x, tag):
    m = re.search(r'<%s>(.*?)</%s>' % (tag, tag), x, re.S)
    return html.unescape(re.sub(r'<!\[CDATA\[|\]\]>', '', m.group(1))).strip() if m else ''


def parse(x):
    """SnsTimeLine.content → dict（正文、链接、位置、媒体列表）。"""
    co = re.search(r'<ContentObject>(.*?)</ContentObject>', x, re.S)
    co = co.group(1) if co else ''
    ff = re.search(r'<finderFeed>(.*?)</finderFeed>', co, re.S)  # 视频号分享：嵌套的 mediaList 是视频号的，不是动态配图
    finder = ''
    if ff:
        co = co.replace(ff.group(0), '')
        finder = '[视频号] %s%s' % (_xml(ff.group(1), 'nickname'), ('：' + _xml(ff.group(1), 'desc')[:300]) if _xml(ff.group(1), 'desc') else '')
    ctype = re.match(r'.*?<type>(\d+)</type>', re.sub(r'<mediaList>.*?</mediaList>', '', co, flags=re.S), re.S)
    medias = []
    for m in re.findall(r'<media>(.*?)</media>', co, re.S):
        mt = re.search(r'<type>(\d+)</type>', m)
        video = bool(mt and mt.group(1) == '6')
        m = re.sub(r'<LivePhoto>.*?</LivePhoto>', '', m, flags=re.S)  # 实况照片按图片处理，内嵌的短视频不取
        t = re.search(r'<thumb([^>]*)>(.*?)</thumb>', m, re.S) if video else re.search(r'<url([^>]*)>(.*?)</url>', m, re.S)
        if not t and not video:
            t = re.search(r'<thumb([^>]*)>(.*?)</thumb>', m, re.S)
        if t:
            md = {'video': video, 'attrs': dict(re.findall(r'(\w+)="([^"]*)"', t.group(1))), 'url': html.unescape(t.group(2).strip())}
            enc = re.search(r'<enc key="(\d+)"', m)
            if enc:
                md['enc'] = enc.group(1)
            v = re.search(r'<url([^>]*)>(.*?)</url>', m, re.S) if video else None
            if v:
                md['video_url'] = html.unescape(v.group(2).strip())
                md['video_attrs'] = dict(re.findall(r'(\w+)="([^"]*)"', v.group(1)))
                dur = re.search(r'<videoDuration>([\d.]+)</videoDuration>', m)
                md['seconds'] = round(float(dur.group(1)), 1) if dur else None
            medias.append(md)
    loc = re.search(r'<location [^>]*poiName="([^"]*)"', x)
    title = _xml(co, 'title')
    url = _xml(co, 'contentUrl')
    if ctype and ctype.group(1) == '15':  # 视频动态：title/contentUrl 是「微信版本过低」兜底页，不当链接
        title = url = ''
    return {'text': _xml(x, 'contentDesc'), 'title': title, 'url': url if url.startswith(('http://', 'https://')) else '',
            'ctype': int(ctype.group(1)) if ctype else 0, 'medias': medias, 'finder': finder, 'location': html.unescape(loc.group(1)) if loc and loc.group(1) else ''}


def render(p, n_video):
    """正文（给人和 AI 看的纯文本）。"""
    parts = []
    if p['text']:
        parts.append(p['text'])
    if p.get('finder'):
        parts.append(p['finder'])
    elif p['title'] or p['url']:
        parts.append('[链接] %s%s' % (p['title'], (' ' + p['url']) if p['url'] else ''))
    imgs = len(p['medias']) - n_video
    if p.get('finder'):
        pass
    elif not p['text'] and not p['title']:
        parts.append('[视频]' if n_video else ('[图片]' if imgs else '[动态]'))
    elif p['medias'] and not p['title']:
        parts.append('[%s]' % ('视频' if n_video else '%d 张图' % imgs))
    if p['location']:
        parts.append('[位置] ' + p['location'])
    return '\n'.join(parts)


class TooLarge(Exception):
    pass


def cdn_get(u, at, cap, timeout=15):
    """从微信 CDN 下载。token 在属性里就拼到 URL 上；视频的 token 本来就在查询串里。地址不合规返回 None，超 cap 抛 TooLarge。"""
    if not SNS_HOSTS.match(u):
        return None
    if at.get('token'):
        u = u + ('&' if '?' in u else '?') + 'token=%s&idx=%s' % (at['token'], at.get('enc_idx') or '1')
    elif 'token=' not in u:
        return None
    req = urllib.request.Request(u, headers={'User-Agent': 'MicroMessenger'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(cap + 1)
    if len(raw) > cap:
        raise TooLarge(cap)
    return raw


def _seeds(media, at):
    return [k for k in dict.fromkeys((at.get('key'), media.get('enc'))) if k and k.isdigit()]


def _xor(raw, seed, n):
    sys.path.insert(0, HERE)
    import wx_isaac64
    n = min(n, len(raw))
    ks = wx_isaac64.keystream(int(seed), n)
    return bytes(a ^ b for a, b in zip(raw[:n], ks)) + raw[n:]


def is_mp4(raw):
    return bool(raw) and raw[4:8] == b'ftyp'


def fetch_image(media):
    """下载并解密一张朋友圈图（或视频封面），返回 bytes；失败返回 None。"""
    sys.path.insert(0, HERE)
    import wx_media
    at = media['attrs']
    try:
        raw = cdn_get(media['url'], at, IMG_MAX)
    except TooLarge:
        return None
    if not raw:
        return None
    if wx_media.sniff(raw)[0]:
        return raw
    for k in _seeds(media, at):  # 图片：<url key>；视频封面：<enc key>（thumb 的 key 属性为空）
        d = _xor(raw, k, len(raw))
        if wx_media.sniff(d)[0]:
            return d
    return None


def fetch_video(media, cap=VIDEO_MAX):
    """下载并解密朋友圈视频原片，返回 mp4 bytes；地址缺失/解不开返回 None，超 cap 抛 TooLarge。"""
    if not media.get('video_url'):
        return None
    at = media.get('video_attrs') or {}
    raw = cdn_get(media['video_url'], at, cap, timeout=60)
    if not raw:
        return None
    if is_mp4(raw):
        return raw
    for k in _seeds(media, at):
        d = _xor(raw, k, VIDEO_ENC_LEN)
        if is_mp4(d):
            return d
    return None


def attach_images(tid, ct, p, limit, uploader, log):
    sys.path.insert(0, HERE)
    import wx_media
    out = []
    tmp = tempfile.mkdtemp(prefix='wxsnsfeed-'); os.chmod(tmp, 0o700)
    try:
        vmax = int(float(wxconf.get('snsFeedVideoMaxMB')) * 1024 * 1024)
        for i, m in enumerate(p['medias'][:limit]):
            try:
                if m['video'] and vmax > 0:
                    try:
                        raw = fetch_video(m, vmax)
                    except TooLarge:
                        raw = None
                        log({'event': 'snsfeed_media_skip', 'index': i, 'reason': 'video_too_large'})
                    except Exception as e:
                        raw = None
                        log({'event': 'snsfeed_media_error', 'index': i, 'stage': 'video', 'error': repr(e)[:200]})
                    if raw:
                        name = 'moment-%s-%d.mp4' % (time.strftime('%Y%m%d-%H%M%S', time.localtime(ct)), i + 1)
                        resp = uploader(raw, name, 'wxsns-%s' % hashlib.sha256(('%s|%d|video' % (tid, i)).encode()).hexdigest()[:40])
                        if isinstance(resp, dict) and resp.get('url'):
                            out.append(resp)
                            log({'event': 'snsfeed_media_video', 'index': i, 'bytes': len(raw)})
                            continue
                raw = fetch_image(m)  # 图片，或视频没拿到原片时退回封面
                raw = wx_media._shrink(raw, tmp) if raw else None
                mime, ext = wx_media.sniff(raw or b'')
                if not mime:
                    log({'event': 'snsfeed_media_skip', 'index': i}); continue
                name = 'moment-%s-%d.%s' % (time.strftime('%Y%m%d-%H%M%S', time.localtime(ct)), i + 1, ext)
                resp = uploader(raw, name, 'wxsns-%s' % hashlib.sha256(('%s|%d' % (tid, i)).encode()).hexdigest()[:40])
                if isinstance(resp, dict) and resp.get('url'):
                    out.append(resp)
            except Exception as e:
                log({'event': 'snsfeed_media_error', 'index': i, 'error': repr(e)[:200]})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def _idle_sec():
    try:
        o = subprocess.run(['/usr/sbin/ioreg', '-c', 'IOHIDSystem'], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r'"HIDIdleTime" = (\d+)', o)
        return int(m.group(1)) / 1e9 if m else 0
    except Exception:
        return 0


def refresh_main():
    """子进程入口：按锁屏/空闲规则刷一次朋友圈（只看顶部一屏），打印一行 JSON。"""
    sys.path.insert(0, HERE)
    import wx_gui
    try:
        s = wx_gui.status()
        if s['state'] != 'locked':
            idle = _idle_sec()
            if not wxconf.get('snsFeedLockIfIdle') or idle < int(wxconf.get('snsFeedIdleSec')):
                print(json.dumps({'ok': False, 'code': 'busy', 'state': s['state'], 'idle': int(idle)})); return 3
            wx_gui.lu('lock')
            time.sleep(2.0)
        try:
            r = wx_gui.moments(max_pages=int(wxconf.get('snsFeedRefreshPages')))
        except wx_gui.GuiError as e:
            if e.code != 'yield':
                raise
            time.sleep(65)  # 实测锁屏后首次操作常 75，冷却约 1 分钟后重试一次即成功（见 runbook）
            if wx_gui.status()['state'] != 'locked':
                print(json.dumps({'ok': False, 'code': 'busy', 'state': 'unlocked_after_yield'})); return 3
            r = wx_gui.moments(max_pages=int(wxconf.get('snsFeedRefreshPages')))
        print(json.dumps(r, ensure_ascii=False)); return 0
    except wx_gui.GuiError as e:
        print(json.dumps({'ok': False, 'code': e.code, 'error': str(e)[:200]}, ensure_ascii=False)); return 2


class Refresher:
    """wx_watch 进程内的刷新子进程管理（每个进程一个）。"""
    proc = None
    out = None
    last_rc = None

    @classmethod
    def busy(cls, log):
        if not cls.proc:
            return False
        rc = cls.proc.poll()
        if rc is None:
            return True
        try:
            cls.out.seek(0); res = cls.out.read().strip().splitlines()[-1:] or ['']
            log({'event': 'snsfeed_refresh_done', 'rc': rc, 'result': res[0][:300]})
            cls.last_rc = rc
        finally:
            cls.out.close(); cls.proc = None; cls.out = None
        return False

    @classmethod
    def start(cls, log):
        cls.out = tempfile.TemporaryFile(mode='w+')
        cls.proc = subprocess.Popen([wxconf.path('python'), '-u', os.path.abspath(__file__), 'refresh'], cwd=HERE,
                                    env=wxconf.child_env({'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'HOME': os.path.expanduser('~')}),
                                    stdout=cls.out, stderr=subprocess.STDOUT)
        log({'event': 'snsfeed_refresh_start', 'pid': cls.proc.pid})


def poll(state, *, decrypt, mt, names, heads, self_id, push, log, uploader=None, dry=False, dry_hours=0, now=None):
    """wx_watch 每轮调用。push(topic_parts, message, title, payload, idem)；就地改 state['snsfeed']，调用方落盘。"""
    st = state.setdefault('snsfeed', {})
    now = now or time.time()
    max_age = float(wxconf.get('snsFeedMaxAgeHours')) * 3600
    if dry and dry_hours:
        st = {'since': now - dry_hours * 3600, 'pushed': {}, 'pending': {}}
    first = 'since' not in st
    m = mt(REL)
    if m != st.get('mt') or first or dry:
        con = sqlite3.connect('file:%s?mode=ro' % decrypt(REL), uri=True, timeout=5)
        con.text_factory = bytes
        try:
            tl = {}
            for tid, u, x in con.execute('select tid, user_name, content from SnsTimeLine'):
                x = _s(x)
                c = re.search(r'<createTime>(\d+)</createTime>', x)
                if c:
                    tl[str(tid)] = (int(c.group(1)), _s(u) or _xml(x, 'username'), x)
            top_max = con.execute('select coalesce(max(rowid), 0) from SnsTopItem_1').fetchone()[0]
            if first:
                st.update({'since': int(now), 'pushed': {}, 'pending': {}, 'top_rowid': top_max, 'mt': m})
                log({'event': 'snsfeed_baseline', 'timeline': len(tl), 'top_rowid': top_max})
                return
            if top_max < st.get('top_rowid', 0):
                log({'event': 'snsfeed_top_reset', 'old': st.get('top_rowid'), 'top': top_max})
                st['top_rowid'] = 0
            pend = st.setdefault('pending', {})
            for tid, u, c in con.execute('select tid, username, create_time from SnsTopItem_1 where rowid > ? order by rowid', (st.get('top_rowid', 0),)):
                tid = str(tid)
                if tid not in tl and _s(u) != self_id and c >= now - max_age:
                    pend.setdefault(tid, int(now))
            st['top_rowid'] = top_max
            for tid in [t for t in pend if t in tl]:
                pend.pop(tid)
        finally:
            con.close()
        st['mt'] = m
        pushed = st.setdefault('pushed', {})
        new = sorted(((c, tid, u, x) for tid, (c, u, x) in tl.items()
                      if tid not in pushed and c >= st['since'] and c >= now - max_age and u and u != self_id), key=lambda r: r[0])
        per_round = int(wxconf.get('snsFeedPostsPerRound'))
        for c, tid, u, x in new[:per_round]:
            st['pending'].pop(tid, None)
            name = names.get(u, u)
            p = parse(x)
            n_video = sum(1 for md in p['medias'] if md['video'])
            body = render(p, n_video)
            atts = attach_images(tid, c, p, int(wxconf.get('snsFeedImageLimit')), uploader, log) if (uploader and p['medias']) else []
            hm = time.strftime('%H:%M' if time.strftime('%Y%m%d', time.localtime(c)) == time.strftime('%Y%m%d', time.localtime(now)) else '%m-%d %H:%M', time.localtime(c))
            msg = '[朋友圈] %s 发了动态：\n- %s %s〔动态ID %s〕' % (name, hm, body.replace('\n', '\n  ') + ' ', tid)
            item = {'time': hm, 'from': name, 'avatar': heads.get(u, ''), 'self': False, 'text': '[朋友圈] ' + body[:2000], 'type': 1, 'at_me': False}
            if atts:
                item['attachments'] = atts
            payload = {'source': 'wechat', 'event': 'sns_post', 'chatId': u, 'chat': name, 'group': False, 'messages': [item],
                       'post': {'tid': tid, 'createTime': c, 'text': p['text'][:4000], 'title': p['title'] or None, 'url': p['url'] or None,
                                'media': len(p['medias']), 'video': n_video > 0, 'location': p['location'] or None}}
            idem = 'wxsns-post-' + hashlib.sha256(tid.encode()).hexdigest()[:32]
            if dry:
                log({'event': 'dry_run', 'kind': 'sns_post', 'topic': 'wx:' + u, 'message': msg, 'payload': payload})
            else:
                try:
                    push(('wx', u), msg, '微信私聊 · %s' % name, payload, idem)
                except Exception as e:
                    log({'event': 'snsfeed_push_error', 'tid': tid, 'error': repr(e)[:300]})
                    continue  # 不记 pushed，下一轮重试（同一 idem 服务端去重）
            pushed[tid] = c
        for tid in [t for t, c in pushed.items() if c < now - max_age - 86400]:
            pushed.pop(tid)
    pend = st.get('pending', {})
    for tid in [t for t, f in pend.items() if now - f > 7200]:  # 两小时还没进正文库就放弃等待（之后进库照样推）
        pend.pop(tid)
    if dry or not wxconf.get('snsFeedRefresh') or Refresher.busy(log):
        return
    if Refresher.last_rc == 3:  # 有人在用电脑没刷成：3 分钟后再试，不等满 snsFeedMinGapSec
        st['last_refresh'] = min(st.get('last_refresh', 0), int(now) - int(wxconf.get('snsFeedMinGapSec')) + 180)
        Refresher.last_rc = None
    if pend and now - min(pend.values()) >= int(wxconf.get('snsFeedDebounceSec')) \
            and now - st.get('last_refresh', 0) >= int(wxconf.get('snsFeedMinGapSec')):
        st['last_refresh'] = int(now)
        Refresher.start(log)


if __name__ == '__main__':
    if sys.argv[1:2] == ['refresh']:
        sys.exit(refresh_main())
    print(__doc__)
