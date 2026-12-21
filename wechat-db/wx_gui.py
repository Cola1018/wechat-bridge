#!/usr/bin/env python3
"""wx_gui.py — 锁屏下受控操作 Mac 微信界面（经 Nia Teams 自带 locked-use），给 wx_mcp 的「会操作界面」工具用。

2026-11-30 用户授权：只做两类事——刷朋友圈（让新动态写进本地库）、点开图片预览（让微信下载原图）。
不发消息、不输入除「会话名搜索」以外的任何文字、不点聊天区以外的按钮。
有人碰键鼠时 locked-use 返回 75 → 立刻让位；每次调用结束必 `locked-use end`（重新锁回）。

权限：locked-use 需要宿主进程有辅助功能/屏幕录制/输入监控，所以只在 Nia Teams Mac 版挂载的 MCP（~/.nia/mcp.json）
里能用；终端 / LaunchAgent 下 status.available=false，会直接报错返回，不会硬操作。

用法（调试）：wx_gui.py status | capture <out.png> | moments [sinceHours] | open-chat <名字> <out.png> | click-image <x> <y> <chatId> <md5>
坐标：logical points，相对主窗口左上角（与 locked-use click 默认一致）。界面相关的位置放 wx_gui.json，可按实测改。
"""
import json, os, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import wxconf

LU = wxconf.path('lockedUse')
CAL_FILE = os.path.join(HERE, 'wx_gui.json')
CAL_DEFAULT = {
    # 2026-11-30 实测标定（主窗口 1201×949，logical pt，相对窗口左上角）。微信 4.x：左栏「发现」→ 第二栏「朋友圈」，
    # 时间线内嵌在中间栏（不弹新窗口），顶部有刷新按钮。窗口尺寸变了左栏/第二栏不变，刷新按钮按窗口宽度等比换算。
    'momentsEntry': [30, 266],      # 左栏「发现」（指南针）
    'momentsTab': [150, 75],        # 第二栏「朋友圈」
    'momentsRefresh': [605, 28],    # 中间栏顶部刷新
    'momentsFocus': None,           # 翻页前点一下获取焦点的空白处；None = 不点，只按 PageDown
    'calibWindow': [1201, 949],
    # 聊天区（消息列表）在窗口内的范围，按窗口比例：[x0, y0, x1, y1]；click-image 只允许点这个范围
    'chatArea': [0.30, 0.08, 0.99, 0.80],
    'previewWaitSec': 3.0,
}


class GuiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def cal():
    c = dict(CAL_DEFAULT)
    if os.path.exists(CAL_FILE):
        c.update(json.load(open(CAL_FILE)))
    return c


def lu(*args, check=True, retries=4):
    """跑 locked-use；77 且仍在释放时等 2s 重试；75 = 有人在用，抛 yield。"""
    for _ in range(retries):
        p = subprocess.run([LU] + [str(a) for a in args], capture_output=True, text=True, timeout=60)
        if p.returncode == 0:
            return p.stdout
        err = (p.stderr or p.stdout or '').strip()[:200]
        if p.returncode == 77 and 'still releasing' in err:
            time.sleep(2.0); continue
        if not check:
            return None
        if p.returncode == 75:
            raise GuiError('yield', '锁屏通道被中断（键鼠输入或显示器检测失败，locked-use 75），约 1 分钟冷却后再点即可')
        if p.returncode == 76:
            raise GuiError('expired', '锁屏操作租约过期/已重新锁屏（locked-use 76）')
        raise GuiError('locked_use', 'locked-use %s 失败 rc=%s：%s' % (args[0], p.returncode, err))
    raise GuiError('locked_use', 'locked-use %s 一直在释放上一轮保护' % args[0])


def status():
    p = subprocess.run([LU, 'status', '--json'], capture_output=True, text=True, timeout=20)
    d = json.loads(p.stdout or '{}')
    return {'available': bool(d.get('available')), 'state': (d.get('session') or {}).get('state'),
            'version': d.get('installedPluginVersion'), 'cooldown': d.get('cooldownRemainingSeconds'),
            'blockers': d.get('blockers') or []}


def require_ready():
    s = status()
    if s['state'] != 'locked':
        raise GuiError('not_locked', '电脑当前未锁屏（state=%s）。为免打扰正在用电脑的人，只在锁屏时操作；请锁屏后再试，或自己在微信里点开。' % s['state'])
    if not s['available']:
        if s.get('cooldown'):
            raise GuiError('cooldown', '锁屏操作通道冷却中，约 %ss 后再试' % s['cooldown'])
        raise GuiError('unavailable', 'locked-use 不可用：%s' % '; '.join(s['blockers'])[:300])
    return s


def wechat_pid():
    p = subprocess.run(['/usr/bin/pgrep', '-x', 'WeChat'], capture_output=True, text=True)
    pids = [int(x) for x in p.stdout.split()]
    if not pids:
        raise GuiError('no_wechat', '微信没有运行')
    return pids[0]


def windows(pid):
    js = ('ObjC.import("CoreGraphics");var a=ObjC.castRefToObject($.CGWindowListCopyWindowInfo(17,0));var r=[];'
          'for(var i=0;i<a.count;i++){var d=a.objectAtIndex(i);if(ObjC.unwrap(d.objectForKey("kCGWindowOwnerPID"))!=%d)continue;'
          'var b=d.objectForKey("kCGWindowBounds");r.push({id:ObjC.unwrap(d.objectForKey("kCGWindowNumber")),'
          'name:ObjC.unwrap(d.objectForKey("kCGWindowName"))||"",layer:ObjC.unwrap(d.objectForKey("kCGWindowLayer")),'
          'x:ObjC.unwrap(b.objectForKey("X")),y:ObjC.unwrap(b.objectForKey("Y")),w:ObjC.unwrap(b.objectForKey("Width")),'
          'h:ObjC.unwrap(b.objectForKey("Height"))});}JSON.stringify(r)') % pid
    out = subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e', js], capture_output=True, text=True, timeout=20).stdout
    return json.loads(out or '[]')


def main_window():
    """11-30 实测：--app 微信 会选中 280×380 的空白隐藏窗。先 reopen+activate，再取该 PID layer 0 面积最大的窗口。"""
    pid = wechat_pid()
    def pick():
        ws = [w for w in windows(pid) if w['layer'] == 0 and w['w'] >= 700 and w['h'] >= 500]
        return max(ws, key=lambda w: w['w'] * w['h']) if ws else None
    w = pick()
    if not w:
        lu('exec', '--require-locked', '--', '/usr/bin/osascript', '-e', 'tell application "WeChat" to reopen', '-e', 'tell application "WeChat" to activate')
        time.sleep(2.0)
        w = pick()
    if not w:
        raise GuiError('no_window', '找不到微信主窗口（微信可能处于锁定/未登录状态）')
    return w


def capture(w, out):
    lu('capture', '--window-id', w['id'], '--out', out, '--require-locked')
    return out


def end():
    subprocess.run([LU, 'end'], capture_output=True, timeout=30)


def wait_file(paths, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for p in paths:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                return p
        time.sleep(0.5)
    return None


# ---------- 朋友圈 ----------

def sns_count():
    """解一份 sns.db 到临时目录，返回 (时间线条数, 最新一条的时间)。子进程做，本进程不读密钥。"""
    import sqlite3, tempfile, shutil, re
    d = tempfile.mkdtemp(prefix='wxgui-sns-')
    try:
        code = ("import sys,importlib.util;sys.argv=['x'];s=importlib.util.spec_from_file_location('w','wx_watch.py');"
                "w=importlib.util.module_from_spec(s);s.loader.exec_module(w);w.decrypt('sns/sns.db')")
        env = wxconf.child_env({'PATH': '/usr/bin:/bin', 'HOME': os.path.expanduser('~'), 'WX_PLAIN': d})
        r = subprocess.run([wxconf.path('python'), '-c', code], cwd=HERE, env=env, capture_output=True, text=True, timeout=120)
        p = os.path.join(d, 'sns.db')
        if r.returncode != 0 or not os.path.exists(p):
            raise GuiError('sns_db', '解密 sns.db 失败')
        c = sqlite3.connect('file:%s?mode=ro' % p, uri=True)
        c.text_factory = bytes
        n, latest = 0, 0
        for (x,) in c.execute('select content from SnsTimeLine'):
            n += 1
            m = re.search(rb'<createTime>(\d+)</createTime>', x or b'')
            if m:
                latest = max(latest, int(m.group(1)))
        c.close()
        return n, latest
    finally:
        shutil.rmtree(d, ignore_errors=True)


def moments(max_pages=6):
    entry = cal().get('momentsEntry')
    if not entry:
        raise GuiError('not_calibrated', '「朋友圈」入口位置还没标定（wx_gui.json 的 momentsEntry），先用 capture 看一下主窗口')
    require_ready()
    n0, l0 = sns_count()
    c = cal()
    try:
        w = main_window()
        sx = w['w'] / float(c['calibWindow'][0])
        lu('click', '--window-id', w['id'], '--x', entry[0], '--y', entry[1], '--require-locked')
        time.sleep(1.2)
        lu('click', '--window-id', w['id'], '--x', c['momentsTab'][0], '--y', c['momentsTab'][1], '--require-locked')
        time.sleep(1.5)
        rf = c.get('momentsRefresh')
        if rf:
            lu('click', '--window-id', w['id'], '--x', round(rf[0] * sx), '--y', rf[1], '--require-locked')
        time.sleep(3.0)
        fc = c.get('momentsFocus')
        if fc:
            lu('click', '--window-id', w['id'], '--x', round(fc[0] * sx), '--y', fc[1], '--require-locked')
            time.sleep(0.8)
        tw = w  # 4.x 朋友圈内嵌主窗口
        n_prev, stall = sns_count()[0], 0
        for _ in range(max_pages):
            for _ in range(4):
                lu('key', '--window-id', tw['id'], '--key', 'PageDown', '--require-locked')
                time.sleep(1.0)
            time.sleep(1.5)
            n = sns_count()[0]
            stall = stall + 1 if n == n_prev else 0
            n_prev = n
            if stall >= 2:
                break
        # 切回「聊天」，免得下次打开微信停在朋友圈
        lu('click', '--window-id', w['id'], '--x', 30, '--y', 119, '--require-locked', check=False)
    finally:
        end()
    n1, l1 = sns_count()
    return {'ok': True, 'before': n0, 'after': n1, 'added': n1 - n0,
            'latestBefore': time.strftime('%m-%d %H:%M', time.localtime(l0)) if l0 else None,
            'latestAfter': time.strftime('%m-%d %H:%M', time.localtime(l1)) if l1 else None}


# ---------- 点开图片拿原图 ----------

def open_chat(name, out_png, originals=None):
    """锁屏下切到指定会话并截主窗口，返回窗口信息 + 截图路径（截图给调用方 Agent 看，定位图片气泡）。不结束租约由调用方决定。"""
    require_ready()
    w = main_window()
    try:
        lu('click', '--window-id', w['id'], '--x', 30, '--y', 119, '--require-locked', check=False)  # 先切回「聊天」：停在朋友圈/发现页时 Cmd+F 搜不到会话
        time.sleep(0.6)
        lu('key', '--window-id', w['id'], '--key', 'cmd+f', '--require-locked')
        time.sleep(0.8)
        lu('type', '--window-id', w['id'], '--text', name, '--require-locked')
        time.sleep(1.5)
        lu('key', '--window-id', w['id'], '--key', 'Return', '--require-locked')
        time.sleep(1.5)
        if originals and wait_file(originals, 2.5):  # 11-30 实测：图露在视口里微信就会自己下原图，下完了就不用点
            return {'window': {k: w[k] for k in ('id', 'w', 'h')}, 'png': None, 'original': True}
        capture(w, out_png)
    except Exception:
        end(); raise
    return {'window': {k: w[k] for k in ('id', 'w', 'h')}, 'png': out_png}


def click_image(x, y, originals, out_png=None):
    """在聊天区内点 (x, y)（logical pt），等预览 → Esc 关掉 → 等原图文件出现。originals：原图可能的路径（.dat / _h.dat）。"""
    c = cal()
    require_ready()
    w = main_window()
    x0, y0, x1, y1 = c['chatArea']
    if not (w['w'] * x0 <= x <= w['w'] * x1 and w['h'] * y0 <= y <= w['h'] * y1):
        end()
        raise GuiError('out_of_area', '坐标 (%s,%s) 不在聊天区内（窗口 %sx%s），拒绝点击' % (x, y, w['w'], w['h']))
    try:
        lu('click', '--window-id', w['id'], '--x', x, '--y', y, '--require-locked')
        got = wait_file(originals, c['previewWaitSec'] + 6)
        lu('key', '--window-id', w['id'], '--key', 'Escape', '--require-locked', check=False)
        pid = wechat_pid()
        for pw in windows(pid):  # 预览是独立窗口时 Esc 发给它
            if pw['layer'] == 0 and pw['id'] != w['id'] and pw['w'] >= 200:
                lu('key', '--window-id', pw['id'], '--key', 'Escape', '--require-locked', check=False)
        if not got:
            got = wait_file(originals, 3)
        if out_png and not got:
            capture(w, out_png)
    finally:
        end()
    return got


if __name__ == '__main__':
    a = sys.argv[1:]
    try:
        if not a or a[0] == 'status':
            print(json.dumps(status(), ensure_ascii=False))
        elif a[0] == 'capture':
            require_ready()
            try:
                w = main_window(); capture(w, a[1]); print(json.dumps({'window': w, 'png': a[1]}, ensure_ascii=False))
            finally:
                end()
        elif a[0] == 'moments':
            print(json.dumps(moments(), ensure_ascii=False))
        elif a[0] == 'open-chat':
            r = open_chat(a[1], a[2]); end(); print(json.dumps(r, ensure_ascii=False))
        else:
            print('usage: see docstring'); sys.exit(64)
    except GuiError as e:
        print(json.dumps({'ok': False, 'code': e.code, 'error': str(e)}, ensure_ascii=False)); sys.exit(2)
