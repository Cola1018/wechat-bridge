#!/usr/bin/env python3
"""wx_listen.py — 常驻 nia-routine-webhook listen（0.2.0），挂本机只读微信 MCP（wx_mcp.py），clientId 取配置 mcpClientId。
MCP 配置（wx_mcp.py 的绝对路径）按本机现生成到 push/mcp-wechat.local.json，不进 git。
凭证从 profile-wechat.json 读出经环境变量注入，不进 argv；listen 会把这两个变量从 MCP 子进程环境里剥掉。由 supervise.py 托管。"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
D = os.path.dirname(os.path.abspath(__file__))
p = json.load(open(os.path.join(D, 'profile-wechat.json')))
env = {k: os.environ[k] for k in ('HOME', 'USER', 'LANG', 'TMPDIR') if k in os.environ}
node = wxconf.node()
env.update(wxconf.child_env())
env.update(PATH=os.path.dirname(node) + ':/usr/bin:/bin', NIA_ROUTINE_ID=p['routineId'],
           NIA_ROUTINE_WEBHOOK_SECRET=p['webhookSecret'], NIA_TEAMS_URL=p['serverUrl'].rstrip('/'))
cli = os.path.join(D, 'rw/node_modules/@nia-teams/routine-webhook/bin/nia-routine-webhook.mjs')
mcp_cfg = os.path.join(D, 'mcp-wechat.local.json')
servers = {'wechat-history': {'command': wxconf.path('python'),
                              'args': ['-u', os.path.join(wxconf.path('wechatDbDir'), 'wx_mcp.py')]}}
extra_cfg = os.path.join(D, 'mcp-extra.local.json')
if os.path.exists(extra_cfg):
    extra = json.load(open(extra_cfg))
    if isinstance(extra.get('mcpServers'), dict):
        servers.update(extra['mcpServers'])
with open(mcp_cfg, 'w') as f:
    json.dump({'mcpServers': servers}, f)
try:
    os.chmod(mcp_cfg, 0o600)
except OSError:
    pass
os.execve(node, [node, cli, 'listen', '--client-id', wxconf.get('mcpClientId'), '--mcp-config', mcp_cfg], env)
