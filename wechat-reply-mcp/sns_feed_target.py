#!/usr/bin/env python3
"""sns_feed_target.py <chatId> [feedTid] — 只读：取这个人最新一条（或指定 tid 的）朋友圈动态，给 draft_sns_like / draft_sns_comment 出卡用。

数据源：plain/sns.db 的 SnsTimeLine。输出 JSON：chatId / displayName（备注优先，朋友圈里显示的就是它）/ feedTid / feedSummary /
createTime / createTimeLabel / liked（LocalExtraInfo.like_flag）。找不到返回 {"error": ...}。
"""
import json, os, re, sqlite3, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wx_context  # type: ignore
from sns_target import _s, _xml, feed_summary  # type: ignore

PLAIN = wx_context.PLAIN


def find_feed(cid, tid=None):
    names, info = wx_context.load_contact_info(cid)
    if not info["exists"]:
        return {"error": "联系人库里没有 %s" % cid}
    con = sqlite3.connect("file:%s?mode=ro" % os.path.join(PLAIN, "sns.db"), uri=True, timeout=5)
    con.text_factory = bytes
    try:
        rows = con.execute("select tid, content from SnsTimeLine where user_name = ?", (cid,)).fetchall()
    finally:
        con.close()
    best = None
    for t, x in rows:
        x = _s(x)
        if tid is not None and str(t) != str(tid):
            continue
        m = re.search(r"<createTime>(\d+)</createTime>", x)
        ct = int(m.group(1)) if m else 0
        if best is None or ct > best[1]:
            best = (t, ct, x)
    if not best:
        return {"error": "本地朋友圈库里没有这个人的动态" if tid is None else "本地朋友圈库里没有这条动态"}
    t, ct, x = best
    return {
        "chatId": cid,
        "displayName": info["remark"] or info["nickName"] or cid,
        "feedTid": str(t),
        "feedSummary": feed_summary(x),
        "createTime": ct,
        "createTimeLabel": time.strftime("%m-%d %H:%M", time.localtime(ct)) if ct else "",
        "liked": _xml(x, "like_flag") == "1",
    }


if __name__ == "__main__":
    cid = sys.argv[1] if len(sys.argv) > 1 else ""
    tid = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None
    if not wx_context.ID_RE.match(cid) or (tid is not None and not re.fullmatch(r"-?\d{1,20}", tid)):
        print(json.dumps({"error": "bad args"})); sys.exit(2)
    try:
        print(json.dumps(find_feed(cid, tid), ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"error": "%s: %s" % (type(e).__name__, e)}, ensure_ascii=False)); sys.exit(1)
