#!/usr/bin/env python3
"""解 sns.db 并列出 since 之后的朋友圈：python3 sns_dump.py <since_epoch> [--top]"""
import os, sys, sqlite3, json, re, time
sys.argv_saved = list(sys.argv)
HOME = os.path.expanduser('~')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
sys.path.insert(0, wxconf.path('wechatDbDir'))
argv = sys.argv[1:]
sys.argv = [sys.argv[0]]
import importlib.util
spec = importlib.util.spec_from_file_location('w', os.path.join(wxconf.path('wechatDbDir'), 'wx_watch.py'))
w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)
since = int(argv[0])
p = w.decrypt('sns/sns.db')
con = sqlite3.connect(p); con.text_factory = bytes
ccon = sqlite3.connect(os.path.join(w.PLAIN, 'contact.db'))
names = {}
for u, r, n in ccon.execute("select username, remark, nick_name from contact"):
    names[u] = r or n
if '--top' in argv:
    rows = con.execute("select tid, username, create_time from SnsTopItem_1 where create_time>=? order by create_time", (since,)).fetchall()
    for t, u, c in rows:
        u = u.decode() if isinstance(u, bytes) else u; print(time.strftime("%m-%d %H:%M", time.localtime(c)), names.get(u, u))
    print('TOP', len(rows))
    sys.exit()
cols = [r[1].decode() if isinstance(r[1], bytes) else r[1] for r in con.execute("pragma table_info(SnsTimeLine)")]
n = 0
for row in con.execute("select * from SnsTimeLine"):
    d = dict(zip(cols, row))
    x = d.get('content') or ''
    if isinstance(x, bytes):
        try: x = x.decode()
        except Exception: continue
    m = re.search(r'<createTime>(\d+)</createTime>', x)
    if not m or int(m.group(1)) < since: continue
    ct = int(m.group(1))
    u = d.get('user_name') or d.get('username') or ''
    u = u.decode('utf8','ignore') if isinstance(u, bytes) else u
    if not u:
        mu = re.search(r'<username>([^<]+)</username>', x); u = mu.group(1) if mu else ''
    desc = re.search(r'<contentDesc>(.*?)</contentDesc>', x, re.S)
    desc = desc.group(1) if desc else ''
    desc = re.sub(r'<!\[CDATA\[|\]\]>', '', desc)
    title = re.search(r'<title>(.*?)</title>', x, re.S)
    title = re.sub(r'<!\[CDATA\[|\]\]>', '', title.group(1)) if title else ''
    print(json.dumps({'t': time.strftime('%m-%d %H:%M', time.localtime(ct)), 'who': names.get(u, u), 'desc': desc[:300], 'title': title[:120]}, ensure_ascii=False))
    n += 1
print('TL', n)
