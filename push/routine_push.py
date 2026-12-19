"""routine_push.py — 把一条事件按 topicKey 推到 Nia Teams Webhook Routine（nia-routine-source-v1，HMAC 签名，单向 return none）。
推送失败的事件写进 spool，下次 push/flush 时补发（同一 Idempotency-Key）。"""
import hashlib, hmac, json, os, re, time, urllib.request, urllib.error

import sys
HOME = os.path.expanduser('~')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
DIR = wxconf.path('pushDir')
PROFILE = os.path.join(DIR, 'profile.json')  # 兜底；各脚本启动时调 use('wechat'|'feishu'|'nia-teams') 选自己的例程


def use(name):
    global PROFILE
    PROFILE = os.path.join(DIR, 'profile-%s.json' % name)
    global SOURCE_EXT
    f_local = os.path.join(DIR, 'source-mcp-%s.local.json' % name)
    f = f_local if os.path.exists(f_local) else os.path.join(DIR, 'source-mcp-%s.json' % name)  # 可选：本机 MCP 挂载声明 + context keys（删掉此文件即回退）
    SOURCE_EXT = json.load(open(f)) if os.path.exists(f) else None
    if SOURCE_EXT and not wxconf.get('routineMcp'):  # 不经例程挂 MCP：只保留 contextKeys
        SOURCE_EXT.pop('mcp', None)
    if SOURCE_EXT and SOURCE_EXT.get('mcp'):
        m = SOURCE_EXT['mcp']
        m['clientId'] = wxconf.get('mcpClientId')
        for sv in m.get('servers') or []:
            if sv.get('instructions'):
                sv['instructions'] = sv['instructions'].replace('{owner}', wxconf.get('ownerName'))


SOURCE_EXT = None
SPOOL = os.path.join(DIR, 'spool.jsonl')  # 每条带上 profile 路径


def topic_key(*parts):
    """拼 topicKey；不合法的字符（含 _ @）转成 -xx 十六进制，保证 1:1 不撞。"""
    s = ':'.join(str(p) for p in parts)
    s = re.sub(r'[^A-Za-z0-9.:/]', lambda m: '-%02x' % ord(m.group()) if ord(m.group()) < 256 else '-u%04x' % ord(m.group()), s)
    return s[:256]


def _post(body, idem, profile=None, ctx_keys=None):
    p = json.load(open(profile or PROFILE))
    raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
    sig = 'sha256=' + hmac.new(p['webhookSecret'].encode(), raw, hashlib.sha256).hexdigest()
    req = urllib.request.Request(p['serverUrl'].rstrip('/') + '/api/webhook/routine/' + p['routineId'], data=raw, method='POST',
                                 headers={'Content-Type': 'application/json', 'Idempotency-Key': idem, 'X-Hub-Signature-256': sig,
                                          **({'X-Nia-Context-Keys': ','.join(ctx_keys)} if ctx_keys else {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _send(item):
    for i in range(3):
        try:
            return _post(item['body'], item['idem'], item.get('profile'), item.get('ctxKeys'))
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise RuntimeError('push %s: %s' % (e.code, e.read()[:300]))
        except Exception:
            pass
        time.sleep(0.5 * (i + 1))
    raise ConnectionError('push failed after retries')


def flush():
    if not os.path.exists(SPOOL):
        return 0
    import fcntl
    lk = open(SPOOL + '.lock', 'w'); fcntl.flock(lk, fcntl.LOCK_EX)
    items = [json.loads(l) for l in open(SPOOL) if l.strip()]
    left = []
    for it in items:
        try:
            _send(it)
        except ConnectionError:
            left.append(it)
        except Exception as e:
            print(json.dumps({'event': 'push_drop', 'error': str(e)}), flush=True)
    with open(SPOOL + '.tmp', 'w') as f:
        for it in left:
            f.write(json.dumps(it, ensure_ascii=False) + '\n')
    os.replace(SPOOL + '.tmp', SPOOL)
    return len(items) - len(left)


def push(key, message, title=None, payload=None, idem=None, wake=True, muted=None):
    """wake=True（默认）：唤醒例程 Agent。
    wake=False：只写进群（新 topic 静默建群并归档），不 @Agent、不唤醒、不计未读、不推通知（服务端 2026-11-26 起支持）。
    wake='human'：不唤醒 Agent，但给人计未读、顶排序、解除未静音归档、发推送（服务端 !7411，2026-11-30 起支持）。
    muted=True/False：来源会话是否免打扰；服务端建群时据此设静音，之后仅在值变化时同步。None = 不带。"""
    body = {'protocol': 'nia-routine-source-v1', 'message': message,
            'source': {'type': 'external-agent', 'topicKey': key, 'return': {'type': 'none'}},
            'payload': payload or {}}
    if wake is not True:
        body['wake'] = 'human' if wake == 'human' else False
    if muted is not None:
        body['muted'] = bool(muted)
    if title:
        body['title'] = title[:100]
    idem = idem or hashlib.sha256((key + '\n' + message).encode()).hexdigest()[:40]
    item = {'profile': PROFILE, 'body': body, 'idem': re.sub(r'[^A-Za-z0-9._:-]', '-', idem)[:128].ljust(8, '0')}
    if SOURCE_EXT and not key.startswith('system:'):
        if SOURCE_EXT.get('mcp'):
            body['source']['mcp'] = SOURCE_EXT['mcp']
        keys = [k for k in SOURCE_EXT.get('contextKeys') or [] if k in (payload or {})]
        if keys:
            item['ctxKeys'] = keys
    flush()
    try:
        r = _send(item)
        print(json.dumps({'event': 'pushed', 'topic': key, 'groupChatId': r.get('groupChatId'), **({} if wake is True else {'wake': body['wake']}), **({'muted': body['muted']} if 'muted' in body else {})}), flush=True)
        return r
    except ConnectionError:
        os.makedirs(DIR, exist_ok=True)
        import fcntl
        lk = open(SPOOL + '.lock', 'w'); fcntl.flock(lk, fcntl.LOCK_EX)
        with open(SPOOL, 'a') as f:
            f.write(json.dumps(item, ensure_ascii=False) + '\n')
        print(json.dumps({'event': 'spooled', 'topic': key}), flush=True)
