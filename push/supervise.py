#!/usr/bin/env python3
"""supervise.py — 常驻跑 wx_watch（推送）和 wx_listen（本机 MCP），挂了约 10s 内自动拉起；由 LaunchAgent 托管（deploy/install.sh）。
同一个任务 10 分钟内挂 3 次以上，推一条到 system:watchers 话题（例程侧可据此告警）。日志在 logsDir。"""
import os, subprocess, sys, time
HOME = os.path.expanduser('~')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
sys.path.insert(0, wxconf.path('pushDir'))
import routine_push
routine_push.use('wechat')
PY = wxconf.path('python')
JOBS = {
    'wechat': ([PY, '-u', 'wx_watch.py'], wxconf.path('wechatDbDir')),
    'wechat-mcp': ([PY, '-u', 'wx_listen.py'], wxconf.path('pushDir')),  # routine-webhook listen + 本机只读微信 MCP
}
if not wxconf.get('routineMcp'):  # Agent 在本机直挂 wx_mcp.py，不经例程
    JOBS.pop('wechat-mcp')
LOGS = wxconf.path('logsDir'); os.makedirs(LOGS, exist_ok=True)
procs, crashes = {}, {k: [] for k in JOBS}


def start(name):
    cmd, cwd = JOBS[name]
    log = open(os.path.join(LOGS, name + '.log'), 'a')
    log.write('\n=== start %s ===\n' % time.strftime('%F %T')); log.flush()
    procs[name] = subprocess.Popen(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT)


for n in JOBS:
    start(n)
while True:
    time.sleep(10)
    for n, p in list(procs.items()):
        if p.poll() is None:
            continue
        now = time.time()
        crashes[n] = [t for t in crashes[n] if now - t < 600] + [now]
        if len(crashes[n]) == 3:
            tail = ''
            try:
                tail = ''.join(open(os.path.join(LOGS, n + '.log'), errors='replace').readlines()[-15:])
            except Exception:
                pass
            try:
                print('[sys] crash x3', n, flush=True); continue_push = False
                if continue_push: routine_push.push('system:watchers', '[盯消息脚本] %s 10 分钟内退出 3 次（最近退出码 %s），日志尾部：\n%s' % (n, p.returncode, tail[-2500:]),
                                  title='系统 · 盯消息脚本维护', idem='sup-%s-%d' % (n, int(now // 600)))
            except Exception as e:
                print('push failed', e, flush=True)
        time.sleep(min(60, 5 * len(crashes[n])))
        start(n)
