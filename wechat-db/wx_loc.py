"""位置消息（type 48）→ 「[位置] 地点名｜详细地址（纬度, 经度）」。wx_watch 推送和 wx_mcp 查询共用。"""
import html
import re


def _attr(tag, name):
    m = re.search(r'\s%s\s*=\s*"([^"]*)"' % name, tag) or re.search(r"\s%s\s*=\s*'([^']*)'" % name, tag)
    return html.unescape(m.group(1)).strip() if m else ''


def parse_location(xml):
    """返回格式化文本；解析不到 <location> 返回 ''（调用方退回 [位置]）。"""
    m = re.search(r'<location\b[^>]*>', xml or '', re.S)
    if not m:
        return ''
    tag = m.group(0)
    poi, label = _attr(tag, 'poiname'), _attr(tag, 'label')
    if poi and label and poi != label:
        place = '%s｜%s' % (poi, label)
    else:
        place = label or poi
    coord = ''
    try:
        lat, lng = float(_attr(tag, 'x')), float(_attr(tag, 'y'))
        if lat or lng:
            coord = '（%.4f, %.4f）' % (lat, lng)
    except ValueError:
        pass
    return ('[位置] ' + place + coord).strip()
