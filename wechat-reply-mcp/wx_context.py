#!/usr/bin/env python3
"""wx_context.py — Read-only WeChat local DB context extractor for wechat-reply-mcp.

Reads ~/.nia/wechat-db/plain/ (contact.db, message_*.db, voice_cache.db) in read-only mode
to resolve target chat metadata, search queries, verification names, auto-inferred scene,
and the last N conversation turns. Never reads DB keys or modifies any file.
"""
import hashlib
import json
import os
import re
import sqlite3
import sys

_PARENT_BRIDGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_BRIDGE = _PARENT_BRIDGE if os.path.isfile(os.path.join(_PARENT_BRIDGE, "wxconf.py")) else "~/wechat-bridge"
BRIDGE_ROOT = os.path.expanduser(os.environ.get("WECHAT_BRIDGE_DIR") or _DEFAULT_BRIDGE)
sys.path.insert(0, BRIDGE_ROOT)
sys.path.insert(0, os.path.join(BRIDGE_ROOT, "wechat-db"))

import wxconf  # type: ignore

PLAIN = wxconf.plain_dir()
SELF = wxconf.self_id()
VOICE_CACHE_DB = wxconf.path("voiceCacheDb")
OWNER_NAME = (os.environ.get("WECHAT_REPLY_OWNER_NAME") or "").strip() or (wxconf.get("ownerName") if hasattr(wxconf, "get") else "") or "我"

try:
    import zstandard

    _zd = zstandard.ZstdDecompressor()
except Exception:
    _zd = None

ID_RE = re.compile(r"^[A-Za-z0-9_@.\-]{1,128}$")

TYPES = {
    1: "",
    3: "[图片]",
    34: "[语音]",
    42: "[名片]",
    43: "[视频]",
    47: "[表情]",
    48: "[位置]",
    49: "[链接/文件]",
    50: "[通话]",
    10000: "",
    10002: "",
}

EXTERNAL_HINTS = (
    "总",
    "博士",
    "教授",
    "院长",
    "主任",
    "CEO",
    "CTO",
    "COO",
    "CFO",
    "VP",
    "创始人",
    "合伙人",
    "投资",
    "资本",
    "基金",
    "客户",
    "合作",
    "商务",
    "顾问",
    "律师",
    "银行",
    "证券",
    "医院",
    "教授",
    "经理",
    "总监",
    "老板",
    "外部",
    "BD",
    "PR",
    "HR",
    "猎头",
    "媒体",
    "记者",
    "阿里",
    "腾讯",
    "字节",
    "华为",
    "百度",
    "美团",
    "京东",
    "微软",
    "谷歌",
    "OpenAI",
)

_EXTRA_COLLEAGUE = tuple(
    x.strip() for x in os.environ.get("WECHAT_REPLY_COLLEAGUE_HINTS", "").split(",") if x.strip()
)
COLLEAGUE_HINTS = (
    "同事",
    "研发",
    "工程",
    "产品",
    "设计",
    "运维",
    "算法",
    "团队",
) + _EXTRA_COLLEAGUE

FRIEND_HINTS = (
    "爸",
    "妈",
    "哥",
    "姐",
    "弟",
    "妹",
    "老婆",
    "媳妇",
    "家人",
    "同学",
    "老铁",
    "发小",
    "朋友",
    "师兄",
    "师弟",
    "师姐",
    "室友",
)

CASUAL_GROUP_HINTS = (
    "家人",
    "亲友",
    "同学",
    "校友",
    "饭局",
    "吃喝",
    "约饭",
    "聚餐",
    "闲聊",
    "吹水",
    "游戏",
    "原神",
    "球",
    "羽毛球",
    "滑雪",
    "跑步",
    "车友",
    "旅游",
    "自驾",
    "物业",
    "业主",
    "邻居",
    "团购",
)


def ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def msg_dbs():
    if not os.path.isdir(PLAIN):
        return []
    return sorted(
        os.path.join(PLAIN, f)
        for f in os.listdir(PLAIN)
        if re.fullmatch(r"message_\d+\.db", f)
    )


def voice_key(cid, svrid, lid, ctime):
    if svrid:
        return f"{cid}:s:{int(svrid)}"
    return f"{cid}:l:{int(ctime)}:{int(lid or 0)}"


def voice_cache_map():
    if not os.path.exists(VOICE_CACHE_DB):
        return {}
    try:
        c = ro(VOICE_CACHE_DB)
        try:
            return dict(
                c.execute(
                    "select cache_key, text from transcripts where text is not null and text != ''"
                )
            )
        finally:
            c.close()
    except Exception:
        return {}


def text_of(ltype, content, ct):
    base = ltype & 0xFFFFFFFF
    if isinstance(content, bytes):
        if ct == 4 and _zd:
            try:
                content = _zd.decompress(content, max_output_size=1 << 22).decode(
                    "utf-8", "replace"
                )
            except Exception:
                content = ""
        else:
            content = content.decode("utf-8", "replace")
    content = content or ""
    sender = None
    if ":\n" in content[:80] and not content.startswith("<"):
        sender, content = content.split(":\n", 1)
    if base == 1:
        return sender, content.strip()
    if base == 49:
        import html as _html

        def _tag(tag):
            m = re.search(rf"<{tag}>(.*?)</{tag}>", content, re.S)
            if not m:
                return ""
            v = re.sub(r"^<!\[CDATA\[|\]\]>$", "", m.group(1).strip())
            return _html.unescape(v).strip()

        title = _tag("title")
        if (ltype >> 32) == 57:
            ref = re.search(
                r"<refermsg>.*?<displayname>(.*?)</displayname>.*?<content>(.*?)</content>",
                content,
                re.S,
            )
            q = ""
            if ref:
                rc = re.sub(r"<[^>]+>", "", ref.group(2)).strip()
                q = f" [引用 {ref.group(1).strip()}：{(rc if not rc.startswith('&lt;') else '[非文本]')[:60]}]"
            return sender, (title + q).strip()
        if title:
            return sender, f"[链接/文件] {title}"
        return sender, "[链接/文件]"
    return sender, TYPES.get(base, "")


def load_contact_info(cid: str):
    p = os.path.join(PLAIN, "contact.db")
    if not os.path.exists(p):
        raise FileNotFoundError(f"contact.db not found in {PLAIN}")
    c = ro(p)
    try:
        names = dict(
            c.execute(
                "select username, coalesce(nullif(remark,''), nullif(nick_name,''), username) from contact"
            )
        )
        row = c.execute(
            "select username, alias, remark, nick_name, description from contact where username=?",
            (cid,),
        ).fetchone()
        alias = (row[1] or "").strip() if row else ""
        remark = (row[2] or "").strip() if row else ""
        nick = (row[3] or "").strip() if row else ""
        desc = (row[4] or "").strip() if row else ""

        member_names = []
        if cid.endswith("@chatroom"):
            room = c.execute(
                "select id from chat_room where username=?", (cid,)
            ).fetchone()
            if room:
                mrows = c.execute(
                    """select n.username, coalesce(nullif(ct.remark,''), nullif(ct.nick_name,''), n.username)
                       from chatroom_member cm
                       join name2id n on n.rowid = cm.member_id
                       left join contact ct on ct.username = n.username
                       where cm.room_id = ?
                       limit 12""",
                    (room[0],),
                ).fetchall()
                for uname, mname in mrows:
                    if uname and uname != SELF and mname:
                        member_names.append(mname.strip())
        return names, {
            "exists": row is not None,
            "alias": alias,
            "remark": remark,
            "nickName": nick,
            "description": desc,
            "memberNames": member_names,
        }
    finally:
        c.close()


def fetch_recent_rows(cid: str, limit: int = 20):
    tbl = "Msg_" + hashlib.md5(cid.encode()).hexdigest()
    out = []
    for p in msg_dbs():
        try:
            db = ro(p)
        except sqlite3.Error:
            continue
        try:
            ids = dict(db.execute("select rowid, user_name from Name2Id"))
            sql = (
                f"select create_time, sort_seq, real_sender_id, local_type, message_content, "
                f"WCDB_CT_message_content, local_id, server_id from {tbl} "
                f"order by create_time desc, sort_seq desc limit {int(limit)}"
            )
            for ctime, seq, sid, lt, content, ct, lid, svrid in db.execute(sql):
                out.append(
                    (
                        ctime,
                        seq or 0,
                        ids.get(sid, ""),
                        lt,
                        content,
                        ct,
                        lid or 0,
                        svrid or 0,
                    )
                )
        except sqlite3.OperationalError:
            pass
        finally:
            db.close()
    out.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return list(reversed(out[:limit]))


def infer_scene(is_group: bool, display_name: str, remark: str, desc: str, turns: list) -> str:
    label_text = f"{display_name} {remark} {desc}"
    if is_group:
        if any(k in label_text for k in CASUAL_GROUP_HINTS):
            return "闲聊群"
        return "工作群"
    if any(k in label_text for k in COLLEAGUE_HINTS):
        return "私聊-同事"
    if any(k in label_text for k in FRIEND_HINTS):
        return "私聊-朋友"
    if any(k in label_text for k in EXTERNAL_HINTS):
        return "私聊-外部合作"
    # Check if remark has company-dash pattern like "张三-某公司" or "某公司-张三"
    if remark and ("-" in remark or "—" in remark or "｜" in remark or "|" in remark):
        return "私聊-外部合作"
    # Check recent turns for formal cues ("您", "贵司", "合作", "拜访")
    joined = " ".join(t.get("text", "") for t in turns[-5:])
    if any(k in joined for k in ("贵司", "您好", "合作", "投资", "拜访", "约个时间")):
        return "私聊-外部合作"
    return "私聊-同事"


def dedup_nonempty(items):
    seen = set()
    res = []
    for x in items:
        x = (x or "").strip()
        if x and x not in seen:
            seen.add(x)
            res.append(x)
    return res


def get_chat_context(cid: str, max_turns: int = 5):
    cid = (cid or "").strip()
    if not ID_RE.fullmatch(cid):
        raise ValueError(f"非法的 chatId: {cid[:40]!r}")
    is_group = cid.endswith("@chatroom")
    names, info = load_contact_info(cid)

    remark = info["remark"]
    nick = info["nickName"]
    alias = info["alias"]
    member_names = info["memberNames"]

    if is_group:
        display_name = remark or nick or ("、".join(member_names[:3]) if member_names else cid)
        search_queries = dedup_nonempty(
            [
                remark,
                nick,
                "、".join(member_names[:3]) if member_names else "",
                " ".join(member_names[:2]) if len(member_names) >= 2 else "",
            ]
        )
        verify_names = dedup_nonempty([remark, nick, display_name])
    else:
        display_name = remark or nick or cid
        # For private chats: prefer unique WeChat ID (alias, or custom non-wxid username) first!
        custom_wxid = (
            cid
            if (not cid.startswith("wxid_") and cid != "filehelper" and "@" not in cid and not cid.startswith("gh_"))
            else ""
        )
        search_queries = dedup_nonempty([alias, custom_wxid, remark, nick])
        verify_names = dedup_nonempty([remark, nick, display_name])

    raw_rows = fetch_recent_rows(cid, limit=25)
    vmap = voice_cache_map()
    turns = []
    for ctime, _seq, sid, lt, content, ct, lid, svrid in raw_rows:
        base = lt & 0xFFFFFFFF
        if base in (10000, 10002):
            continue
        snd, txt = text_of(lt, content, ct)
        if base == 34:
            vt = vmap.get(voice_key(cid, svrid, lid, ctime))
            txt = f"[语音] {vt}" if vt else "[语音]"
        txt = (txt or "").strip()
        if not txt:
            continue
        if sid == SELF:
            role = OWNER_NAME
        elif is_group:
            k = snd or sid
            role = names.get(k, k) or "群友"
        else:
            role = "对方"
        turns.append({"role": role, "text": txt[:400], "ts": ctime})

    recent_turns = turns[-max_turns:]
    scene = infer_scene(is_group, display_name, remark, info["description"], recent_turns)

    return {
        "chatId": cid,
        "isGroup": is_group,
        "existsInContacts": info["exists"],
        "displayName": display_name,
        "remark": remark,
        "nickName": nick,
        "alias": alias,
        "searchQueries": search_queries,
        "verifyNames": verify_names,
        "memberHints": member_names[:6] if (is_group and not remark and not nick) else [],
        "scene": scene,
        "context": [{"role": t["role"], "text": t["text"]} for t in recent_turns],
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"error": "usage: wx_context.py <chatId> [max_turns]"}, ensure_ascii=False))
        sys.exit(2)
    cid = sys.argv[1]
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    try:
        res = get_chat_context(cid, max_turns=n)
        print(json.dumps(res, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        sys.exit(1)
