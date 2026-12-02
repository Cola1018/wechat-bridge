#!/usr/bin/env python3
"""锁屏下受控打开微信朋友圈并翻页加载，直到 since_epoch 之后的未缓存条目全部刷入 SnsTimeLine。
用法: python3 ~/.nia/wechat-db/sns_scroll.py <since_epoch> [max_rounds]
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

HOME = os.path.expanduser('~')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
sys.path.insert(0, wxconf.path('wechatDbDir'))
import wx_watch as w

LU = wxconf.path('lockedUse')


def get_status():
    p = subprocess.run([LU, 'status', '--json'], capture_output=True, text=True)
    return json.loads(p.stdout)


def lu_retry(*args):
    for _ in range(6):
        p = subprocess.run([LU] + [str(a) for a in args], capture_output=True, text=True)
        if p.returncode == 0:
            return 0
        err = p.stderr.strip()
        print(f"lu {args[:4]} rc={p.returncode} err={err[:140]}", flush=True)
        if p.returncode == 77 and ('still releasing' in err or get_status().get('shieldsReleasing')):
            time.sleep(2.5)
            continue
        return p.returncode
    return 77


def onscreen_wechat_wins():
    js = (
        'ObjC.import("CoreGraphics");'
        'var a=ObjC.castRefToObject($.CGWindowListCopyWindowInfo(17,0));'
        'var r=[];'
        'for(var i=0;i<a.count;i++){'
        '  var d=a.objectAtIndex(i);'
        '  var o=ObjC.unwrap(d.objectForKey("kCGWindowOwnerName"));'
        '  if(o!="WeChat"&&o!="微信")continue;'
        '  var b=d.objectForKey("kCGWindowBounds");'
        '  r.push({'
        '    id:ObjC.unwrap(d.objectForKey("kCGWindowNumber")),'
        '    pid:ObjC.unwrap(d.objectForKey("kCGWindowOwnerPID")),'
        '    name:ObjC.unwrap(d.objectForKey("kCGWindowName"))||"",'
        '    x:ObjC.unwrap(b.objectForKey("X")),'
        '    y:ObjC.unwrap(b.objectForKey("Y")),'
        '    w:ObjC.unwrap(b.objectForKey("Width")),'
        '    h:ObjC.unwrap(b.objectForKey("Height")),'
        '    layer:ObjC.unwrap(d.objectForKey("kCGWindowLayer"))'
        '  });'
        '}'
        'JSON.stringify(r)'
    )
    out = subprocess.run(['osascript', '-l', 'JavaScript', '-e', js], capture_output=True, text=True).stdout
    return json.loads(out or '[]')


def check_cache_state(since_ts, prev_max_tl=None):
    p = w.decrypt('sns/sns.db')
    con = sqlite3.connect(f'file:{p}?mode=ro', uri=True)
    con.text_factory = bytes
    tl_tids = set()
    tl_uts = set()
    new_tl_ts = []
    for tid, u_b, x in con.execute("select tid, user_name, content from SnsTimeLine"):
        s = x.decode('utf-8', 'ignore')
        m = re.search(r'<createTime>(\d+)</createTime>', s)
        ts = int(m.group(1)) if m else 0
        u = u_b.decode('utf-8', 'ignore')
        tl_tids.add(tid)
        tl_uts.add((u, ts))
        if ts > since_ts:
            new_tl_ts.append(ts)

    uncached_ts = []
    seen = set()
    for tid, u_b, _, ts, _, _ in con.execute(
        "select * from SnsTopItem_1 where create_time > ? order by create_time desc", (since_ts,)
    ):
        u = u_b.decode('utf-8', 'ignore')
        if (tid in tl_tids) or ((u, ts) in tl_uts) or ((u, ts) in seen):
            continue
        seen.add((u, ts))
        uncached_ts.append(ts)
    con.close()

    floor_ref = prev_max_tl if (prev_max_tl and prev_max_tl > since_ts) else since_ts
    fresh_seg = [ts for ts in new_tl_ts if ts > floor_ref]
    frontier_ts = min(fresh_seg) if fresh_seg else (max(new_tl_ts) if new_tl_ts else float('inf'))
    uncached_below_frontier = [ts for ts in uncached_ts if ts > floor_ref and ts <= frontier_ts]
    uncached_older = [ts for ts in uncached_ts if ts <= (min(new_tl_ts) if new_tl_ts else float('inf'))]

    return {
        'total_tl': len(tl_tids),
        'new_tl_count': len(new_tl_ts),
        'max_tl': max(new_tl_ts) if new_tl_ts else since_ts,
        'frontier_ts': frontier_ts,
        'uncached_all': uncached_ts,
        'need_scroll': uncached_ts,  # 11-30: 任何 since 之后未缓存都要翻（原逻辑漏掉夹在已缓存条目之间的空洞）
    }


def main():
    since_ts = int(sys.argv[1]) if len(sys.argv) > 1 else int(time.time()) - 7200
    max_rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 8

    st0 = check_cache_state(since_ts)
    prev_max_tl = st0['max_tl']
    print("Initial cache:", st0, flush=True)

    st = get_status()
    sess_state = st.get('session', {}).get('state')
    if sess_state != 'locked':
        print(f"Session state={sess_state}, skip locked-use GUI scroll", flush=True)
        return 0

    if not st.get('available'):
        rem = st.get('cooldownRemainingSeconds') or 0
        if 0 < rem <= 65 or st.get('shieldsReleasing'):
            wait_s = max(rem + 3, 4)
            print(f"Waiting {wait_s}s for locked-use recovery...", flush=True)
            time.sleep(wait_s)
            st = get_status()
        if not st.get('available'):
            print("locked-use unavailable:", st.get('blockers'), flush=True)
            return 77

    try:
        wins = onscreen_wechat_wins()
        main_wins = (
            [x for x in wins if x['layer'] == 0 and x['name'] in ('微信', 'WeChat') and x['w'] > 700]
            or [x for x in wins if x['layer'] == 0 and x['w'] > 700 and x['h'] > 600]
        )
        if not main_wins:
            rc = lu_retry('exec', '--', '/usr/bin/open', '-a', 'WeChat')
            if rc in (75, 77):
                return rc
            time.sleep(2.5)
            wins = onscreen_wechat_wins()
            main_wins = (
                [x for x in wins if x['layer'] == 0 and x['name'] in ('微信', 'WeChat') and x['w'] > 700]
                or [x for x in wins if x['layer'] == 0 and x['w'] > 700 and x['h'] > 600]
            )
            if not main_wins:
                print("No onscreen WeChat main window", flush=True)
                return 2

        mid = main_wins[0]['id']

        # Click 发现 (69, 525 px) -> 朋友圈 (280, 155 px) to open & refresh top
        rc = lu_retry('click', '--window-id', mid, '--x', 69, '--y', 525, '--pixel')
        if rc != 0:
            return rc
        time.sleep(1.5)
        rc = lu_retry('click', '--window-id', mid, '--x', 280, '--y', 155, '--pixel')
        if rc != 0:
            return rc
        time.sleep(3.0)

        cur = check_cache_state(since_ts, prev_max_tl)
        print("After opening Moments:", cur, flush=True)

        if not cur['need_scroll']:
            print("All reachable posts already cached on open", flush=True)
            return 0

        # Focus safe left white margin of Moments feed list (below cover photo, left of avatars/thumbnails)
        rc = lu_retry('click', '--window-id', mid, '--x', 620, '--y', 1000, '--pixel')
        if rc != 0:
            return rc
        time.sleep(1.2)

        stalled = 0
        for rnd in range(1, max_rounds + 1):
            if not cur['need_scroll']:
                print(f"All reachable posts cached at round {rnd - 1}", flush=True)
                break

            prev_total = cur['total_tl']
            for _ in range(8):
                rc = lu_retry('key', '--window-id', mid, '--key', 'PageDown')
                if rc != 0:
                    return rc
                time.sleep(1.2)

            time.sleep(2.0)
            cur = check_cache_state(since_ts, prev_max_tl)
            print(f"Round {rnd}:", cur, flush=True)
            if cur['total_tl'] == prev_total:
                stalled += 1
                if stalled >= 2:
                    print("Timeline count stopped growing, stopping", flush=True)
                    break
            else:
                stalled = 0
    finally:
        subprocess.run([LU, 'end'], capture_output=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
