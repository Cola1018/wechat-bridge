#!/usr/bin/python3
"""testenv/run.py — 微信桥接的隔离测试：合成数据 + 假密钥加密库 + 本地 mock 例程，不碰真实微信库/密钥/例程。

流程：
  1. 在临时目录（0700）里按 cases.json 生成假微信 db_storage（与真库同样的 SQLCipher 页格式，用随机假密钥加密）、
     假 decrypted_keys.json、独立 wechat.config.json / state.json / push 目录（profile 指向本地 mock）。
  2. 起本地 mock 例程（127.0.0.1 随机端口，校验 HMAC、记录请求）。
  3. 用 WX_CONFIG 指向测试配置跑真实代码：wx_watch.py --once（再跑一次验证不重复推），
     然后以 stdio 起 wx_mcp.py 调 wx_recent_messages / wx_search_messages / wx_find_chats。
  4. 按 cases.json 的 expect_* 断言；全部通过退出 0，否则 1。默认结束删临时目录（--keep 保留）。

用法：/usr/bin/python3 ~/.nia/testenv/run.py [--keep] [-v] [--code <wechat-db 目录>]
      --code：测别处的代码（如 git worktree 里改好、还没部署的版本）；push/routine_push.py 也取该目录同级的 push/。
      --live-profile <profile.json>：改推到真实的「测试例程」（只能用专门的测试例程，会按合成会话建群）。
"""
import ctypes, ctypes.util, hashlib, hmac, http.server, json, os, re, secrets, shutil, sqlite3, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
NIA = os.path.dirname(HERE)
CODE = os.path.abspath(sys.argv[sys.argv.index('--code') + 1]) if '--code' in sys.argv else os.path.join(NIA, 'wechat-db')  # 待测代码（可指向 git worktree）
PY = '/usr/bin/python3'
PAGE, SALT, RESERVE = 4096, 16, 80
cc = ctypes.CDLL(ctypes.util.find_library('System'))
VERBOSE = '-v' in sys.argv


def aes_enc(key, iv, data):
    out = ctypes.create_string_buffer(len(data)); n = ctypes.c_size_t(0)
    if cc.CCCrypt(0, 0, 0, key, len(key), iv, data, len(data), out, len(data), ctypes.byref(n)) != 0:
        raise RuntimeError('CCCrypt encrypt failed')
    return out.raw[:n.value]


def encrypt_db(plain_path, dst, key):
    """wx_watch.dec_page 的逆过程：页 1 = salt + AES(明文[16:4016]) + iv + 64B 填充；其余页 = AES(明文[:4016]) + iv + 填充。"""
    buf = open(plain_path, 'rb').read()
    assert len(buf) % PAGE == 0 and buf[20] == RESERVE, 'plain db 必须 page_size=4096、reserve=80'
    out = bytearray()
    for i in range(len(buf) // PAGE):
        p = buf[i * PAGE:(i + 1) * PAGE]
        iv = secrets.token_bytes(16)
        if i == 0:
            out += secrets.token_bytes(SALT) + aes_enc(key, iv, p[SALT:PAGE - RESERVE])
        else:
            out += aes_enc(key, iv, p[:PAGE - RESERVE])
        out += iv + secrets.token_bytes(RESERVE - 16)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    open(dst, 'wb').write(bytes(out))


def new_plain(path, ddl):
    subprocess.run(['sqlite3', path, '.filectrl reserve_bytes %d' % RESERVE, 'pragma page_size=%d;' % PAGE,
                    'pragma journal_mode=delete;', ddl], check=True, capture_output=True)
    return sqlite3.connect(path)


def build(env, cases, now):
    """生成假 db_storage + 密钥文件，返回 (wxid, keys_file)。"""
    self_id = cases['self']
    wxid = self_id + '_t0st'
    store = os.path.join(env, 'xwechat_files', wxid, 'db_storage')
    work = os.path.join(env, 'build'); os.makedirs(work)
    keys = {}
    msgs = sorted(cases['messages'], key=lambda m: m['t'])
    for m in msgs:
        m['sender'] = self_id if m['sender'] == 'SELF' else m['sender']
        m['ts'] = int(now + m['t'])

    # contact
    p = os.path.join(work, 'contact.db')
    c = new_plain(p, "create table contact(id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, alias TEXT, encrypt_username TEXT, flag INTEGER, delete_flag INTEGER, verify_flag INTEGER, remark TEXT, remark_quan_pin TEXT, remark_pin_yin_initial TEXT, nick_name TEXT, pin_yin_initial TEXT, quan_pin TEXT, big_head_url TEXT, small_head_url TEXT, head_img_md5 TEXT, chat_room_notify INTEGER, is_in_chat_room INTEGER, description TEXT, extra_buffer BLOB, chat_room_type INTEGER);")
    for k in cases['contacts']:
        c.execute("insert into contact(username, alias, flag, delete_flag, remark, nick_name, quan_pin, remark_quan_pin, small_head_url, chat_room_notify) values (?,?,?,?,?,?,?,?,?,?)",
                  (k['username'], '', k.get('flag', 0), 0, k.get('remark', ''), k['nick_name'], '', '', 'https://wx.qlogo.cn/test/' + k['username'], k.get('chat_room_notify', 1)))
    c.commit(); c.close()

    # session：每个会话一行，last_timestamp = 最后一条消息时间
    p2 = os.path.join(work, 'session.db')
    c = new_plain(p2, "create table SessionTable(username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER, unread_first_msg_srv_id INTEGER, unread_first_pat_msg_local_id INTEGER, unread_first_pat_msg_sort_seq INTEGER, is_hidden INTEGER, summary TEXT, draft TEXT, status INTEGER, last_timestamp INTEGER, sort_timestamp INTEGER, last_clear_unread_timestamp INTEGER, last_msg_locald_id INTEGER, last_msg_type INTEGER, last_msg_sub_type INTEGER, last_msg_sender TEXT, last_sender_display_name TEXT, last_msg_ext_type INTEGER);")
    last = {}
    for m in msgs:
        last[m['chat']] = m
    for u, m in last.items():
        o = cases.get('sessions', {}).get(u, {})  # 可覆盖 unread / clear（clear 为相对 now 的秒数）
        c.execute("insert into SessionTable(username, unread_count, summary, last_timestamp, sort_timestamp, last_clear_unread_timestamp) values (?,?,?,?,?,?)",
                  (u, o.get('unread', 1), m['content'][:40], m['ts'], m['ts'], int(now + o['clear']) if 'clear' in o else 0))
    c.commit(); c.close()

    # message_0：Name2Id + 每个会话一张 Msg_<md5>
    p3 = os.path.join(work, 'message_0.db')
    c = new_plain(p3, "create table Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
    rid = {}
    for k in cases['contacts']:
        c.execute("insert into Name2Id(user_name, is_session) values (?, 1)", (k['username'],))
        rid[k['username']] = c.execute("select rowid from Name2Id where user_name=?", (k['username'],)).fetchone()[0]
    import zstandard
    zc = zstandard.ZstdCompressor()
    made = set()
    for seq, m in enumerate(msgs, 1):
        tbl = 'Msg_' + hashlib.md5(m['chat'].encode()).hexdigest()
        if tbl not in made:
            c.execute(f"create table {tbl}(local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, local_type INTEGER, sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, status INTEGER, upload_status INTEGER, download_status INTEGER, server_seq INTEGER, origin_source INTEGER, source TEXT, message_content TEXT, compress_content TEXT, packed_info_data BLOB, WCDB_CT_message_content INTEGER DEFAULT NULL, WCDB_CT_source INTEGER DEFAULT NULL)")
            made.add(tbl)
        body = m['content']
        if m['chat'].endswith('@chatroom') and m['sender'] != self_id:
            body = m['sender'] + ':\n' + body
        content, ct = (zc.compress(body.encode()), 4) if m.get('zstd') else (body, 0)
        src = '<msgsource><atuserlist>%s</atuserlist></msgsource>' % ','.join(m['at']) if m.get('at') else ''
        c.execute(f"insert into {tbl}(server_id, local_type, sort_seq, real_sender_id, create_time, source, message_content, WCDB_CT_message_content) values (?,?,?,?,?,?,?,?)",
                  (900000 + seq, m['type'], m['ts'] * 1000 + seq, rid[m['sender']], m['ts'], src, content, ct))
    c.commit(); c.close()

    # sns：SnsTimeLine（正文 XML）+ SnsTopItem_1（红点表），列与真库一致
    p4 = os.path.join(work, 'sns.db')
    c = new_plain(p4, "create table SnsTimeLine(tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT, pack_info_buf BLOB);")
    c.execute("create table SnsTopItem_1(tid INTEGER, username TEXT, summary TEXT, create_time INTEGER, last_read_time INTEGER, is_read INTEGER)")
    c.execute("create table SnsMessage_tmp3(local_id INTEGER PRIMARY KEY, create_time INTEGER, type INTEGER, feed_id INTEGER, from_username TEXT, from_nickname TEXT, content TEXT, serialized_ref_buf BLOB, del_status INTEGER)")
    sns = cases.get('sns') or {}
    for x in sns.get('posts', []):
        u = self_id if x['user'] == 'SELF' else x['user']
        media = ''.join('<media><id>%d</id><type>2</type><url type="1" key="0" enc_idx="1">https://example.invalid/%d</url></media>' % (i, i) for i in range(x.get('medias', 0)))
        xml = ('<SnsDataItem><TimelineObject><id>%d</id><username>%s</username><createTime>%d</createTime><contentDesc>%s</contentDesc>'
               '<location latitude="0" longitude="0"/><ContentObject><title>%s</title><description></description><contentUrl>%s</contentUrl>'
               '<type>%d</type><mediaList>%s</mediaList></ContentObject></TimelineObject></SnsDataItem>'
               % (x['tid'], u, int(now + x['t']), x.get('desc', ''), x.get('title', ''), x.get('url', ''), 3 if x.get('url') else (1 if media else 2), media))
        c.execute("insert into SnsTimeLine(tid, user_name, content) values (?,?,?)", (x['tid'], u, xml))
    for x in sns.get('top', []):
        c.execute("insert into SnsTopItem_1(tid, username, summary, create_time, last_read_time, is_read) values (?,?,'',?,0,0)",
                  (x['tid'], x['user'], int(now + x['t'])))
    c.commit(); c.close()

    for rel, pp in (('contact/contact.db', p), ('session/session.db', p2), ('message/message_0.db', p3), ('sns/sns.db', p4)):
        key = secrets.token_bytes(32)
        keys[rel] = key.hex()
        encrypt_db(pp, os.path.join(store, rel), key)
    shutil.rmtree(work)
    kf = os.path.join(env, 'keys.json')
    json.dump({'wxid': wxid, 'keys_by_db': keys}, open(kf, 'w'))
    os.chmod(kf, 0o600)
    return wxid, kf


class Mock(http.server.BaseHTTPRequestHandler):
    secret, got, port = '', [], 0

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        sig = 'sha256=' + hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()
        ok = hmac.compare_digest(sig, self.headers.get('X-Hub-Signature-256', ''))
        self.got.append({'path': self.path, 'sig_ok': ok, 'ctx_keys': self.headers.get('X-Nia-Context-Keys'),
                         'idem': self.headers.get('Idempotency-Key'), 'body': json.loads(raw)})
        out = json.dumps({'groupChatId': 'test-gc'} if ok else {'error': 'bad sig'}).encode()
        self.send_response(200 if ok else 401); self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(out))); self.end_headers(); self.wfile.write(out)

    def log_message(self, *a):
        pass


def topic_key(*parts):  # 与 push/routine_push.topic_key 一致
    s = ':'.join(str(p) for p in parts)
    return re.sub(r'[^A-Za-z0-9.:/]', lambda m: '-%02x' % ord(m.group()) if ord(m.group()) < 256 else '-u%04x' % ord(m.group()), s)[:256]


class T:
    fails = 0

    @classmethod
    def check(cls, ok, name, detail=''):
        print(('  PASS ' if ok else '  FAIL ') + name + ('' if ok or not detail else '  → ' + detail))
        cls.fails += 0 if ok else 1


def run_watch(env, cfg, label):
    r = subprocess.run([PY, '-u', 'wx_watch.py', '--once'], cwd=CODE, capture_output=True, text=True, timeout=120,
                       env={'PATH': '/usr/bin:/bin', 'HOME': os.path.expanduser('~'), 'WX_CONFIG': cfg})
    evs = []
    for l in r.stdout.splitlines():
        try:
            evs.append(json.loads(l))
        except ValueError:
            pass
    if VERBOSE:
        print(r.stdout[-3000:], r.stderr[-2000:])
    T.check(r.returncode == 0 and not any(e.get('event') in ('error', 'push_error') for e in evs),
            '%s: wx_watch --once 退出 0 且无 error' % label, (r.stderr or json.dumps(evs, ensure_ascii=False))[-600:])
    return evs


def setup(cases, now, live, extra=None, state_extra=None):
    """建一套隔离环境（假库 + 配置 + state + mock profile），返回 (env, cfg, push)。"""
    env = tempfile.mkdtemp(prefix='wxtest-'); os.chmod(env, 0o700)
    wxid, kf = build(env, cases, now)
    push = os.path.join(env, 'push'); os.makedirs(push)
    pushsrc = os.path.join(os.path.dirname(CODE), 'push')
    os.symlink(os.path.join(pushsrc, 'routine_push.py'), os.path.join(push, 'routine_push.py'))
    os.symlink(os.path.join(pushsrc, 'source-mcp-wechat.json'), os.path.join(push, 'source-mcp-wechat.json'))
    if live:
        os.symlink(os.path.abspath(live), os.path.join(push, 'profile-wechat.json'))
    else:
        json.dump({'serverUrl': 'http://127.0.0.1:%d' % Mock.port, 'routineId': 'testenv', 'webhookSecret': Mock.secret},
                  open(os.path.join(push, 'profile-wechat.json'), 'w'))
    cfg = os.path.join(env, 'wechat.config.json')
    j = lambda *p: os.path.join(env, *p)
    json.dump(dict({'wechatDataDir': j('xwechat_files'), 'wxid': wxid, 'selfId': cases['self'], 'dbKeysFile': kf, 'imageKeyFile': j('nokey.json'),
                    'plainDir': j('plain'), 'stateFile': j('state.json'), 'voiceCacheDb': j('voice_cache.db'), 'imgOutDir': j('img'),
                    'asrModelDir': j('models'), 'logsDir': j('logs'), 'wechatDbDir': CODE, 'pushDir': push,
                    'python': PY, 'asrPython': '/usr/bin/false', 'lockedUse': '/usr/bin/false',
                    'mediaUpload': False, 'snsNotify': False, 'pollIntervalSec': 1}, **(extra or {})), open(cfg, 'w'))
    # 基线：所有会话游标拨到 1 小时前（等价于「上次推送以来」）
    json.dump(dict({'seen': {k['username']: int(now - 3600) for k in cases['contacts']}}, **(state_extra or {})), open(j('state.json'), 'w'))
    return env, cfg, push


def watch_suite(cases, cfg, push, live, expect, label):
    """wx_watch 跑两轮 --once：第 1 轮按 expect 断言推送，第 2 轮不重复推。"""
    print('[wx_watch%s] 首次 --once' % label)
    Mock.got.clear()
    evs = run_watch(None, cfg, label + '第 1 轮')
    pushed = [e for e in evs if e.get('event') == 'pushed']
    T.check(len(pushed) == len(expect), '%s推送条数 = %d' % (label, len(expect)), 'got %d' % len(pushed))
    if not live:
        got = {g['body']['payload'].get('chatId'): g for g in Mock.got}
        T.check(all(g['sig_ok'] for g in Mock.got), '所有请求 HMAC 签名有效')
        T.check(set(got) == {e['chat'] for e in expect}, '%s推送的会话集合正确（过滤免打扰/公众号/文件传输助手）' % label, str(sorted(got)))
        for e in expect:
            g = got.get(e['chat'])
            if not g:
                continue
            b = g['body']
            T.check(b['source']['topicKey'] == topic_key('wx', e['chat']), '%s topicKey' % e['chat'], b['source']['topicKey'])
            T.check(b.get('wake', True) == e['wake'] and b['payload']['event'] == e['event'], '%s wake=%s event=%s' % (e['chat'], e['wake'], e['event']),
                    'got wake=%r event=%r' % (b.get('wake', True), b['payload']['event']))
            T.check(b.get('muted') == e.get('muted'), '%s muted=%s' % (e['chat'], e.get('muted')), 'got %r' % b.get('muted'))
            T.check(g['ctx_keys'] == 'chatId' and (b['source'].get('mcp') or {}).get('clientId') == 'mac-wechat', '%s 带 source.mcp 与 X-Nia-Context-Keys' % e['chat'])
            body_lines = b['message'].split('\n')[1:]
            stripped = [re.sub(r'^- \d\d:\d\d ', '', l) for l in body_lines]
            T.check(all(re.match(r'^- \d\d:\d\d ', l) for l in body_lines) and stripped == e['lines'],
                    '%s 正文逐行一致（%d 行）' % (e['chat'], len(e['lines'])), json.dumps(stripped, ensure_ascii=False))
            pm = b['payload']['messages']
            T.check(len(pm) == len(e['lines']) and all(m.get('from') and m.get('avatar', '').startswith('https://') for m in pm),
                    '%s payload.messages 条数/from/avatar' % e['chat'])
            locs = [m['text'] for m in pm if m.get('type') == 48]
            T.check(all(t in e['lines'] or any(l.endswith(t) for l in e['lines']) for t in locs), '%s payload 位置文本与正文一致' % e['chat'])
            for a in e.get('absent', []):
                T.check(a not in b['message'], '%s 不含「%s」' % (e['chat'], a))
        n0 = len(Mock.got)
    print('[wx_watch%s] 第 2 轮 --once（无新消息）' % label)
    evs2 = run_watch(None, cfg, label + '第 2 轮')
    T.check(not [e for e in evs2 if e.get('event') == 'pushed'], '%s第 2 轮不重复推送' % label)
    if not live:
        T.check(len(Mock.got) == n0, 'mock 未收到额外请求')
    T.check(not os.path.exists(os.path.join(push, 'spool.jsonl')) or not open(os.path.join(push, 'spool.jsonl')).read().strip(), '无 spool 积压')


def sns_suite(cases, now):
    """snsFeed：新动态推到发布人的私聊 topic（wake=false），红点表里没正文的进 pending，第 2 轮不重复。"""
    print('[wx_watch·snsFeed] 首次 --once')
    env, cfg, push = setup(cases, now, None, {'snsFeed': True}, {'snsfeed': {'since': int(now - 3600), 'pushed': {}, 'pending': {}, 'top_rowid': 0}})
    Mock.got.clear()
    evs = run_watch(None, cfg, 'snsFeed 第 1 轮')
    T.check(not any(e.get('event', '').startswith('snsfeed_') and 'error' in e.get('event', '') for e in evs), 'snsFeed 无 snsfeed_*error',
            json.dumps([e for e in evs if 'error' in e.get('event', '')], ensure_ascii=False)[:400])
    got = {g['body']['payload'].get('chatId'): g for g in Mock.got if g['body']['payload'].get('event') == 'sns_post'}
    T.check(set(got) == {e['chat'] for e in cases['expect_sns']}, 'snsFeed 推送的发布人集合正确（不推自己、不推开关前的旧动态、无私聊会话的也推）', str(sorted(got)))
    for e in cases['expect_sns']:
        g = got.get(e['chat'])
        if not g:
            continue
        b = g['body']
        T.check(b['source']['topicKey'] == topic_key('wx', e['chat']), '%s 朋友圈 topicKey = 私聊 topic' % e['chat'], b['source']['topicKey'])
        T.check(b.get('wake') is False, '%s 朋友圈 wake=false' % e['chat'], repr(b.get('wake')))
        T.check(b.get('title') == e['title'], '%s 朋友圈 title' % e['chat'], repr(b.get('title')))
        for sub in e['contains']:
            T.check(sub in b['message'], '%s 朋友圈正文含「%s」' % (e['chat'], sub[:30]), b['message'][:300])
        pm = b['payload'].get('messages') or [{}]
        T.check(len(pm) == 1 and pm[0].get('text', '').startswith('[朋友圈] ') and b['payload'].get('post', {}).get('tid'), '%s payload.messages/post' % e['chat'])
    st = json.load(open(os.path.join(env, 'state.json')))
    pend = sorted((st.get('snsfeed') or {}).get('pending', {}))
    T.check(pend == cases['expect_sns_pending'], 'snsFeed 红点表里没正文的动态进 pending', str(pend))
    n0 = len(Mock.got)
    # 第 2 轮打开自动刷新：pending 非空、防抖 0 → 起刷新子进程（lockedUse=/usr/bin/false、不锁屏 → 子进程判定「有人在用」直接退出）
    c = json.load(open(cfg)); c.update({'snsFeedRefresh': True, 'snsFeedDebounceSec': 0, 'snsFeedLockIfIdle': False}); json.dump(c, open(cfg, 'w'))
    print('[wx_watch·snsFeed] 第 2 轮 --once（开自动刷新）')
    evs2 = run_watch(None, cfg, 'snsFeed 第 2 轮')
    T.check(len(Mock.got) == n0, 'snsFeed 第 2 轮不重复推送', str(len(Mock.got) - n0))
    T.check(any(e.get('event') == 'snsfeed_refresh_start' for e in evs2), 'snsFeed 有待刷动态时起刷新子进程')
    st2 = json.load(open(os.path.join(env, 'state.json')))
    T.check((st2.get('snsfeed') or {}).get('last_refresh', 0) > 0, 'snsFeed 记录 last_refresh')
    return env


def main():
    cases = json.load(open(os.path.join(HERE, 'cases.json')))
    live = sys.argv[sys.argv.index('--live-profile') + 1] if '--live-profile' in sys.argv else None
    now = time.time()
    srv = None
    envs = []
    try:
        if not live:
            Mock.secret = secrets.token_hex(16)
            srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Mock)
            Mock.port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        env, cfg, push = setup(cases, now, live); envs.append(env)
        watch_suite(cases, cfg, push, live, cases['expect_pushes'], '')
        if not live:  # muteSync：免打扰/折叠也推并带 muted（live 模式不跑，免得在测试例程多建群）
            env2, cfg2, push2 = setup(cases, now, live, {'muteSync': True}, {'muted': cases['mute_sync_state']}); envs.append(env2)
            watch_suite(cases, cfg2, push2, live, cases['expect_pushes_mute_sync'], '·muteSync ')

        if not live:
            envs.append(sns_suite(cases, now))

        print('[wx_mcp] stdio 调用')
        p = subprocess.Popen([PY, '-u', os.path.join(CODE, 'wx_mcp.py')], cwd=CODE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env={'PATH': '/usr/bin:/bin', 'HOME': os.path.expanduser('~'), 'WX_CONFIG': cfg})
        reqs = [{'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}]
        for i, x in enumerate(cases['expect_mcp'], 1):
            params = {'name': x['tool'], 'arguments': dict(x.get('args') or {})}
            if x.get('chat'):
                if i == 1:  # 第一条用绑定会话（_meta.niaTopicKey），其余显式 chatId
                    params['_meta'] = {'niaTopicKey': topic_key('wx', x['chat'])}
                else:
                    params['arguments']['chatId'] = x['chat']
            reqs.append({'jsonrpc': '2.0', 'id': i, 'method': 'tools/call', 'params': params})
        out, err = p.communicate('\n'.join(json.dumps(r, ensure_ascii=False) for r in reqs) + '\n', timeout=120)
        resp = {}
        for l in out.splitlines():
            try:
                r = json.loads(l); resp[r.get('id')] = r
            except ValueError:
                pass
        T.check(0 in resp and 'result' in resp[0], 'initialize', err[-300:])
        for i, x in enumerate(cases['expect_mcp'], 1):
            r = (resp.get(i) or {}).get('result') or {}
            txt = ''.join(c.get('text', '') for c in r.get('content', []))
            name = '%s %s' % (x['tool'], x.get('chat') or json.dumps(x.get('args'), ensure_ascii=False))
            T.check(r and not r.get('isError'), name + ' 无错误', txt[:300])
            for s in x.get('contains', []):
                T.check(s in txt, '%s 含「%s」' % (name, s[:30]))
            if 'count' in x:
                T.check((r.get('structuredContent') or {}).get('count') == x['count'], '%s count=%d' % (name, x['count']),
                        str((r.get('structuredContent') or {}).get('count')))
    finally:
        if srv:
            srv.shutdown()
        for d in envs:
            if '--keep' in sys.argv:
                print('保留测试目录：', d)
            else:
                shutil.rmtree(d, ignore_errors=True)
    print('\n结果：%s（%d 项失败）' % ('全部通过' if not T.fails else '有失败', T.fails))
    return 1 if T.fails else 0


if __name__ == '__main__':
    sys.exit(main())
