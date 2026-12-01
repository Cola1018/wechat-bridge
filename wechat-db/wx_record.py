"""解析微信「合并转发的聊天记录」(type 49 / appmsg type 19)，展开成逐条文本。

只用标准库，wx_watch.py 与 wx_mcp.py 共用。解析失败返回 None，调用方回落到原来的卡片标题。
"""
import re
import html as _html
import xml.etree.ElementTree as ET

DT = {'2': '[图片]', '3': '[语音]', '4': '[视频]', '5': '[链接]', '6': '[位置]', '8': '[文件]',
      '17': '[聊天记录]', '19': '[小程序]', '22': '[视频号]', '29': '[音乐]', '37': '[表情]'}


def _txt(el, tag):
    x = el.find(tag)
    return (x.text or '').strip() if x is not None and x.text else ''


def _inner(content):
    m = re.search(r'<recorditem>\s*<!\[CDATA\[(.*?)\]\]>\s*</recorditem>', content, re.S)
    if m:
        return m.group(1)
    m = re.search(r'<recorditem>(.*?)</recorditem>', content, re.S)
    return _html.unescape(m.group(1)) if m else None


def _items(ri, depth, out, limit):
    dl = ri.find('datalist')
    if dl is None:
        return
    for it in dl.findall('dataitem'):
        if len(out) >= limit:
            out.append('  ' * depth + '…（后略）')
            return
        dt = it.get('datatype', '')
        who = _txt(it, 'sourcename') or '?'
        tm = _txt(it, 'sourcetime')
        tm = tm[-5:] if len(tm) >= 5 else tm
        desc = _txt(it, 'datadesc')
        title = _txt(it, 'datatitle')
        pre = '  ' * depth + (f'{tm} ' if tm else '') + f'{who}: '
        if dt == '1':
            out.append(pre + desc)
        elif dt == '17':
            out.append(pre + '[聊天记录] ' + (title or desc.split('\n')[0]))
            sub = it.find('recordxml/recordinfo')
            if sub is not None and depth < 2:
                _items(sub, depth + 1, out, limit)
        else:
            lab = DT.get(dt, f'[消息{dt}]')
            extra = title or (desc if dt != '2' else '')
            link = _txt(it, 'link') if dt == '5' else ''
            link = re.sub(r'&chksm=.*$', '', link)
            out.append((pre + ' '.join(x for x in (lab, extra, link) if x)).rstrip())


def parse_record(content, limit=60):
    """返回展开后的多行文本；不是合并转发或解析失败返回 None。"""
    try:
        inner = _inner(content)
        if not inner:
            return None
        ri = ET.fromstring(inner.strip())
        title = ''
        m = re.search(r'<title>(.*?)</title>', content, re.S)
        if m:
            title = _html.unescape(re.sub(r'^<!\[CDATA\[|\]\]>$', '', m.group(1).strip())).strip()
        out = []
        _items(ri, 0, out, limit)
        if not out:
            d = _txt(ri, 'desc') or _txt(ri, 'info')
            if not d:
                return None
            out = d.split('\n')
        dl = ri.find('datalist')
        n = dl.get('count') if dl is not None else None
        head = f"[聊天记录·{title or '合并转发'}" + (f"·{n}条" if n else '') + ']'
        return head + '\n' + '\n'.join(out)
    except Exception:
        return None
