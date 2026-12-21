#!/usr/bin/env python3
"""sns_target.py <chatId> — 只读：找这个人最近一条「评论我的动态 / 回复我」的朋友圈评论，给 draft_sns_reply 出卡用。

数据源：~/.nia/wechat-db/plain/sns.db 的 SnsMessage_tmp3（朋友圈「消息」列表）+ SnsTimeLine（取动态摘要）。
输出 JSON：chatId / displayName（备注优先，朋友圈消息列表里显示的就是它）/ nickName / commentText / commentTime /
feedTid / feedSummary / scope(mine|reply)。找不到返回 {"error": ...}。
"""
import json, os, re, sqlite3, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wx_context  # type: ignore

PLAIN = wx_context.PLAIN
SELF = wx_context.SELF


def _s(v):
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")


def _pb_str(buf, field):
    b = buf or b""
    i = 0

    def var():
        nonlocal i
        r = s = 0
        while True:
            x = b[i]; i += 1; r |= (x & 0x7F) << s; s += 7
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
                    return v.decode("utf-8", "replace")
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            else:
                return ""
    except Exception:
        return ""
    return ""


def _xml(x, tag):
    m = re.search(r"<%s>(.*?)</%s>" % (tag, tag), x, re.S)
    return re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1)).strip() if m else ""


def feed_row(con, fid):
    low = fid & 0x7FFFFFFFFFFFFFFF
    for k in (fid, low, low - (1 << 63)):
        row = con.execute("select tid, user_name, content from SnsTimeLine where tid = ?", (k,)).fetchone()
        if row:
            return row
    return None


def feed_summary(x):
    desc = re.sub(r"\s+", " ", _xml(x, "contentDesc"))
    if desc:
        return desc
    title = _xml(x, "title")
    return ("[链接] " + title) if title else ("[图片]" if "<media>" in x else "[动态]")


def find_target(cid):
    names, info = wx_context.load_contact_info(cid)
    if not info["exists"]:
        return {"error": "联系人库里没有 %s" % cid}
    con = sqlite3.connect("file:%s?mode=ro" % os.path.join(PLAIN, "sns.db"), uri=True, timeout=5)
    con.text_factory = bytes
    try:
        rows = con.execute(
            "select local_id, create_time, feed_id, content, serialized_ref_buf, del_status from SnsMessage_tmp3 "
            "where type = 2 and from_username = ? order by local_id desc limit 20", (cid,)).fetchall()
        for lid, ct, fid, content, ref, dele in rows:
            if (dele or 0) != 0:
                continue
            row = feed_row(con, fid)
            if not row:
                continue
            owner = _s(row[1])
            reply_me = _pb_str(ref, 1) == SELF
            if owner != SELF and not reply_me:
                continue
            x = _s(row[2])
            return {
                "chatId": cid,
                "displayName": info["remark"] or info["nickName"] or cid,
                "nickName": info["nickName"],
                "commentText": _s(content).strip(),
                "commentTime": int(ct),
                "commentTimeLabel": time.strftime("%m-%d %H:%M", time.localtime(ct)),
                "feedTid": str(row[0]),
                "feedOwner": owner,
                "feedMine": owner == SELF,
                "feedSummary": feed_summary(x),
                "scope": "mine" if owner == SELF and not reply_me else "reply",
            }
    finally:
        con.close()
    return {"error": "没找到这个人最近评论你的朋友圈"}


if __name__ == "__main__":
    cid = sys.argv[1] if len(sys.argv) > 1 else ""
    if not wx_context.ID_RE.match(cid):
        print(json.dumps({"error": "bad chatId"})); sys.exit(2)
    try:
        print(json.dumps(find_target(cid), ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"error": "%s: %s" % (type(e).__name__, e)}, ensure_ascii=False)); sys.exit(1)
