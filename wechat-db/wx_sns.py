"""wx_sns.py — 朋友圈「消息」通知（赞 / 评论 / 回复）推到 Nia Teams 独立 topic `sns:notify`（群「朋友圈互动」）。

2026-11-30 用户要求。由 wx_watch 主循环每轮调用 poll()；开关 wechat.config.json 的 snsNotify（默认关）。
数据源：sns.db 的 SnsMessage_tmp3（微信「朋友圈 → 消息」列表，实时）。
  type 1=赞 2=评论（4 只有历史空记录，忽略）；del_status≠0 = 已删除，不推。
  feed_id 去掉最高位 = SnsTimeLine.tid（用来取原动态作者 + 摘要）。
  serialized_ref_buf 字段 1 = 被回复评论的作者：是我 → 「回复了你」。
分类：我的动态 → 「赞了/评论了你的」；别人动态里回复我 → 「回复了你」；其余（共同好友在我互动过的动态下）→ 「也赞了/也评论了」。
游标用 local_id（create_time 会乱序，同步晚到的记录时间更早）；首次只建基线不补推历史。
评论/回复：本轮新增合并成一条立即推；赞：攒 snsLikeBatchSec（默认 600s）后按动态汇总成一条。两者都是 wake="human"。
"""
import hashlib, json, re, sqlite3, time

TOPIC = ('sns', 'notify')
TITLE = '朋友圈互动'
REL = 'sns/sns.db'


def _s(v):
    return v.decode('utf-8', 'replace') if isinstance(v, bytes) else (v or '')


def _pb_str(buf, field):
    """protobuf 里取第一个 field 号为 field 的 length-delimited 字段（只为拿 username，解析失败返回空）。"""
    b = buf or b''
    i = 0
    def var():
        nonlocal i
        r = s = 0
        while True:
            x = b[i]; i += 1; r |= (x & 0x7f) << s; s += 7
            if x < 0x80:
                return r
    try:
        while i < len(b):
            k = var(); fn, wt = k >> 3, k & 7
            if wt == 0:
                var()
            elif wt == 2:
                n = var(); v = b[i:i + n]; i += n
                if fn == field:
                    return v.decode('utf-8', 'replace')
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            else:
                return ''
    except Exception:
        return ''
    return ''


def _xml(x, tag):
    m = re.search(r'<%s>(.*?)</%s>' % (tag, tag), x, re.S)
    return re.sub(r'<!\[CDATA\[|\]\]>', '', m.group(1)).strip() if m else ''


def _feed(con, fid, cache):
    if fid in cache:
        return cache[fid]
    row = None
    low = fid & 0x7FFFFFFFFFFFFFFF
    for k in (fid, low, low - (1 << 63)):  # 原值 / 去最高位 / 最高位置 1（有符号）
        row = con.execute('select tid, user_name, content from SnsTimeLine where tid = ?', (k,)).fetchone()
        if row:
            break
    if not row:
        cache[fid] = None
        return None
    x = _s(row[2])
    desc = re.sub(r'\s+', ' ', _xml(x, 'contentDesc'))
    if not desc:
        title = _xml(x, 'title')
        nmedia = len(re.findall(r'<media>', x))
        mtype = re.search(r'<media>.*?<type>(\d+)</type>', x, re.S)
        desc = ('[链接] ' + title) if title else ('[视频]' if mtype and mtype.group(1) == '6' else ('[图片]' if nmedia else '[动态]'))
    cache[fid] = {'tid': str(row[0]), 'owner': _s(row[1]) or _xml(x, 'username'), 'summary': desc[:20] + ('…' if len(desc) > 20 else '')}
    return cache[fid]


def _feed_label(f, self_id, names, actor=None):
    if not f:
        return '一条动态'
    who = '你' if f['owner'] == self_id else ('自己' if f['owner'] == actor else names.get(f['owner'], f['owner']))
    return '%s的「%s」' % (who, f['summary'])


def poll(state, *, decrypt, mt, names, heads, self_id, push, log, batch_sec=600, dry=False, dry_hours=0, force_flush=False, push_chat=None):
    """每轮调用一次。state 是 wx_watch 的 state dict（就地修改 state['sns']，由调用方落盘）。
    push_chat(topic_parts, message, title, payload, idem)：可选（snsToChat，2026-12-19），把跟我有关的赞/评论（scope mine/reply）
    另外逐条推到互动人的私聊 topic wx:<fromId>，和他的微信私聊、朋友圈新动态同一个群；sns:notify 汇总照旧。"""
    st = state.setdefault('sns', {})
    now = time.time()
    m = mt(REL)
    rows = []
    if m != st.get('mt') or dry:
        path = decrypt(REL)
        con = sqlite3.connect('file:%s?mode=ro' % path, uri=True, timeout=5)
        con.text_factory = bytes
        try:
            top = con.execute('select coalesce(max(local_id), 0) from SnsMessage_tmp3').fetchone()[0]
            if dry and dry_hours:
                r = con.execute('select coalesce(min(local_id), 0) from SnsMessage_tmp3 where create_time > ?', (now - dry_hours * 3600,)).fetchone()[0]
                st['last_id'] = (r - 1) if r else top
            if 'last_id' not in st or top < st['last_id']:  # 首次 / 表被重建：只建基线
                if 'last_id' in st:
                    log({'event': 'sns_reset', 'old': st['last_id'], 'top': top})
                st['last_id'] = top
                st['mt'] = m
                log({'event': 'sns_baseline', 'last_id': top})
                return
            cache = {}
            for lid, ct, typ, fid, fr, nick, content, ref, dele in con.execute(
                    'select local_id, create_time, type, feed_id, from_username, from_nickname, content, serialized_ref_buf, del_status '
                    'from SnsMessage_tmp3 where local_id > ? order by local_id', (st['last_id'],)):
                st['last_id'] = max(st['last_id'], lid)
                fr = _s(fr)
                if typ not in (1, 2) or (dele or 0) != 0 or fr == self_id:
                    continue
                f = _feed(con, fid, cache)
                mine = bool(f) and f['owner'] == self_id
                reply_me = typ == 2 and _pb_str(ref, 1) == self_id
                scope = 'mine' if mine and not reply_me else ('reply' if reply_me else 'also')
                rows.append({'_lid': lid, 'ts': ct, 'time': _hm(ct, now), 'kind': 'like' if typ == 1 else 'comment',
                             'scope': scope, 'from': names.get(fr) or _s(nick) or fr, 'fromId': fr, 'avatar': heads.get(fr, ''),
                             'text': _s(content)[:300] if typ == 2 else '', 'feed': f and {'tid': f['tid'], 'owner': names.get(f['owner'], f['owner']) if f['owner'] != self_id else '我',
                                                                                          'mine': mine, 'summary': f['summary']},
                             'feedLabel': _feed_label(f, self_id, names, fr)})
        finally:
            con.close()
        st['mt'] = m

    if push_chat:
        for r in rows:
            if r['scope'] == 'also':
                continue
            if r['kind'] == 'like':
                act = '赞了%s' % r['feedLabel']
            elif r['scope'] == 'reply':
                act = '在%s回复你：%s' % (r['feedLabel'], r['text'])
            else:
                act = '评论了%s：%s' % (r['feedLabel'], r['text'])
            msg = '[朋友圈] %s：\n- %s %s%s' % (r['from'], r['time'], act, _ref(r))
            item = {'time': r['time'], 'from': r['from'], 'avatar': r['avatar'], 'self': False, 'type': 1, 'at_me': False,
                    'text': '[朋友圈] %s %s' % ('赞了' if r['kind'] == 'like' else ('回复你' if r['scope'] == 'reply' else '评论了'),
                                               (r['feed'] or {}).get('summary', '') if r['kind'] == 'like' else r['text'])}
            payload = {'source': 'wechat', 'event': 'sns_' + r['kind'], 'chatId': r['fromId'], 'chat': r['from'], 'group': False,
                       'messages': [item], 'interaction': _clean(r)}
            idem = 'wxsns-act-' + hashlib.sha256(('%s|%s' % (r['fromId'], r['_lid'])).encode()).hexdigest()[:32]
            if dry:
                log({'event': 'dry_run', 'kind': 'sns_to_chat', 'topic': 'wx:' + r['fromId'], 'message': msg, 'payload': payload})
                continue
            try:
                push_chat(('wx', r['fromId']), msg, '微信私聊 · %s' % r['from'], payload, idem)
            except Exception as e:
                log({'event': 'sns_chat_push_error', 'from': r['fromId'], 'error': repr(e)[:300]})

        rows = [r for r in rows if r['scope'] == 'also']  # 跟我有关的已进个人群，汇总群（sns:notify）只留别人帖子下的互动

    comments = [r for r in rows if r['kind'] == 'comment']
    likes = st.setdefault('pending_likes', [])
    if push_chat:  # 改版前已排队的「跟我有关」的赞也剔掉
        likes[:] = [r for r in likes if r.get('scope') == 'also']
    for r in rows:
        if r['kind'] == 'like':
            if not likes:
                st['likes_since'] = now
            likes.append(r)

    def send(msg, payload):
        if dry:
            log({'event': 'dry_run', 'topic': ':'.join(TOPIC), 'message': msg, 'payload': payload})
            return
        try:
            push(msg, TITLE, payload)
        except Exception as e:
            log({'event': 'push_error', 'chat': TITLE, 'error': repr(e)})

    if comments:
        lines = []
        for r in comments:
            if r['scope'] == 'reply':
                act = '在%s回复你' % r['feedLabel']
            elif r['scope'] == 'mine':
                act = '评论了%s' % r['feedLabel']
            else:
                act = '也评论了 %s' % r['feedLabel']
            lines.append('- %s %s %s：%s%s' % (r['time'], r['from'], act, r['text'], _ref(r)))
        send('[朋友圈] 评论：\n' + '\n'.join(lines),
             {'source': 'wechat-sns', 'event': 'sns_comments', 'items': [_clean(r) for r in comments]})

    if likes and (dry or force_flush or now - st.get('likes_since', now) >= batch_sec):
        groups = {}
        for r in likes:
            k = (r['feed'] or {}).get('tid') or r['feedLabel'], r['scope'] == 'also'
            g = groups.setdefault(k, {'label': r['feedLabel'], 'also': r['scope'] == 'also', 'who': [], 'ref': _ref(r)})
            if r['from'] not in g['who']:
                g['who'].append(r['from'])
        t0, t1 = min(r['ts'] for r in likes), max(r['ts'] for r in likes)
        span = _hm(t0, now) + ('' if t1 - t0 < 60 else '–' + _hm(t1, now))
        lines = ['- %s ← %s%s%s' % (g['label'], '、'.join(g['who']), ' 也赞了' if g['also'] else '', g['ref']) for g in groups.values()]
        send('[朋友圈] 赞（%s）：\n%s' % (span, '\n'.join(lines)),
             {'source': 'wechat-sns', 'event': 'sns_likes', 'items': [_clean(r) for r in likes]})
        st['pending_likes'] = []
        st.pop('likes_since', None)


def _ref(r):
    """正文行尾带动态 ID（给群里的 AI 用 wx_moments(tid=…) / wx_moment_images(tid=…) 取原动态）。"""
    t = (r.get('feed') or {}).get('tid')
    return ' 〔动态ID %s〕' % t if t else ''


def _hm(ts, now):
    """今天的只写 HH:MM；晚到的旧记录带日期。"""
    same = time.strftime('%Y%m%d', time.localtime(ts)) == time.strftime('%Y%m%d', time.localtime(now))
    return time.strftime('%H:%M' if same else '%m-%d %H:%M', time.localtime(ts))


def _clean(r):
    return {k: v for k, v in r.items() if k not in ('ts', 'feedLabel', '_lid')}
