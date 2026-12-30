"""Read-only WeChat 4.x AuthorizedReader for Nia GroupChat Bridge.

Reads the operator's local encrypted WeChat databases into an isolated 0700
directory without touching WeChat data or the legacy wx_watch.py state/plain dir.
Supports private/group messages, quoted replies, local image/video-thumb/sticker
media, cached voice transcripts, and Moments posts/owner-directed interactions.
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Iterable
from urllib.parse import urlsplit

from timeline_bridge import BridgeError, http_link
from wechat.adapter import (
    Attachment,
    CatalogState,
    FinderCard,
    LinkCard,
    ProgressKey,
    Record,
    RecordKey,
    Session,
    SessionKey,
    SessionState,
    Snapshot,
    _stream_key,
    timeline_id as wx_timeline_id,
)

try:
    import zstandard

    _ZSTD_LOCAL = threading.local()
except Exception:
    zstandard = None
    _ZSTD_LOCAL = None

_CC = ctypes.CDLL(ctypes.util.find_library("System"))
_PAGE = 4096
_SALT = 16
_RESERVE = 80
_IV = 16
_HDR = b"SQLite format 3\x00"
_SAFE_MAX = (1 << 53) - 1
_MAX_EPOCH_SEC = 253402300799
_IMG_MAGIC = b"\x07\x08V2\x08\x07"
_CHUNK = 64 * 1024
_AVATAR_MAX = 512 * 1024
_AVATAR_MIMES = frozenset({"image/jpeg", "image/png", "image/webp"})
_STICKER_MAX = 5 * 1024 * 1024
_SNS_IMG_MAX = 8 * 1024 * 1024
_IMG_MAX = 16 * 1024 * 1024
_VIDEO_MAX = 30 * 1024 * 1024
_VIDEO_ENC_LEN = 0x20000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UNSAFE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]+")
_WX_AVATAR_HOSTS = re.compile(
    r"^(wx\.qlogo\.cn|mmhead\.c2c\.wechat\.com|mmhead\.hk\.wechat\.com|wework\.qpic\.cn|shp\.qpic\.cn|p\.qpic\.cn)$",
    re.I,
)
_STICKER_HOSTS = re.compile(
    r"^https?://[A-Za-z0-9.-]+\.(qpic\.cn|weixin\.qq\.com|wechat\.com|qq\.com)(:\d+)?/"
)
_SNS_HOSTS = re.compile(
    r"^https?://(?:[A-Za-z0-9.-]+\.(?:qpic\.cn|qlogo\.cn|weixin\.qq\.com|wechat\.com|video\.qq\.com)|wxapp\.tc\.qq\.com)(:\d+)?/"
)
_WXGF_DECODE_HELPER = (
    "import sys, io, re, struct, av\n"
    "raw = sys.stdin.buffer.read()\n"
    "vps = [m.start() for m in re.finditer(re.escape(b'\\x00\\x00\\x00\\x01\\x40\\x01'), raw)]\n"
    "if not vps:\n"
    "    i = raw.find(b'\\x00\\x00\\x00\\x01')\n"
    "    segs = [raw[i:]] if i >= 0 else []\n"
    "else:\n"
    "    segs = []\n"
    "    for n, s in enumerate(vps):\n"
    "        e = len(raw) if n + 1 == len(vps) else vps[n + 1]\n"
    "        if n + 1 < len(vps) and e - 4 > s and struct.unpack('>I', raw[e - 4:e])[0] == "
    "(vps[n + 2] - 4 if n + 2 < len(vps) else len(raw)) - e:\n"
    "            e -= 4\n"
    "        segs.append(raw[s:e])\n"
    "ordered = sorted(segs, key=len, reverse=True) if len(segs) > 1 else segs\n"
    "def enc(frame):\n"
    "    yuv = frame.reformat(format='yuvj420p')\n"
    "    buf = io.BytesIO()\n"
    "    with av.open(buf, mode='w', format='mjpeg') as out:\n"
    "        st = out.add_stream('mjpeg')\n"
    "        st.width, st.height, st.pix_fmt = yuv.width, yuv.height, 'yuvj420p'\n"
    "        st.qmin, st.qmax = 2, 5\n"
    "        yuv.pts = 0\n"
    "        for pkt in st.encode(yuv): out.mux(pkt)\n"
    "        for pkt in st.encode(None): out.mux(pkt)\n"
    "    return buf.getvalue()\n"
    "best = None\n"
    "for seg in ordered:\n"
    "    try:\n"
    "        with av.open(io.BytesIO(seg), format='hevc') as c:\n"
    "            for frame in c.decode(video=0):\n"
    "                if 'gray' in frame.format.name:\n"
    "                    best = best or frame\n"
    "                    break\n"
    "                sys.stdout.buffer.write(enc(frame)); sys.exit(0)\n"
    "    except Exception:\n"
    "        continue\n"
    "if best is not None:\n"
    "    sys.stdout.buffer.write(enc(best)); sys.exit(0)\n"
    "sys.exit(2)\n"
)

SKIP_USERNAMES = frozenset(
    {
        "brandsessionholder",
        "brandservicesessionholder",
        "@placeholder_foldgroup",
        "notifymessage",
        "fmessage",
        "floatbottle",
        "medianote",
        "weixin",
        "newsapp",
        "qqmail",
        "tmessage",
        "qmessage",
    }
)

MSG_TYPES = {
    1: "",
    3: "[图片]",
    34: "[语音]",
    42: "[名片]",
    43: "[视频]",
    47: "[表情]",
    48: "[位置]",
    49: "[链接/文件]",
    50: "[通话]",
    10000: "[系统消息]",
    10002: "[撤回]",
}


def _skip_user(username: str) -> bool:
    return not username or username in SKIP_USERNAMES or username.startswith("gh_")


def _utf16_clip(value: str, limit: int) -> str:
    if len(value) <= limit and len(value.encode("utf-16-le", errors="ignore")) <= 2 * limit:
        return value
    raw = value.encode("utf-16-le", errors="ignore")[: 2 * limit]
    return raw.decode("utf-16-le", errors="ignore")


def _clean_text(value: object, limit: int) -> str:
    if isinstance(value, bytes):
        s = value.decode("utf-8", errors="replace")
    elif isinstance(value, str):
        s = value
    else:
        s = ""
    s = _UNSAFE_RE.sub("", s)
    return _utf16_clip(s, limit)


def _clean_label(value: object, fallback: str, limit: int = 80) -> str:
    if isinstance(value, bytes):
        s = value.decode("utf-8", errors="replace")
    elif isinstance(value, str):
        s = value
    else:
        s = ""
    s = _CTRL_RE.sub(" ", s).strip()
    if not s:
        s = _CTRL_RE.sub(" ", fallback).strip() or "未知"
    return _utf16_clip(s, limit).strip() or "未知"


def _safe_https_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if value.startswith("http://"):
        try:
            hp = urlsplit(value)
            if (
                hp.scheme == "http"
                and hp.hostname
                and hp.username is None
                and hp.password is None
                and _WX_AVATAR_HOSTS.fullmatch(hp.hostname)
            ):
                value = "https://" + value[7:]
        except ValueError:
            return None
    if not value.startswith("https://"):
        return None
    if len(value) > 2048 or any(c.isspace() for c in value) or _UNSAFE_RE.search(value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return None
    except ValueError:
        return None
    return value


def _b2s(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def _xml_tag(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)
    if not m:
        return ""
    val = re.sub(r"^<!\[CDATA\[|\]\]>$", "", m.group(1).strip())
    return html.unescape(val).strip()


def _pb_str(buf: bytes | None, field: int) -> str:
    b = buf or b""
    i = 0

    def varint() -> int:
        nonlocal i
        res = shift = 0
        while True:
            x = b[i]
            i += 1
            res |= (x & 0x7F) << shift
            shift += 7
            if x < 0x80:
                return res

    try:
        while i < len(b):
            key = varint()
            fn, wt = key >> 3, key & 7
            if wt == 0:
                varint()
            elif wt == 2:
                n = varint()
                val = b[i : i + n]
                i += n
                if fn == field:
                    return val.decode("utf-8", errors="replace")
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            else:
                return ""
    except Exception:
        return ""
    return ""


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    out = ctypes.create_string_buffer(len(data))
    moved = ctypes.c_size_t(0)
    # kCCDecrypt=1, kCCAlgorithmAES=0, options=0
    if _CC.CCCrypt(1, 0, 0, key, len(key), iv, data, len(data), out, len(data), ctypes.byref(moved)) != 0:
        raise RuntimeError("CCCrypt CBC failed")
    return out.raw[: moved.value]


def _aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    out = ctypes.create_string_buffer(len(data))
    moved = ctypes.c_size_t(0)
    # kCCDecrypt=1, kCCAlgorithmAES=0, kCCOptionECBMode=2
    if _CC.CCCrypt(1, 0, 2, key, len(key), None, data, len(data), out, len(data), ctypes.byref(moved)) != 0:
        raise RuntimeError("CCCrypt ECB failed")
    return out.raw[: moved.value]


def _sniff_image(raw: bytes) -> str | None:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return (0, -1)


def _db_sig(src: Path) -> tuple[int, int, int, int]:
    m1, s1 = _file_sig(src)
    m2, s2 = _file_sig(Path(str(src) + "-wal"))
    return (m1, s1, m2, s2)


def _decompress_content(content: object, ct: object) -> str:
    if isinstance(content, bytes):
        if ct == 4 and zstandard is not None and _ZSTD_LOCAL is not None:
            try:
                zd = getattr(_ZSTD_LOCAL, "dctx", None)
                if zd is None:
                    zd = zstandard.ZstdDecompressor()
                    _ZSTD_LOCAL.dctx = zd
                return zd.decompress(content, max_output_size=1 << 22).decode("utf-8", errors="replace")
            except Exception:
                return ""
        return content.decode("utf-8", errors="replace")
    return content if isinstance(content, str) else ""


def _parse_location(xml: str) -> str | None:
    m = re.search(r"<location\s+([^>]*?)/?>", xml)
    if not m:
        return None
    attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
    label = html.unescape(attrs.get("label") or "").strip()
    poiname = html.unescape(attrs.get("poiname") or "").strip()
    if poiname and label:
        return f"[位置] {poiname}（{label}）" if poiname not in label else f"[位置] {label}"
    if poiname or label:
        return f"[位置] {poiname or label}"
    return None


def _parse_record(xml: str) -> str | None:
    rec = _xml_tag(xml, "recorditem")
    if not rec:
        return None
    title = _xml_tag(rec, "title") or _xml_tag(xml, "title") or "聊天记录"
    items = []
    for blk in re.findall(r"<dataitem\b[^>]*>(.*?)</dataitem>", rec, re.S)[:20]:
        who = _xml_tag(blk, "sourcename")
        desc = _xml_tag(blk, "datadesc") or _xml_tag(blk, "datatitle") or "[消息]"
        desc = re.sub(r"\s+", " ", desc).strip()[:160]
        items.append(f"{who}：{desc}" if who else desc)
    if not items:
        return f"[聊天记录·{title}]"
    return f"[聊天记录·{title}]\n" + "\n".join(items)


def _parse_message_text(ltype: int, content: object, ct: object) -> tuple[str | None, str, str | None, str]:
    """Return (group_sender_wxid, display_text, reply_to_text, raw_xml_for_sticker)."""
    base = ltype & 0xFFFFFFFF
    sub = ltype >> 32
    raw = _decompress_content(content, ct)
    sender = None
    body = raw
    if ":\n" in body[:80] and not body.startswith("<"):
        sender, body = body.split(":\n", 1)
    fallback = MSG_TYPES.get(base, "[消息]")
    if base == 1:
        return sender, body.strip() or "[空消息]", None, ""
    if base == 47:
        return sender, fallback, None, body
    if base == 48:
        return sender, _parse_location(body) or fallback, None, ""
    if base == 49:
        title = _xml_tag(body, "title")
        if sub == 19:
            rec = _parse_record(body)
            if rec:
                return sender, rec, None, ""
        if sub == 57:
            reply_to = None
            rm = re.search(r"<refermsg>(.*?)</refermsg>", body, re.S)
            if rm:
                blk = rm.group(1)
                rt = _xml_tag(blk, "type")
                who = _xml_tag(blk, "displayname")
                qbody = _xml_tag(blk, "content")
                if rt == "1":
                    qbody = re.sub(r"^[^:\n<]{1,64}:\n", "", qbody)
                elif rt == "49":
                    qtitle = _xml_tag(qbody, "title")
                    qbody = qtitle or "[链接/文件]"
                else:
                    qbody = MSG_TYPES.get(int(rt) if rt.isdigit() else -1, "[消息]") or "[消息]"
                qbody = re.sub(r"\s+", " ", qbody).strip()
                if len(qbody) > 200:
                    qbody = qbody[:200] + "…"
                if qbody:
                    reply_to = f"{who}：{qbody}" if who else qbody
            return sender, title or "[引用回复]", reply_to, ""
        src_name = _xml_tag(body, "sourcedisplayname") or _xml_tag(body, "appname")
        url = _xml_tag(body, "url")
        head = f"[链接/文件·{src_name}]" if src_name else "[链接/文件]"
        parts = [head]
        if title:
            parts.append(title)
        if url:
            parts.append(url)
        return sender, " ".join(parts).strip(), None, ""
    if base == 50:
        m = re.search(r"<msg><!\[CDATA\[(.*?)\]\]></msg>", body, re.S)
        extra = m.group(1).strip() if m else ""
        return sender, (f"[通话] {extra}" if extra else "[通话]"), None, ""
    if base == 10000:
        txt = re.sub(r"<[^>]+>", "", body).strip()
        return sender, txt[:500] or fallback, None, ""
    if base == 10002:
        txt = _xml_tag(body, "replacemsg") or fallback
        return sender, txt[:200], None, ""
    return sender, fallback, None, ""


_SNS_LINK_TYPES = frozenset({3, 5, 30, 34, 42, 47})


def _fmt_duration(raw: str) -> str:
    if not raw:
        return ""
    try:
        sec = int(float(raw.strip()))
    except ValueError:
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_CARD_BAD_RE = re.compile(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def _clean_card_text(raw: str, limit: int = 512) -> str | None:
    if not raw:
        return None
    s = " ".join(_CARD_BAD_RE.sub(" ", raw).split())
    if not s:
        return None
    s = s[:limit]
    while len(s.encode("utf-16-le", errors="surrogatepass")) > 2 * limit:
        s = s[:-1]
    s = s.strip()
    return s or None


def _parse_pos_int(raw: str, hi: int) -> int | None:
    if not raw:
        return None
    try:
        val = int(round(float(raw.strip())))
    except (ValueError, OverflowError):
        return None
    return val if 1 <= val <= hi else None


def _upgrade_sns_https(url: str) -> str:
    if not url or not _SNS_HOSTS.match(url):
        return ""
    if url.startswith("http://"):
        url = "https://" + url[7:]
    if not url.startswith("https://") or len(url) > 2048 or any(c.isspace() for c in url) or _UNSAFE_RE.search(url):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return ""
    except ValueError:
        return ""
    return url


def _parse_sns_post(xml: str) -> dict:
    co_m = re.search(r"<ContentObject>(.*?)</ContentObject>", xml, re.S)
    co = co_m.group(1) if co_m else ""
    ff_m = re.search(r"<finderFeed>(.*?)</finderFeed>", co, re.S)
    finder = ""
    finder_media = None
    finder_card = None
    if ff_m:
        ff_body = ff_m.group(1)
        co = co.replace(ff_m.group(0), "")
        nick_raw = _xml_tag(ff_body, "nickname")
        account_name = _clean_card_text(nick_raw, 128)
        ff_media_blocks = re.findall(r"<media>(.*?)</media>", ff_body, re.S)
        first_media = ff_media_blocks[0] if ff_media_blocks else ""
        ff_nomedia = re.sub(r"<mediaList>.*?</mediaList>", "", ff_body, flags=re.S)
        raw_mt = _xml_tag(first_media, "mediaType") or _xml_tag(ff_nomedia, "mediaType")
        media_kind = {"4": "video", "2": "image"}.get(raw_mt)
        if account_name and media_kind:
            friend_text = _xml_tag(xml, "contentDesc")
            desc = _clean_card_text(_xml_tag(ff_body, "desc"), 512)
            if desc and friend_text and _clean_card_text(friend_text, 512) == desc:
                desc = None
            verified = _xml_tag(ff_body, "authIconType") in ("1", "2")
            cover_url = _upgrade_sns_https(_xml_tag(first_media, "thumbUrl") or _xml_tag(first_media, "coverUrl")) or None
            avatar_url = _upgrade_sns_https(_xml_tag(ff_body, "avatar")) or None
            width = _parse_pos_int(_xml_tag(first_media, "width"), 65535)
            height = _parse_pos_int(_xml_tag(first_media, "height"), 65535)
            if width is None or height is None:
                width = height = None
            duration_seconds = (
                _parse_pos_int(_xml_tag(first_media, "videoPlayDuration") or _xml_tag(ff_body, "videoPlayDuration"), 86400)
                if media_kind == "video"
                else None
            )
            media_count = (
                _parse_pos_int(_xml_tag(ff_body, "mediaCount"), 999)
                or (len(ff_media_blocks) if 1 <= len(ff_media_blocks) <= 999 else None)
                if media_kind == "image"
                else None
            )
            finder_card = {
                "account_name": account_name,
                "media_kind": media_kind,
                "description": desc,
                "verified": verified,
                "duration_seconds": duration_seconds,
                "media_count": media_count,
                "width": width,
                "height": height,
                "cover_url": cover_url,
                "avatar_url": avatar_url,
            }
            summary_tail = f"：{desc}" if desc else ""
            return {
                "body": friend_text,
                "summary": (friend_text or f"[视频号] {account_name}{summary_tail}")[:40],
                "medias": [],
                "link_card": None,
                "finder_card": finder_card,
            }
        desc_fb = _xml_tag(ff_body, "desc")[:300]
        dur = _fmt_duration(_xml_tag(ff_body, "videoPlayDuration"))
        finder = f"[视频号] {nick_raw}" + (f" ({dur})" if dur else "") + (f"：{desc_fb}" if desc_fb else "")
        for fm in ff_media_blocks:
            cover_url = _xml_tag(fm, "coverUrl") or _xml_tag(fm, "thumbUrl")
            if cover_url and _SNS_HOSTS.match(cover_url):
                finder_media = {"video": False, "url": cover_url, "attrs": {}, "enc": ""}
                break
    ctype_m = re.match(r".*?<type>(\d+)</type>", re.sub(r"<mediaList>.*?</mediaList>", "", co, flags=re.S), re.S)
    ctype = int(ctype_m.group(1)) if ctype_m else 0
    is_link_type = ctype in _SNS_LINK_TYPES
    medias = []
    link_thumb = None
    if not is_link_type:
        for m in re.findall(r"<media>(.*?)</media>", co, re.S):
            mt = re.search(r"<type>(\d+)</type>", m)
            is_video = bool(mt and mt.group(1) == "6")
            m_clean = re.sub(r"<LivePhoto>.*?</LivePhoto>", "", m, flags=re.S)
            t = re.search(r"<thumb([^>]*)>(.*?)</thumb>", m_clean, re.S) if is_video else re.search(r"<url([^>]*)>(.*?)</url>", m_clean, re.S)
            if not t and not is_video:
                t = re.search(r"<thumb([^>]*)>(.*?)</thumb>", m_clean, re.S)
            if t:
                attrs = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', t.group(1)))
                url = html.unescape(t.group(2).strip())
                enc_m = re.search(r'<enc key="(\d+)"', m_clean)
                item = {
                    "video": is_video,
                    "url": url,
                    "attrs": attrs,
                    "enc": enc_m.group(1) if enc_m else "",
                }
                if is_video:
                    vm = re.search(r"<url([^>]*)>(.*?)</url>", m_clean, re.S)
                    if vm:
                        item["video_attrs"] = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', vm.group(1)))
                        item["video_url"] = html.unescape(vm.group(2).strip())
                medias.append(item)
    else:
        media_blocks = re.findall(r"<media>(.*?)</media>", co, re.S)
        for tag in ("thumb", "url"):
            if link_thumb is not None:
                break
            for m in media_blocks:
                tm = re.search(rf"<{tag}([^>]*)>(.*?)</{tag}>", m, re.S)
                if not tm:
                    continue
                cand = html.unescape(tm.group(2).strip())
                if not _SNS_HOSTS.match(cand):
                    continue
                if tag == "url" and (urlsplit(cand).hostname or "").lower() == "mp.weixin.qq.com":
                    continue
                attrs = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', tm.group(1)))
                enc_m = re.search(r'<enc key="(\d+)"', m)
                link_thumb = {"url": cand, "attrs": attrs, "enc": enc_m.group(1) if enc_m else ""}
                break
    if finder_media is not None:
        medias.insert(0, finder_media)
    loc_m = re.search(r'<location [^>]*poiName="([^"]*)"', xml)
    location = html.unescape(loc_m.group(1)).strip() if loc_m and loc_m.group(1) else ""
    title = "" if ctype == 15 else _xml_tag(co, "title")
    url = "" if ctype == 15 else _xml_tag(co, "contentUrl")
    if not url.startswith(("http://", "https://")):
        url = ""
    text = _xml_tag(xml, "contentDesc")
    card_title = _clean_card_text(title, 512) if (is_link_type and url and http_link(url)) else None
    link_card = None
    if card_title:
        link_card = {
            "url": url,
            "title": card_title,
            "source_name": _clean_card_text(_xml_tag(xml, "sourceNickName"), 128),
            "description": _clean_card_text(_xml_tag(co, "description"), 512),
            "thumb": link_thumb,
        }
    n_video = sum(1 for md in medias if md["video"])
    n_img = len(medias) - n_video
    has_attached_img = any(
        (not md["video"]) and md.get("url") and _SNS_HOSTS.match(md["url"])
        for md in medias[:9]
    )
    parts = []
    if text:
        parts.append(text)
    if finder:
        parts.append(finder)
    elif link_card is None and (title or url):
        if is_link_type and url:
            if title:
                parts.append(f"[链接] {title}")
        else:
            parts.append(f"[链接] {title}" + (f" {url}" if url else ""))
    if not finder and not is_link_type:
        if not text and not title:
            if n_video:
                parts.append("[视频]")
            elif not has_attached_img:
                parts.append("[图片]" if n_img else "[动态]")
        elif medias and not title:
            if n_video:
                parts.append("[视频]")
            elif not has_attached_img and n_img:
                parts.append(f"[{n_img} 张图]")
    if location:
        parts.append(f"[位置] {location}")
    if link_card is None and is_link_type and url:
        parts.append(url)
    if link_card is not None:
        body = "\n".join(parts)
    else:
        body = "\n".join(parts) if (parts or has_attached_img) else "[动态]"
    return {
        "body": body,
        "summary": (text or finder or title or ("[视频]" if n_video else ("[图片]" if n_img else ("[链接]" if is_link_type else "[动态]"))))[:40],
        "medias": medias,
        "link_card": link_card,
        "finder_card": None,
    }


def _sns_summary(xml: str) -> str:
    desc = re.sub(r"\s+", " ", _xml_tag(xml, "contentDesc")).strip()
    if desc:
        return desc[:24] + ("…" if len(desc) > 24 else "")
    title = _xml_tag(xml, "title")
    if title:
        return "[链接] " + title[:20]
    mtype = re.search(r"<media>.*?<type>(\d+)</type>", xml, re.S)
    if mtype and mtype.group(1) == "6":
        return "[视频]"
    if "<media>" in xml:
        return "[图片]"
    return "[动态]"


def _parse_self_like(xml: str, self_id: str) -> int | None:
    if not self_id or "<like_user_list>" not in xml or self_id not in xml:
        return None
    m_lf = re.search(r"<like_flag>(\d)</like_flag>", xml)
    if m_lf and m_lf.group(1) != "1":
        return None
    m_ll = re.search(r"<like_user_list>(.*?)</like_user_list>", xml, re.S)
    if not m_ll:
        return None
    best: int | None = None
    for blk in re.findall(r"<user_comment>(.*?)</user_comment>", m_ll.group(1), re.S):
        if _xml_tag(blk, "username") != self_id:
            continue
        b_del = _xml_tag(blk, "b_deleted")
        if b_del and b_del != "0":
            continue
        typ = _xml_tag(blk, "type")
        if typ and typ != "1":
            continue
        ct_s = _xml_tag(blk, "create_time")
        if ct_s.isdigit():
            ct_i = int(ct_s)
            if ct_i > 0 and (best is None or ct_i > best):
                best = ct_i
    return best


def _self_comment_order(ct_i: int, cid_key: str) -> int:
    seq = int(cid_key) % 900 if cid_key.isdigit() else 0
    return ct_i * 1000 + 2 + seq


def _parse_self_comments(xml: str, author: str, self_id: str) -> list[tuple[str, str, int, str, bool, str]]:
    """Return list of (cid_key, peer, create_time, content, is_reply, ref_username) for self comments."""
    if not self_id or "<comment_user_list>" not in xml or self_id not in xml:
        return []
    m_cl = re.search(r"<comment_user_list>(.*?)</comment_user_list>", xml, re.S)
    if not m_cl:
        return []
    blocks = re.findall(r"<user_comment>(.*?)</user_comment>", m_cl.group(1), re.S)
    cmt_authors: dict[tuple[str, str], str] = {}
    for blk in blocks:
        cu = _xml_tag(blk, "username")
        if not cu:
            continue
        cid = _xml_tag(blk, "comment_id")
        cid64 = _xml_tag(blk, "comment_64id")
        if cid and cid != "0":
            cmt_authors[("id", cid)] = cu
        if cid64 and cid64 != "0":
            cmt_authors[("64", cid64)] = cu
    out: list[tuple[str, str, int, str, bool, str]] = []
    seen_keys: set[str] = set()
    for blk in blocks:
        if _xml_tag(blk, "username") != self_id:
            continue
        b_del = _xml_tag(blk, "b_deleted")
        if b_del and b_del != "0":
            continue
        typ = _xml_tag(blk, "type")
        if typ and typ != "2":
            continue
        ct_s = _xml_tag(blk, "create_time")
        if not ct_s.isdigit():
            continue
        ct_i = int(ct_s)
        if ct_i <= 0:
            continue
        cid = _xml_tag(blk, "comment_id")
        cid64 = _xml_tag(blk, "comment_64id")
        if cid and cid != "0":
            cid_key = cid
        elif cid64 and cid64 != "0":
            cid_key = f"64_{cid64}"
        else:
            continue
        if cid_key in seen_keys:
            continue
        seen_keys.add(cid_key)
        rcid = _xml_tag(blk, "ref_comment_id")
        rcid64 = _xml_tag(blk, "ref_comment_64id")
        ref_u = _xml_tag(blk, "ref_username")
        if not ref_u:
            if rcid and rcid != "0":
                ref_u = cmt_authors.get(("id", rcid), "")
            elif rcid64 and rcid64 != "0":
                ref_u = cmt_authors.get(("64", rcid64), "")
        if author == self_id:
            if not ref_u or ref_u == self_id or _skip_user(ref_u):
                continue
            peer = ref_u
            is_reply = True
        else:
            if not author or _skip_user(author):
                continue
            peer = author
            is_reply = bool(ref_u)
        out.append((cid_key, peer, ct_i, _xml_tag(blk, "content"), is_reply, ref_u))
    return out


def _safe_epoch_dt(ts: int) -> datetime:
    if not isinstance(ts, int) or ts <= 0:
        return _EPOCH
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return _EPOCH


def _eff_epoch_sec(ts: int) -> int:
    if not isinstance(ts, int) or ts <= 0:
        return 0
    try:
        datetime.fromtimestamp(ts, tz=timezone.utc)
        return ts
    except (OSError, OverflowError, ValueError):
        return 0


@dataclass(frozen=True, slots=True)
class _MediaTarget:
    kind: str  # img_dat, video_thumb, video_mp4, sticker_url, sns_media, sns_link_thumb, sns_finder_img, sns_video
    path: str = ""
    url: str = ""
    attrs: dict | None = None
    enc: str = ""
    video_url: str = ""
    video_attrs: dict | None = None


class WeChatReader:
    """Thread-safe, account-scoped, read-only WeChat 4.x reader."""

    def __init__(
        self,
        config_path: Path | None = None,
        plain_dir: Path | None = None,
    ) -> None:
        if config_path is None:
            env_cfg = os.environ.get("WECHAT_CONFIG", "").strip()
            config_path = (
                Path(os.path.expanduser(env_cfg))
                if env_cfg
                else Path(__file__).resolve().parent.parent / "wechat.config.json"
            )
        self._config_path = Path(os.path.expanduser(config_path))
        cfg = json.loads(self._config_path.read_text(encoding="utf-8"))
        keys_path = Path(os.path.expanduser(cfg["dbKeysFile"]))
        keys_data = json.loads(keys_path.read_text(encoding="utf-8"))
        self._keys: dict[str, str] = keys_data["keys_by_db"]
        self._wxid: str = cfg.get("wxid") or keys_data.get("wxid", "")
        self._self_id: str = cfg.get("selfId") or (self._wxid.rsplit("_", 1)[0] if "_" in self._wxid else self._wxid)
        if not self._wxid or not self._self_id:
            raise ValueError("missing WeChat wxid/selfId")
        self._account_key = "wx_" + hashlib.sha256(self._self_id.encode("utf-8")).hexdigest()[:32]
        data_dir = Path(os.path.expanduser(cfg["wechatDataDir"]))
        self._account_dir = data_dir / self._wxid
        self._root = self._account_dir / "db_storage"
        if not self._root.is_dir():
            raise ValueError("WeChat db_storage directory not found")

        self._plain_dir = plain_dir or (Path.home() / ".config/nia-timeline/wx-plain")
        self._plain_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self._plain_dir, 0o700)

        self._voice_cache = Path(os.path.expanduser(cfg.get("voiceCacheDb", ""))) if cfg.get("voiceCacheDb") else None
        self._img_key: tuple[bytes, int] | None = None
        img_key_path = cfg.get("imageKeyFile")
        if img_key_path:
            kp = Path(os.path.expanduser(img_key_path))
            if kp.exists():
                kd = json.loads(kp.read_text(encoding="utf-8"))
                self._img_key = (kd["aes_key"].encode("ascii"), int(kd["xor_key"]))

        self._msg_rels = tuple(
            sorted(
                k
                for k in self._keys
                if k.startswith("message/message_") and k.endswith(".db") and k.split("_")[-1][:-3].isdigit()
            )
        )
        self._required_rels = ("session/session.db", "contact/contact.db", *self._msg_rels)
        self._optional_rels = tuple(k for k in ("sns/sns.db", "message/message_resource.db") if k in self._keys)

        # _refresh_lock serializes the single write path (decrypt + diff + CatalogState build).
        # _lock guards only tiny in-memory lookup caches (_media_index, _wxgf_cache).
        self._refresh_lock = threading.Lock()
        self._lock = threading.RLock()
        self._decrypted_sigs: dict[str, tuple[int, int, int, int]] = {}
        self._last_source_sig: tuple | None = None
        self._revision: str = "wx-init"
        self._inventory_ok = False

        # Split file-signature caches (published via immutable dict/tuple pointer swaps)
        self._contact_sig: tuple[int, int] | None = None
        self._session_db_sig: tuple[int, int] | None = None
        self._contacts: dict[str, tuple[str, str | None]] = {}  # username -> (title, https_avatar)
        self._contact_flags: dict[str, tuple[int, int]] = {}  # username -> (flag, notify)
        self._contact_md5_map: dict[str, str] = {}
        self._session_rows: dict[str, tuple[bool, bool]] = {}  # username -> (is_group, muted)
        self._session_previews: dict[str, tuple[int, str]] = {}  # username -> (last_timestamp, single-line summary)
        self._md5_to_user: dict[str, str] = {}
        self._sessions: dict[SessionKey, Session] = {}
        self._tid_map: dict[str, SessionKey] = {}
        self._user_to_tid: dict[str, str] = {}

        # Per-table message fingerprints & tail state (only >= active_since non-self rows)
        self._active_since_sec: int | None = None
        self._shard_file_sigs: dict[str, tuple[int, int]] = {}
        self._tbl_fingerprints: dict[
            tuple[str, str],
            tuple[int, int | None, int | None, int | None, int, int | None, int | None],
        ] = {}
        self._tbl_state: dict[tuple[str, str], tuple[str, int | None, tuple[tuple[int, int | None], ...], int | None, int | None]] = {}
        self._user_tbls: dict[str, set[tuple[str, str]]] = {}
        self._catalog: CatalogState | None = None

        # Split SNS cache: SnsTimeLine keyed by content hash; SnsMessage_tmp3 read fresh on sns.db change
        self._sns_sig: tuple[int, int] | None = None
        self._sns_tl_cache: dict[int, tuple[bytes, str, int | None, int | None, tuple[tuple[str, str, int, str, bool], ...], str | None]] = {}
        self._sns_posts_by_user: dict[str, list[int]] = {}
        self._sns_inter_by_peer: dict[str, list[int]] = {}
        self._sns_inter_latest_by_peer: dict[str, tuple[int, int, int, bool, str, str, bool, str]] = {}
        self._sns_self_likes_by_peer: dict[str, list[int]] = {}
        self._sns_self_like_latest_by_peer: dict[str, tuple[int, int, str]] = {}
        self._sns_self_comments_by_peer: dict[str, list[tuple[int, str]]] = {}
        self._sns_self_comment_latest_by_peer: dict[str, tuple[int, int, str, bool, bool, str, str]] = {}
        self._sns_latest_by_peer: dict[str, int] = {}
        self._sns_tails_by_peer: dict[str, tuple[tuple[int, int | None], ...]] = {}
        self._sns_user_sig: dict[str, str] = {}

        # Active media locator map scoped to the reader instance (re-verified on open)
        self._media_index: dict[tuple[SessionKey, RecordKey, str], _MediaTarget] = {}
        self._media_max = 10000
        self._wxgf_cache: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()

        # Optional PyAV-enabled Python (for in-memory wxgf HEVC -> JPEG decode & voice ASR)
        asr_py = cfg.get("asrPython")
        self._wxgf_python: str | None = None
        if isinstance(asr_py, str) and asr_py:
            cand_py = os.path.expanduser(asr_py)
            if os.path.isfile(cand_py) and os.access(cand_py, os.X_OK):
                self._wxgf_python = cand_py

        # Ensure optional wx_isaac64 / wx_voice import path
        raw_db_dir = cfg.get("wechatDbDir")
        if isinstance(raw_db_dir, str) and raw_db_dir:
            db_dir_p = Path(os.path.expanduser(raw_db_dir))
            if not db_dir_p.is_absolute():
                db_dir_p = (self._config_path.parent / db_dir_p).resolve()
            self._wx_db_dir: Path | None = db_dir_p
        else:
            self._wx_db_dir = None

        # Non-blocking background voice transcription queue (replaces wx_watch.py ASR)
        self._media_rel: str | None = "message/media_0.db" if "message/media_0.db" in self._keys else None
        self._voice_py: Path | None = (self._wx_db_dir / "wx_voice.py") if self._wx_db_dir else None
        self._media_lock = threading.Lock()
        self._media_dec_sig: tuple[int, int, int, int] | None = None
        self._asr_lock = threading.Lock()
        self._asr_pending: OrderedDict[str, dict] = OrderedDict()
        self._asr_cooldown: dict[str, float] = {}
        self._asr_retried: set[str] = set()
        self._asr_wake = threading.Event()
        self._asr_thread: threading.Thread | None = None

        # Dormant read-only local avatar store (activated once SDK/Gateway supports avatar_version)
        self._head_img_rel: str | None = "head_image/head_image.db" if "head_image/head_image.db" in self._keys else None
        self._head_img_lock = threading.Lock()
        self._head_img_dec_sig: tuple[int, int, int, int] | None = None
        self._head_img_index_sig: tuple[int, int] | None = None
        self._head_img_versions: dict[str, int] = {}

    def _source_sigs(self) -> tuple[dict[str, tuple[int, int, int, int]], tuple[int, int]]:
        sigs = {}
        for rel in (*self._required_rels, *self._optional_rels):
            sigs[rel] = _db_sig(self._root / rel)
        voice_sig = _file_sig(self._voice_cache) if self._voice_cache else (0, -1)
        return sigs, voice_sig

    def _decrypt_one(self, rel: str) -> bool:
        src = self._root / rel
        if not src.exists():
            return False
        dst = self._plain_dir / src.name
        key = bytes.fromhex(self._keys[rel])
        buf = src.read_bytes()
        if len(buf) < _PAGE or len(buf) % _PAGE != 0:
            raise RuntimeError("incomplete database file")
        n_pages = len(buf) // _PAGE

        def dec_page(page: bytes, pgno: int) -> bytes:
            off = _SALT if pgno == 1 else 0
            plain = _aes_cbc_decrypt(key, page[_PAGE - _RESERVE : _PAGE - _RESERVE + _IV], page[off : _PAGE - _RESERVE])
            return (_HDR + plain if pgno == 1 else plain) + page[_PAGE - _RESERVE :]

        pages = {i + 1: dec_page(buf[i * _PAGE : (i + 1) * _PAGE], i + 1) for i in range(n_pages)}
        if pages[1][:16] != _HDR:
            raise RuntimeError("SQLite header mismatch")
        size = n_pages
        wal = Path(str(src) + "-wal")
        if wal.exists() and wal.stat().st_size > 32:
            w = wal.read_bytes()
            s1, s2 = struct.unpack(">II", w[16:24])
            pend: dict[int, bytes] = {}
            pos = 32
            fsz = 24 + _PAGE
            while pos + fsz <= len(w):
                pgno, commit, fs1, fs2 = struct.unpack(">IIII", w[pos : pos + 16])
                if (fs1, fs2) != (s1, s2):
                    break
                pend[pgno] = w[pos + 24 : pos + fsz]
                if commit:
                    for n, p in pend.items():
                        try:
                            pages[n] = dec_page(p, n)
                        except Exception:
                            pass
                    pend.clear()
                    size = commit
                pos += fsz

        p1 = bytearray(pages[1])
        p1[18:20] = b"\x01\x01"
        pages[1] = bytes(p1)
        tmp = self._plain_dir / (src.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fp:
                zero = b"\x00" * _PAGE
                for n in range(1, size + 1):
                    fp.write(pages.get(n, zero))
                fp.flush()
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return True

    def _sync_locked(self) -> str:
        sigs, voice_sig = self._source_sigs()
        combined = (tuple(sorted(sigs.items())), voice_sig)
        if combined == self._last_source_sig and self._inventory_ok:
            return self._revision

        all_ok = True
        for rel, sig in sigs.items():
            dst = self._plain_dir / os.path.basename(rel)
            if sig[1] < 0:
                if rel in self._required_rels:
                    all_ok = False
                continue
            if self._decrypted_sigs.get(rel) == sig and dst.exists():
                continue
            try:
                if self._decrypt_one(rel):
                    self._decrypted_sigs[rel] = sig
            except Exception:
                if not dst.exists() and rel in self._required_rels:
                    all_ok = False

        self._inventory_ok = all_ok and all(
            (self._plain_dir / os.path.basename(r)).exists() for r in self._required_rels
        )
        # Key revision by the decrypted files actually readable + voice cache sig
        active_sigs = []
        for rel in (*self._required_rels, *self._optional_rels):
            p = self._plain_dir / os.path.basename(rel)
            active_sigs.append((rel, self._decrypted_sigs.get(rel), _file_sig(p)))
        payload = json.dumps([active_sigs, voice_sig, self._inventory_ok], separators=(",", ":")).encode("ascii")
        self._revision = "wx-" + hashlib.sha256(payload).hexdigest()[:24]
        self._last_source_sig = combined
        return self._revision

    def _ro_conn(self, name: str) -> sqlite3.Connection:
        p = self._plain_dir / name
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)

    def _load_contacts_if_changed_locked(self) -> bool:
        cp = self._plain_dir / "contact.db"
        if not cp.exists():
            return False
        sig = _file_sig(cp)
        if sig == self._contact_sig:
            return False

        contacts: dict[str, tuple[str, str | None]] = {}
        flags: dict[str, tuple[int, int]] = {}
        md5_map: dict[str, str] = {}
        con = self._ro_conn("contact.db")
        try:
            for u, remark, nick, small, big, flag, notify in con.execute(
                "select username, remark, nick_name, small_head_url, big_head_url, coalesce(flag,0), coalesce(chat_room_notify,1) from contact"
            ):
                u = _b2s(u)
                if not u:
                    continue
                title = _clean_label(remark or nick or u, u)
                avatar = _safe_https_url(_b2s(small)) or _safe_https_url(_b2s(big))
                contacts[u] = (title, avatar)
                flags[u] = (int(flag or 0), int(1 if notify is None else notify))
                md5_map["Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()] = u
            for u, remark, nick, small, big in con.execute(
                "select username, remark, nick_name, small_head_url, big_head_url from stranger"
            ):
                u = _b2s(u)
                if not u:
                    continue
                if u not in contacts:
                    contacts[u] = (_clean_label(remark or nick or u, u), _safe_https_url(_b2s(small)) or _safe_https_url(_b2s(big)))
                md5_map.setdefault("Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest(), u)
        finally:
            con.close()

        self._contacts = contacts
        self._contact_flags = flags
        self._contact_md5_map = md5_map
        self._contact_sig = sig
        return True

    def _load_sessions_if_changed_locked(self, contacts_changed: bool) -> tuple[bool, set[str]]:
        sp = self._plain_dir / "session.db"
        if not sp.exists():
            return False, set()
        sig = _file_sig(sp)
        if sig == self._session_db_sig and not contacts_changed:
            return False, set()

        contacts = self._contacts
        flags = self._contact_flags
        md5_map = dict(self._contact_md5_map)
        old_users = set(self._session_rows.keys())
        sessions: dict[str, tuple[bool, bool]] = {}
        previews: dict[str, tuple[int, str]] = {}
        con = self._ro_conn("session.db")
        try:
            for u, summary, lts, ltype, lsub, lsender, ldisp in con.execute(
                "select username, summary, last_timestamp, last_msg_type, last_msg_sub_type, last_msg_sender, last_sender_display_name from SessionTable"
            ):
                u = _b2s(u)
                if _skip_user(u):
                    continue
                md5_map.setdefault("Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest(), u)
                is_group = u.endswith("@chatroom")
                flag, notify = flags.get(u, (0, 1))
                folded = bool(flag & 0x10000000)
                muted = folded or (bool(flag & 0x200) if not is_group else notify == 0)
                sessions[u] = (is_group, muted)

                s_txt = _b2s(summary)
                s_txt = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]+", " ", s_txt)
                s_txt = re.sub(r"\s+", " ", s_txt).strip()
                if not s_txt or s_txt.startswith("<"):
                    lt = int(ltype or 0) & 0xFFFFFFFF
                    ls = int(lsub or 0)
                    if lt == 49 and ls == 19:
                        s_txt = "[聊天记录]"
                    elif lt == 49 and ls == 6:
                        s_txt = "[文件]"
                    elif lt == 49 and ls == 51:
                        s_txt = "[视频号]"
                    else:
                        s_txt = MSG_TYPES.get(lt, "")
                if s_txt:
                    if is_group:
                        who = _b2s(ldisp)
                        if not who:
                            snd = _b2s(lsender)
                            if snd == self._self_id:
                                self_info = contacts.get(self._self_id)
                                who = self_info[0] if (self_info and self_info[0]) else "我"
                            elif snd and snd in contacts:
                                who = contacts[snd][0]
                        who = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]+", " ", who).strip()
                        if who:
                            s_txt = f"{who}: {s_txt}"
                    if len(s_txt) > 120:
                        s_txt = s_txt[:119] + "…"
                    if len(s_txt.encode("utf-16-le", errors="surrogatepass")) <= 1000:
                        previews[u] = (int(lts or 0), s_txt)
        finally:
            con.close()

        new_users = set(sessions.keys()) - old_users
        self._session_rows = sessions
        self._session_previews = previews
        self._md5_to_user = md5_map
        self._session_db_sig = sig
        return True, new_users

    def _load_contacts_sessions_locked(self) -> tuple[bool, bool, set[str]]:
        c_chg = self._load_contacts_if_changed_locked()
        s_chg, new_users = self._load_sessions_if_changed_locked(c_chg)
        return c_chg, s_chg, new_users

    def _msg_id_assigner(self, chat_hash8: str):
        seen: set[str] = set()

        def make(svrid: int, ltype: int, ctime: int, lid: int) -> str:
            if svrid:
                base = f"{chat_hash8}:s:{svrid}"
                if base not in seen:
                    seen.add(base)
                    return base
                alt = f"{chat_hash8}:s:{svrid}:t{ltype & 0xFFFFFFFF}"
                if alt not in seen:
                    seen.add(alt)
                    return alt
                alt2 = f"{chat_hash8}:s:{svrid}:l{lid}"
                seen.add(alt2)
                return alt2
            alt = f"{chat_hash8}:l:{ctime}:{lid}"
            seen.add(alt)
            return alt

        return make

    def _table_has_status_col(self, con: sqlite3.Connection, tbl: str) -> bool:
        return any(r[1] == "status" for r in con.execute(f"pragma table_info({tbl})"))

    def _is_valid_self_anchor(self, base: int, svrid_i: int, status_val: int | None) -> bool:
        # Keep in sync with the SQL anchor predicate in _msg_table_fingerprint.
        if base in (10000, 10002) or svrid_i == 0:
            return False
        if status_val is not None and status_val == 5:
            return False
        return True

    def _msg_table_fingerprint(
        self,
        con: sqlite3.Connection,
        tbl: str,
        self_rids: tuple[int, ...],
        *,
        is_filehelper: bool,
    ) -> tuple[int, int | None, int | None, int | None, int, int | None, int | None]:
        eff_rids = () if is_filehelper else self_rids
        if not eff_rids:
            row = con.execute(
                f"select count(*), max(local_id), max(sort_seq), max(create_time) from {tbl}"
            ).fetchone()
            if row is None:
                return (0, None, None, None, 0, None, None)
            return (int(row[0] or 0), row[1], row[2], row[3], 0, None, None)
        has_status = self._table_has_status_col(con, tbl)
        if len(eff_rids) == 1:
            self_cond = "real_sender_id = ?"
            params: tuple[int, ...] = (eff_rids[0],)
        else:
            ph = ",".join("?" for _ in eff_rids)
            self_cond = f"real_sender_id in ({ph})"
            params = eff_rids
        status_cond = " and (status is null or status != 5)" if has_status else ""
        anchor_cond = (
            f"{self_cond}"
            f" and coalesce(server_id, 0) != 0"
            f"{status_cond}"
            f" and (coalesce(local_type, 0) & 4294967295) not in (10000, 10002)"
        )
        row = con.execute(
            f"select count(*), max(local_id), max(sort_seq), max(create_time), "
            f"coalesce(sum(case when {self_cond} then 1 else 0 end), 0), "
            f"max(case when {anchor_cond} and coalesce(sort_seq, 0) between 0 and {_SAFE_MAX} then coalesce(sort_seq, 0) end), "
            f"max(case when {anchor_cond} and coalesce(create_time, 0) between 1 and {_MAX_EPOCH_SEC} then coalesce(create_time, 0) end) "
            f"from {tbl}",
            params * 3,
        ).fetchone()
        if row is None:
            return (0, None, None, None, 0, None, None)
        return (int(row[0] or 0), row[1], row[2], row[3], int(row[4] or 0), row[5], row[6])

    def _session_disk_sig(
        self,
        s_key: SessionKey,
        session: Session,
        inv_ok: bool,
        owner: str,
        sns_user_sig_map: Mapping[str, str],
    ) -> str:
        is_group, username = s_key
        tbl = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
        is_filehelper = username == "filehelper"
        tbl_fps: list[tuple[str, str, int, int | None, int | None]] = []
        max_self_seq: int | None = None
        max_self_ts: int | None = None
        for rel in self._msg_rels:
            name = os.path.basename(rel)
            p = self._plain_dir / name
            if not p.exists():
                continue
            con = self._ro_conn(name)
            try:
                has_tbl = con.execute(
                    "select 1 from sqlite_master where type='table' and name=?", (tbl,)
                ).fetchone()
                if not has_tbl:
                    continue
                self_rids = (
                    ()
                    if is_filehelper
                    else tuple(
                        rid for rid, u in con.execute("select rowid, user_name from Name2Id") if _b2s(u) == owner
                    )
                )
                cnt, max_lid, max_seq, _max_ct, _self_cnt, t_self_seq, t_self_ts = self._msg_table_fingerprint(
                    con, tbl, self_rids, is_filehelper=is_filehelper
                )
                tbl_fps.append((name, tbl, cnt, max_lid, max_seq))
                if t_self_seq is not None and (max_self_seq is None or t_self_seq > max_self_seq):
                    max_self_seq = t_self_seq
                if t_self_ts is not None and (max_self_ts is None or t_self_ts > max_self_ts):
                    max_self_ts = t_self_ts
            finally:
                con.close()
        sns_sig = "" if is_group else sns_user_sig_map.get(username, "")
        return self._session_sig(s_key, session, inv_ok, owner, tbl_fps, sns_sig, max_self_seq, max_self_ts)

    def _scan_msg_table_state(
        self,
        con: sqlite3.Connection,
        name_map: dict[int, str],
        tbl: str,
        user: str,
        owner: str,
        active_since_sec: int,
        voice_cutoff: int,
        *,
        include_voices: bool,
    ) -> tuple[
        tuple[int, int | None, int | None, int | None, int, int | None, int | None],
        int | None,
        tuple[tuple[int, int | None], ...],
        int | None,
        int | None,
        list[tuple[str, int, int, int]],
    ]:
        cnt = 0
        max_lid: int | None = None
        max_seq: int | None = None
        max_ct_raw: int | None = None
        self_cnt = 0
        max_ct: int | None = None
        max_self_seq: int | None = None
        max_self_ts: int | None = None
        tail: list[tuple[int, int | None]] = []
        recent_voices: list[tuple[str, int, int, int]] = []
        is_filehelper = user == "filehelper"
        has_status = self._table_has_status_col(con, tbl)
        status_expr = "status" if has_status else "NULL"
        cursor = con.execute(
            f"select local_id, sort_seq, real_sender_id, create_time, local_type, server_id, {status_expr} from {tbl}"
        )
        for lid, seq, sid, ctime, ltype, svrid, status in cursor:
            cnt += 1
            if lid is not None and (max_lid is None or lid > max_lid):
                max_lid = lid
            if seq is not None and (max_seq is None or seq > max_seq):
                max_seq = seq
            if ctime is not None and (max_ct_raw is None or ctime > max_ct_raw):
                max_ct_raw = ctime
            is_self = name_map.get(sid, "") == owner
            if is_self and is_filehelper:
                continue
            ct_i = int(ctime or 0)
            eff_ct = _eff_epoch_sec(ct_i)
            base = int(ltype or 0) & 0xFFFFFFFF
            svrid_i = int(svrid or 0)
            seq_i = int(seq or 0)
            if max_ct is None or eff_ct > max_ct:
                max_ct = eff_ct
            if is_self:
                self_cnt += 1
                status_i = int(status) if status is not None else None
                if self._is_valid_self_anchor(base, svrid_i, status_i):
                    if 0 <= seq_i <= _SAFE_MAX and (max_self_seq is None or seq_i > max_self_seq):
                        max_self_seq = seq_i
                    if eff_ct > 0 and (max_self_ts is None or eff_ct > max_self_ts):
                        max_self_ts = eff_ct
            elif eff_ct >= active_since_sec:
                tail.append((eff_ct, seq_i if 0 <= seq_i <= _SAFE_MAX else None))
            if include_voices and base == 34 and ct_i >= voice_cutoff:
                recent_voices.append((user, svrid_i, int(lid or 0), ct_i))
        return (
            (cnt, max_lid, max_seq, max_ct_raw, self_cnt, max_self_seq, max_self_ts),
            max_ct,
            tuple(tail),
            max_self_seq,
            max_self_ts,
            recent_voices,
        )

    def _refresh_msg_shards_locked(
        self,
        active_since_sec: int,
        *,
        force_full: bool,
        new_users: set[str],
    ) -> set[str]:
        owner = self._self_id
        session_rows = self._session_rows
        md5_to_user = self._md5_to_user
        dirty_users: set[str] = set()
        recent_voices: list[tuple[str, int, int, int]] = []
        voice_cutoff = int(time.time()) - 86400
        new_user_tbls = {"Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest(): u for u in new_users}

        if force_full:
            self._tbl_fingerprints.clear()
            self._tbl_state.clear()
            self._user_tbls.clear()
            self._shard_file_sigs.clear()

        for rel in self._msg_rels:
            shard_name = os.path.basename(rel)
            p = self._plain_dir / shard_name
            if not p.exists():
                continue
            sig = _file_sig(p)
            shard_changed = force_full or (sig != self._shard_file_sigs.get(rel))
            if not shard_changed and not new_user_tbls:
                continue

            con = self._ro_conn(shard_name)
            try:
                if not shard_changed:
                    # Frozen shard: only check newly added sessions, if any table matches.
                    cand_tbls = list(new_user_tbls.keys())
                    ph = ",".join("?" for _ in cand_tbls)
                    found_tbls = [
                        r[0]
                        for r in con.execute(
                            f"select name from sqlite_master where type='table' and name in ({ph})",
                            cand_tbls,
                        )
                    ]
                    if not found_tbls:
                        continue
                    name_map = {rid: _b2s(u) for rid, u in con.execute("select rowid, user_name from Name2Id")}
                    for tbl in found_tbls:
                        user = new_user_tbls[tbl]
                        if user not in session_rows:
                            continue
                        fp, max_ct, tail, max_s_seq, max_s_ts, _voices = self._scan_msg_table_state(
                            con, name_map, tbl, user, owner, active_since_sec, voice_cutoff, include_voices=False,
                        )
                        key = (shard_name, tbl)
                        self._tbl_fingerprints[key] = fp
                        self._tbl_state[key] = (user, max_ct, tail, max_s_seq, max_s_ts)
                        self._user_tbls.setdefault(user, set()).add(key)
                        dirty_users.add(user)
                    continue

                tbls = [r[0] for r in con.execute("select name from sqlite_master where type='table' and name like 'Msg_%'")]
                tbl_set = set(tbls)
                if not force_full:
                    # Handle dropped tables
                    dropped = [k for k in self._tbl_fingerprints if k[0] == shard_name and k[1] not in tbl_set]
                    for dk in dropped:
                        prev = self._tbl_state.pop(dk, None)
                        self._tbl_fingerprints.pop(dk, None)
                        if prev is not None:
                            u = prev[0]
                            s = self._user_tbls.get(u)
                            if s is not None:
                                s.discard(dk)
                                if not s:
                                    del self._user_tbls[u]
                            dirty_users.add(u)

                name_map: dict[int, str] | None = None
                self_rids: tuple[int, ...] = ()
                for tbl in tbls:
                    user = md5_to_user.get(tbl)
                    if not user or user not in session_rows:
                        continue
                    key = (shard_name, tbl)
                    if name_map is None:
                        name_map = {rid: _b2s(u) for rid, u in con.execute("select rowid, user_name from Name2Id")}
                        self_rids = tuple(rid for rid, u in name_map.items() if u == owner)
                    if not force_full:
                        cur_fp = self._msg_table_fingerprint(
                            con, tbl, self_rids, is_filehelper=(user == "filehelper")
                        )
                        if self._tbl_fingerprints.get(key) == cur_fp:
                            continue
                    fp, max_ct, tail, max_s_seq, max_s_ts, voices = self._scan_msg_table_state(
                        con,
                        name_map,
                        tbl,
                        user,
                        owner,
                        active_since_sec,
                        voice_cutoff,
                        include_voices=not force_full,
                    )
                    if voices:
                        recent_voices.extend(voices)
                    if force_full and max_ct is not None and max_ct >= voice_cutoff:
                        for v_lid, v_svrid, v_ct in con.execute(
                            f"select local_id, server_id, create_time from {tbl} "
                            f"where create_time >= ? and (local_type & 4294967295) = 34",
                            (voice_cutoff,),
                        ):
                            recent_voices.append((user, int(v_svrid or 0), int(v_lid or 0), int(v_ct or 0)))
                    self._tbl_fingerprints[key] = fp
                    self._tbl_state[key] = (user, max_ct, tail, max_s_seq, max_s_ts)
                    self._user_tbls.setdefault(user, set()).add(key)
                    dirty_users.add(user)
            finally:
                con.close()
            self._shard_file_sigs[rel] = sig

        if recent_voices:
            self._queue_missing_voices(recent_voices)
        return dirty_users

    def _compute_sns_user_sig(
        self,
        u: str,
        posts_by_user: dict[str, list[int]],
        tl_cache: dict[int, tuple],
        inter_sig_rows: dict[str, list[tuple]],
        self_like_sig_rows: dict[str, list[tuple]],
        self_comment_sig_rows: dict[str, list[tuple]],
    ) -> str:
        h = hashlib.blake2b(digest_size=12)
        h.update(u.encode("utf-8"))
        for tid_i in sorted(posts_by_user.get(u, ())):
            entry = tl_cache.get(tid_i)
            h.update(f"|p:{tid_i}:".encode("ascii"))
            if entry is not None:
                h.update(entry[0])
        for row in sorted(inter_sig_rows.get(u, ())):
            h.update(f"|i:{row!r}".encode("utf-8"))
        for row in sorted(self_like_sig_rows.get(u, ())):
            h.update(f"|sl:{row!r}".encode("utf-8"))
        for row in sorted(self_comment_sig_rows.get(u, ())):
            h.update(f"|sc:{row!r}".encode("utf-8"))
        return h.hexdigest()

    def _load_sns_if_changed_locked(self, *, force_rebuild_tails: bool = False, active_since_sec: int | None = None) -> set[str]:
        p = self._plain_dir / "sns.db"
        if not p.exists():
            if self._sns_sig is None and not self._sns_user_sig:
                return set()
            dirty = set(self._sns_user_sig.keys())
            self._sns_tl_cache.clear()
            self._sns_posts_by_user = {}
            self._sns_inter_by_peer = {}
            self._sns_inter_latest_by_peer = {}
            self._sns_self_likes_by_peer = {}
            self._sns_self_like_latest_by_peer = {}
            self._sns_self_comments_by_peer = {}
            self._sns_self_comment_latest_by_peer = {}
            self._sns_latest_by_peer = {}
            self._sns_tails_by_peer = {}
            self._sns_user_sig = {}
            self._sns_sig = None
            return dirty
        sig = _file_sig(p)
        if sig == self._sns_sig and not force_rebuild_tails:
            return set()
        if sig == self._sns_sig and force_rebuild_tails:
            # Only rebuild sns tails window from sns.db SnsMessage_tmp3 (fast: ~10ms).
            pass

        tl_cache = self._sns_tl_cache
        seen_tids: set[int] = set()
        posts_by_user: dict[str, list[int]] = {}
        self_likes_by_peer: dict[str, list[int]] = {}
        self_like_latest_by_peer: dict[str, tuple[int, int, int]] = {}
        self_like_sig_rows: dict[str, list[tuple]] = {}
        self_comments_by_peer: dict[str, list[tuple[int, str]]] = {}
        self_comment_latest_by_peer: dict[str, tuple[int, int, str, bool, bool, str]] = {}
        self_comment_sig_rows: dict[str, list[tuple]] = {}
        feed_owners: dict[int, str] = {}
        inters_by_peer: dict[str, list[int]] = {}
        inter_latest_by_peer: dict[str, tuple[int, int, int, bool, int, bool, str]] = {}
        inter_sig_rows: dict[str, list[tuple]] = {}
        latest_by_peer: dict[str, int] = {}
        tails_by_peer: dict[str, list[tuple[int, int | None]]] = {}
        win_sec = active_since_sec if active_since_sec is not None else self._active_since_sec
        self_id = self._self_id

        con = self._ro_conn("sns.db")
        con.text_factory = bytes
        try:
            for tid, u_raw, x_raw in con.execute("select tid, user_name, content from SnsTimeLine"):
                tid_i = int(tid)
                seen_tids.add(tid_i)
                ub = u_raw if isinstance(u_raw, (bytes, bytearray)) else (str(u_raw or "").encode("utf-8"))
                xb = x_raw if isinstance(x_raw, (bytes, bytearray)) else (str(x_raw or "").encode("utf-8"))
                digest = hashlib.blake2b(ub + b"\0" + xb, digest_size=12).digest()
                cached_row = tl_cache.get(tid_i)
                if cached_row is not None and cached_row[0] == digest:
                    author, post_ct, like_ct, parsed_comments, _summary = cached_row[1:]
                else:
                    xs = _b2s(xb)
                    author = _b2s(ub) or _xml_tag(xs, "username")
                    if not author:
                        tl_cache.pop(tid_i, None)
                        continue
                    parsed_comments = tuple(
                        (cid_key, peer, c_ct, c_txt, is_reply)
                        for cid_key, peer, c_ct, c_txt, is_reply, _ref_u in _parse_self_comments(xs, author, self_id)
                    )
                    post_ct = None
                    like_ct = None
                    if author != self_id and not _skip_user(author):
                        mc = re.search(r"<createTime>(\d+)</createTime>", xs)
                        if mc:
                            post_ct = int(mc.group(1))
                            like_ct = _parse_self_like(xs, self_id)
                    tl_cache[tid_i] = (digest, author, post_ct, like_ct, parsed_comments, None)

                feed_owners[tid_i] = author
                for cid_key, peer, c_ct, c_txt, is_reply in parsed_comments:
                    self_comments_by_peer.setdefault(peer, []).append((tid_i, cid_key))
                    self_comment_sig_rows.setdefault(peer, []).append((tid_i, cid_key, c_ct, is_reply, c_txt))
                    eff_ct = _eff_epoch_sec(c_ct)
                    prev_l = latest_by_peer.get(peer)
                    if prev_l is None or eff_ct > prev_l:
                        latest_by_peer[peer] = eff_ct
                    prev_sc = self_comment_latest_by_peer.get(peer)
                    if prev_sc is None or (_self_comment_order(c_ct, cid_key), tid_i) > (
                        _self_comment_order(prev_sc[0], prev_sc[2]),
                        prev_sc[1],
                    ):
                        self_comment_latest_by_peer[peer] = (c_ct, tid_i, cid_key, author == self_id, is_reply, c_txt)
                if post_ct is not None:
                    posts_by_user.setdefault(author, []).append(tid_i)
                    if like_ct is not None:
                        self_likes_by_peer.setdefault(author, []).append(tid_i)
                        self_like_sig_rows.setdefault(author, []).append((tid_i, like_ct))
                        eff_ct = _eff_epoch_sec(like_ct)
                        prev_l = latest_by_peer.get(author)
                        if prev_l is None or eff_ct > prev_l:
                            latest_by_peer[author] = eff_ct
                        prev_sl = self_like_latest_by_peer.get(author)
                        if prev_sl is None or (like_ct, tid_i) > (prev_sl[0], prev_sl[1]):
                            self_like_latest_by_peer[author] = (like_ct, tid_i, tid_i)

            if len(tl_cache) > len(seen_tids):
                for dead_tid in [k for k in tl_cache if k not in seen_tids]:
                    del tl_cache[dead_tid]

            def feed_key(fid: int) -> int | None:
                low = fid & 0x7FFFFFFFFFFFFFFF
                for k in (fid, low, low - (1 << 63)):
                    if k in feed_owners:
                        return k
                return None

            def feed_summary(fk: int) -> str:
                entry = tl_cache.get(fk)
                if entry is None:
                    return ""
                if entry[5] is not None:
                    return entry[5]
                row = con.execute("select content from SnsTimeLine where tid=?", (fk,)).fetchone()
                summ = _sns_summary(_b2s(row[0])) if row else ""
                tl_cache[fk] = (*entry[:5], summ)
                return summ

            for lid, ct, typ, fid, fr, ref, dele, cflag, content in con.execute(
                "select local_id, create_time, type, feed_id, from_username, serialized_ref_buf, del_status, comment_flag, content from SnsMessage_tmp3"
            ):
                if typ not in (1, 2) or (dele or 0) != 0:
                    continue
                peer = _b2s(fr)
                if not peer or peer == self_id or _skip_user(peer):
                    continue
                fk = feed_key(int(fid or 0))
                fo = feed_owners[fk] if fk is not None else ""
                mine_post = (fo == self_id) or (not fo and bool(int(cflag or 0) & 0x20000))
                reply_me = typ == 2 and _pb_str(ref, 1) == self_id
                if not (mine_post or reply_me):
                    continue
                lid_i = int(lid)
                ct_i = int(ct or 0)
                eff_ct = _eff_epoch_sec(ct_i)
                content_txt = _b2s(content)
                inters_by_peer.setdefault(peer, []).append(lid_i)
                inter_sig_rows.setdefault(peer, []).append((lid_i, ct_i, int(typ), bool(reply_me), fk or 0, bool(mine_post), content_txt))
                prev_l = latest_by_peer.get(peer)
                if prev_l is None or eff_ct > prev_l:
                    latest_by_peer[peer] = eff_ct
                if win_sec is not None and eff_ct >= win_sec:
                    safe_pos = lid_i if 0 <= lid_i <= _SAFE_MAX else None
                    tails_by_peer.setdefault(peer, []).append((eff_ct, safe_pos))
                prev = inter_latest_by_peer.get(peer)
                if prev is None or (ct_i, lid_i) > (prev[0], prev[1]):
                    inter_latest_by_peer[peer] = (
                        ct_i,
                        lid_i,
                        int(typ),
                        bool(reply_me),
                        fk if fk is not None else 0,
                        bool(mine_post),
                        content_txt,
                    )

            inter_latest_resolved: dict[str, tuple[int, int, int, bool, str, str, bool, str]] = {}
            for peer, (ct_i, lid_i, typ_i, reply_me, fk, mine_post, content_txt) in inter_latest_by_peer.items():
                if fk and fk in feed_owners:
                    fo = feed_owners[fk]
                    fs = feed_summary(fk)
                else:
                    fo = ""
                    fs = ""
                inter_latest_resolved[peer] = (ct_i, lid_i, typ_i, reply_me, fo, fs, mine_post, content_txt)

            self_like_latest_resolved: dict[str, tuple[int, int, str]] = {}
            for peer, (like_ct, tid_i, fk) in self_like_latest_by_peer.items():
                self_like_latest_resolved[peer] = (like_ct, tid_i, feed_summary(fk) if fk in feed_owners else "")

            self_comment_latest_resolved: dict[str, tuple[int, int, str, bool, bool, str, str]] = {}
            for peer, (c_ct, tid_i, cid_key, is_own_post, is_reply, c_txt) in self_comment_latest_by_peer.items():
                self_comment_latest_resolved[peer] = (
                    c_ct,
                    tid_i,
                    cid_key,
                    is_own_post,
                    is_reply,
                    c_txt,
                    feed_summary(tid_i) if tid_i in feed_owners else "",
                )
        finally:
            con.close()

        all_sns_users = set(posts_by_user) | set(inters_by_peer) | set(self_likes_by_peer) | set(self_comments_by_peer)
        old_sigs = self._sns_user_sig
        new_sigs = {
            u: self._compute_sns_user_sig(u, posts_by_user, tl_cache, inter_sig_rows, self_like_sig_rows, self_comment_sig_rows)
            for u in all_sns_users
        }
        dirty_sns = {u for u in (all_sns_users | set(old_sigs)) if old_sigs.get(u) != new_sigs.get(u)}
        if force_rebuild_tails:
            dirty_sns |= all_sns_users

        self._sns_posts_by_user = posts_by_user
        self._sns_inter_by_peer = inters_by_peer
        self._sns_inter_latest_by_peer = inter_latest_resolved
        self._sns_self_likes_by_peer = self_likes_by_peer
        self._sns_self_like_latest_by_peer = self_like_latest_resolved
        self._sns_self_comments_by_peer = self_comments_by_peer
        self._sns_self_comment_latest_by_peer = self_comment_latest_resolved
        self._sns_latest_by_peer = latest_by_peer
        self._sns_tails_by_peer = {u: tuple(v) for u, v in tails_by_peer.items()}
        self._sns_user_sig = new_sigs
        self._sns_sig = sig
        return dirty_sns

    def _format_inter_preview_locked(self, u: str) -> tuple[int, str] | None:
        item = self._sns_inter_latest_by_peer.get(u)
        if not item:
            return None
        ct_i, _lid_i, typ_i, reply_me, fo, fs, mine_post, content_txt = item
        if fo:
            target_label = "你" if fo == self._self_id else _clean_label(self._contacts.get(fo, (fo, None))[0], fo, 40)
            flabel = f"{target_label}的「{fs}」"
        else:
            flabel = "你的动态" if mine_post else "一条动态"
        if typ_i == 1:
            body = f"[朋友圈] 赞了{flabel}"
        else:
            c_txt = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]+", " ", content_txt)
            c_txt = re.sub(r"\s+", " ", c_txt).strip()
            if reply_me:
                body = f"[朋友圈] 回复你：{c_txt} · {flabel}" if c_txt else f"[朋友圈] 回复你 · {flabel}"
            else:
                body = f"[朋友圈] 评论：{c_txt} · {flabel}" if c_txt else f"[朋友圈] 评论了{flabel}"
        s_txt = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]+", " ", body)
        s_txt = re.sub(r"\s+", " ", s_txt).strip()
        if not s_txt:
            return None
        if len(s_txt) > 120:
            s_txt = s_txt[:119] + "…"
        if len(s_txt.encode("utf-16-le", errors="surrogatepass")) > 1000:
            s_txt = s_txt.encode("utf-16-le", "replace")[:1000].decode("utf-16-le", "ignore").strip()
        return (ct_i, s_txt) if s_txt else None

    def _format_self_like_preview_locked(self, u: str) -> tuple[int, str] | None:
        item = self._sns_self_like_latest_by_peer.get(u)
        if not item:
            return None
        ct_i, _tid_i, fs = item
        body = f"[朋友圈] 你赞了「{fs}」" if fs else "[朋友圈] 你赞了TA的动态"
        s_txt = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]+", " ", body)
        s_txt = re.sub(r"\s+", " ", s_txt).strip()
        if not s_txt:
            return None
        if len(s_txt) > 120:
            s_txt = s_txt[:119] + "…"
        if len(s_txt.encode("utf-16-le", errors="surrogatepass")) > 1000:
            s_txt = s_txt.encode("utf-16-le", "replace")[:1000].decode("utf-16-le", "ignore").strip()
        return (ct_i, s_txt) if s_txt else None

    def _format_self_comment_preview_locked(self, u: str) -> tuple[int, str] | None:
        item = self._sns_self_comment_latest_by_peer.get(u)
        if not item:
            return None
        ct_i, _tid_i, _cid_key, is_own_post, is_reply, content_txt, fs = item
        flabel = (f"你的「{fs}」" if fs else "你的动态") if is_own_post else (f"「{fs}」" if fs else "TA的动态")
        c_txt = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]+", " ", content_txt)
        c_txt = re.sub(r"\s+", " ", c_txt).strip()
        if is_reply:
            body = f"[朋友圈] 你回复：{c_txt} · {flabel}" if c_txt else f"[朋友圈] 你回复 · {flabel}"
        else:
            body = f"[朋友圈] 你评论：{c_txt} · {flabel}" if c_txt else f"[朋友圈] 你评论了{flabel}"
        s_txt = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]+", " ", body)
        s_txt = re.sub(r"\s+", " ", s_txt).strip()
        if not s_txt:
            return None
        if len(s_txt) > 120:
            s_txt = s_txt[:119] + "…"
        if len(s_txt.encode("utf-16-le", errors="surrogatepass")) > 1000:
            s_txt = s_txt.encode("utf-16-le", "replace")[:1000].decode("utf-16-le", "ignore").strip()
        return (ct_i, s_txt) if s_txt else None

    def _pick_preview_locked(self, u: str, is_group: bool) -> str | None:
        chat_prev = self._session_previews.get(u)
        if is_group:
            return chat_prev[1] if chat_prev else None
        best = chat_prev
        for cand in (
            self._format_inter_preview_locked(u),
            self._format_self_like_preview_locked(u),
            self._format_self_comment_preview_locked(u),
        ):
            if cand and (best is None or cand[0] > best[0]):
                best = cand
        return best[1] if best else None

    def _build_sessions_locked(self) -> tuple[dict[SessionKey, Session], dict[str, SessionKey]]:
        sessions: dict[SessionKey, Session] = {}
        user_to_tid: dict[str, str] = {}
        for u, (is_group, muted) in self._session_rows.items():
            title, avatar = self._contacts.get(u, (_clean_label(u, u), None))
            key = (is_group, u)
            sessions[key] = Session(id=u, title=title, is_group=is_group, muted=muted, avatar_url=avatar, preview=self._pick_preview_locked(u, is_group))
        for u in (
            *self._sns_posts_by_user.keys(),
            *self._sns_inter_by_peer.keys(),
            *self._sns_self_likes_by_peer.keys(),
            *self._sns_self_comments_by_peer.keys(),
        ):
            key = (False, u)
            if key not in sessions:
                title, avatar = self._contacts.get(u, (_clean_label(u, u), None))
                sessions[key] = Session(id=u, title=title, is_group=False, muted=False, avatar_url=avatar, preview=self._pick_preview_locked(u, False))
        tid_map: dict[str, SessionKey] = {}
        for key in sessions:
            tid = wx_timeline_id(self._account_key, key)
            if tid in tid_map:
                raise RuntimeError("timeline_id collision")
            tid_map[tid] = key
            user_to_tid[key[1]] = tid
        self._sessions = sessions
        self._tid_map = tid_map
        self._user_to_tid = user_to_tid
        return sessions, tid_map

    def _session_sig(
        self,
        s_key: SessionKey,
        session: Session,
        inv_ok: bool,
        owner: str,
        tbl_fps: Iterable[tuple[str, str, int, int | None, int | None]],
        sns_sig: str,
        max_self_seq: int | None = None,
        max_self_ts: int | None = None,
    ) -> str:
        payload = (
            owner,
            inv_ok,
            s_key,
            session.title,
            session.muted,
            session.avatar_url or "",
            session.preview or "",
            sorted(tbl_fps),
            sns_sig,
            max_self_seq,
            max_self_ts,
        )
        return "xs-" + hashlib.blake2b(repr(payload).encode("utf-8"), digest_size=12).hexdigest()

    def _build_session_state_locked(
        self,
        s_key: SessionKey,
        session: Session,
        tid: str,
        inv_ok: bool,
        owner: str,
    ) -> SessionState:
        is_group, u = s_key
        tbl_fps: list[tuple[str, str, int, int | None, int | None]] = []
        latest_sec: int | None = None
        max_self_seq: int | None = None
        max_self_ts: int | None = None
        msg_tail: list[tuple[datetime | None, int | None]] = []
        for tk in self._user_tbls.get(u, ()):
            fp = self._tbl_fingerprints.get(tk)
            st = self._tbl_state.get(tk)
            if fp is not None:
                tbl_fps.append((tk[0], tk[1], fp[0], fp[1], fp[2]))
            if st is not None:
                _u, t_max, t_tail, t_self_seq, t_self_ts = st
                if t_max is not None and (latest_sec is None or t_max > latest_sec):
                    latest_sec = t_max
                if t_self_seq is not None and (max_self_seq is None or t_self_seq > max_self_seq):
                    max_self_seq = t_self_seq
                if t_self_ts is not None and (max_self_ts is None or t_self_ts > max_self_ts):
                    max_self_ts = t_self_ts
                for eff_ct, pos in t_tail:
                    msg_tail.append((_safe_epoch_dt(eff_ct), pos))
        tails: dict[tuple[str, str], tuple[str, tuple[tuple[datetime | None, int | None], ...]]] = {}
        if msg_tail:
            tails[("message", "msg")] = (_stream_key(tid, "message", "msg"), tuple(msg_tail))
        sns_sig = ""
        if not is_group:
            sns_sig = self._sns_user_sig.get(u, "")
            s_max = self._sns_latest_by_peer.get(u)
            if s_max is not None and (latest_sec is None or s_max > latest_sec):
                latest_sec = s_max
            s_tail = self._sns_tails_by_peer.get(u)
            if s_tail:
                tails[("interaction", "sns")] = (
                    _stream_key(tid, "interaction", "sns"),
                    tuple((_safe_epoch_dt(eff_ct), pos) for eff_ct, pos in s_tail),
                )
        sig = self._session_sig(s_key, session, inv_ok, owner, tbl_fps, sns_sig, max_self_seq, max_self_ts)
        latest_dt = _safe_epoch_dt(latest_sec) if latest_sec is not None else None
        self_ts_dt = _safe_epoch_dt(max_self_ts) if max_self_ts is not None else None
        return SessionState(
            session=session,
            timeline_id=tid,
            latest=latest_dt,
            tails=tails,
            sig=sig,
            max_self_seq=max_self_seq,
            max_self_ts=self_ts_dt,
        )

    def _ensure_loaded_locked(self) -> None:
        if (
            self._contact_sig is None
            or self._session_db_sig is None
            or not (self._plain_dir / "session.db").exists()
            or not (self._plain_dir / "contact.db").exists()
        ):
            self._sync_locked()
            c_chg, s_chg, _new_users = self._load_contacts_sessions_locked()
            sns_dirty = self._load_sns_if_changed_locked()
            if c_chg or s_chg or sns_dirty or not self._sessions:
                self._build_sessions_locked()

    def _refresh_catalog_locked(
        self,
        account_key: str,
        active_since: datetime | None,
        *,
        force_expand: bool = False,
    ) -> tuple[CatalogState | None, tuple[str, ...] | None, str]:
        if account_key != self._account_key:
            raise BridgeError("denied")
        rev = self._sync_locked()
        c_chg, s_chg, new_users = self._load_contacts_sessions_locked()
        if active_since is None:
            sns_dirty = self._load_sns_if_changed_locked()
            if c_chg or s_chg or sns_dirty or not self._sessions:
                self._build_sessions_locked()
            return None, None, rev

        since_utc = active_since.astimezone(timezone.utc) if active_since.utcoffset() is not None else active_since.replace(tzinfo=timezone.utc)
        req_sec = math.floor(since_utc.timestamp())
        old_cat = self._catalog
        need_full = (
            force_expand
            or old_cat is None
            or self._active_since_sec is None
            or req_sec < self._active_since_sec
            or (self._sessions and not self._tbl_fingerprints and self._msg_rels)
        )
        if need_full:
            self._active_since_sec = req_sec
            active_since_dt = since_utc
        else:
            assert old_cat is not None
            active_since_dt = old_cat.active_since

        sns_dirty = self._load_sns_if_changed_locked(force_rebuild_tails=need_full, active_since_sec=self._active_since_sec)
        msg_dirty = self._refresh_msg_shards_locked(self._active_since_sec, force_full=need_full, new_users=new_users)

        meta_changed = c_chg or s_chg or bool(sns_dirty) or need_full or not self._sessions
        if not meta_changed and not msg_dirty and old_cat is not None and old_cat.inventory_complete == self._inventory_ok and old_cat.owner_id == self._self_id:
            return old_cat, (), rev

        old_sessions_map = self._sessions
        if meta_changed:
            sessions, tid_map = self._build_sessions_locked()
        else:
            sessions, tid_map = self._sessions, self._tid_map

        inv_ok = self._inventory_ok
        owner = self._self_id
        if need_full or old_cat is None:
            new_cat_sessions = {
                tid: self._build_session_state_locked(s_key, sessions[s_key], tid, inv_ok, owner)
                for tid, s_key in tid_map.items()
            }
            new_cat = CatalogState(
                account_key=account_key,
                revision=rev,
                owner_id=owner,
                active_since=active_since_dt,
                inventory_complete=inv_ok,
                sessions=new_cat_sessions,
            )
            self._catalog = new_cat
            return new_cat, None, rev

        new_cat_sessions = dict(old_cat.sessions)
        diff: set[str] = set()
        # Removed timelines
        for tid in [t for t in new_cat_sessions if t not in tid_map]:
            del new_cat_sessions[tid]
            diff.add(tid)

        dirty_tids: set[str] = set()
        if meta_changed:
            for tid, s_key in tid_map.items():
                if tid not in new_cat_sessions or old_sessions_map.get(s_key) != sessions[s_key]:
                    dirty_tids.add(tid)
        for u in msg_dirty | sns_dirty:
            for is_g in (False, True):
                tid = wx_timeline_id(account_key, (is_g, u))
                if tid in tid_map:
                    dirty_tids.add(tid)

        for tid in dirty_tids:
            s_key = tid_map[tid]
            new_st = self._build_session_state_locked(s_key, sessions[s_key], tid, inv_ok, owner)
            if new_cat_sessions.get(tid) != new_st:
                new_cat_sessions[tid] = new_st
                diff.add(tid)

        if not diff and old_cat.inventory_complete == inv_ok and old_cat.owner_id == owner:
            return old_cat, (), rev

        new_cat = CatalogState(
            account_key=account_key,
            revision=rev,
            owner_id=owner,
            active_since=active_since_dt,
            inventory_complete=inv_ok,
            sessions=new_cat_sessions,
        )
        self._catalog = new_cat
        if old_cat.inventory_complete != inv_ok or old_cat.owner_id != owner or len(diff) > 100:
            return new_cat, None, rev
        return new_cat, tuple(sorted(diff)), rev

    def _load_voice_cache(self) -> dict[str, str]:
        if not self._voice_cache or not self._voice_cache.exists():
            return {}
        try:
            c = sqlite3.connect(f"file:{self._voice_cache}?mode=ro", uri=True, timeout=2)
            try:
                return dict(
                    c.execute("select cache_key, text from transcripts where text is not null and text != ''")
                )
            finally:
                c.close()
        except Exception:
            return {}

    def _load_voice_cache_keys(self, keys: set[str]) -> dict[str, str]:
        if not keys or not self._voice_cache or not self._voice_cache.exists():
            return {}
        out: dict[str, str] = {}
        try:
            c = sqlite3.connect(f"file:{self._voice_cache}?mode=ro", uri=True, timeout=2)
            try:
                kl = list(keys)
                for i in range(0, len(kl), 500):
                    chunk = kl[i : i + 500]
                    ph = ",".join("?" for _ in chunk)
                    for ck, txt in c.execute(
                        f"select cache_key, text from transcripts where cache_key in ({ph}) and text is not null and text != ''",
                        chunk,
                    ):
                        out[ck] = txt
            finally:
                c.close()
        except Exception:
            return {}
        return out

    def _voice_key(self, chat_id: str, svr_id: int, local_id: int, create_time: int) -> str:
        return f"{chat_id}:s:{svr_id}" if svr_id else f"{chat_id}:l:{create_time}:{local_id}"

    def _queue_missing_voices(self, items: list[tuple[str, int, int, int]]) -> None:
        if not items or not self._wxgf_python or not self._voice_py or not self._voice_py.exists() or not self._media_rel:
            return
        keys = {self._voice_key(u, s, l, c): (u, s, l, c) for u, s, l, c in items}
        cached = self._load_voice_cache_keys(set(keys))
        reqs = [
            {"id": k, "chatId": u, "svrId": s, "localId": l, "createTime": c}
            for k, (u, s, l, c) in keys.items()
            if k not in cached
        ]
        if reqs:
            self._enqueue_voices(reqs)

    def _enqueue_voices(self, reqs: list[dict]) -> None:
        if not reqs or not self._wxgf_python or not self._voice_py or not self._voice_py.exists() or not self._media_rel:
            return
        now = time.monotonic()
        added = False
        with self._asr_lock:
            if len(self._asr_cooldown) > 5000:
                self._asr_cooldown = {k: v for k, v in self._asr_cooldown.items() if v > now}
            for r in reqs:
                k = r["id"]
                if k in self._asr_pending or self._asr_cooldown.get(k, 0.0) > now:
                    continue
                if len(self._asr_pending) >= 128:
                    break
                self._asr_pending[k] = r
                added = True
            if added and (self._asr_thread is None or not self._asr_thread.is_alive()):
                self._asr_thread = threading.Thread(target=self._asr_worker, name="wx-voice-asr", daemon=True)
                self._asr_thread.start()
        if added:
            self._asr_wake.set()

    def _ensure_media_db(self) -> Path | None:
        if not self._media_rel:
            return None
        src = self._root / self._media_rel
        sig = _db_sig(src)
        if sig[1] < 0:
            return None
        dst = self._plain_dir / os.path.basename(self._media_rel)
        with self._media_lock:
            if self._media_dec_sig != sig or not dst.exists():
                if self._decrypt_one(self._media_rel):
                    self._media_dec_sig = sig
        return dst if dst.exists() else None

    def _ensure_head_image_db(self) -> Path | None:
        if not self._head_img_rel:
            return None
        src = self._root / self._head_img_rel
        sig = _db_sig(src)
        if sig[1] < 0:
            return None
        dst = self._plain_dir / os.path.basename(self._head_img_rel)
        with self._head_img_lock:
            if self._head_img_dec_sig != sig or not dst.exists():
                if self._decrypt_one(self._head_img_rel):
                    self._head_img_dec_sig = sig
        return dst if dst.exists() else None

    def _head_image_versions_map(self) -> dict[str, int]:
        dst = self._ensure_head_image_db()
        if dst is None:
            return {}
        with self._head_img_lock:
            sig = _file_sig(dst)
            if sig == self._head_img_index_sig:
                return dict(self._head_img_versions)
            versions: dict[str, int] = {}
            con = sqlite3.connect(f"file:{dst}?mode=ro", uri=True, timeout=5)
            try:
                for u, ut in con.execute(
                    "select username, update_time from head_image "
                    "where update_time > 0 and length(image_buffer) between 1 and ?",
                    (_AVATAR_MAX,),
                ):
                    u = _b2s(u)
                    if u and type(ut) is int and ut > 0:
                        versions[u] = ut
            finally:
                con.close()
            self._head_img_versions = versions
            self._head_img_index_sig = sig
            return dict(versions)

    def _local_avatar_versions_sync(self, account_key: str) -> dict[SessionKey, int]:
        if account_key != self._account_key:
            raise BridgeError("denied")
        with self._refresh_lock:
            self._ensure_loaded_locked()
            session_rows = self._session_rows
            contacts = self._contacts
        eligible = [
            (is_group, u)
            for u, (is_group, _muted) in session_rows.items()
            if (contacts.get(u) or ("", None))[1] is None
        ]
        if not eligible:
            return {}
        versions = self._head_image_versions_map()
        return {
            (is_group, u): ver
            for is_group, u in eligible
            if (ver := versions.get(u)) is not None
        }

    def _read_avatar_sync(self, account_key: str, session: SessionKey, avatar_version: int) -> tuple[str, bytes]:
        if account_key != self._account_key:
            raise BridgeError("denied")
        if (
            not isinstance(session, tuple)
            or len(session) != 2
            or type(session[0]) is not bool
            or not isinstance(session[1], str)
            or not session[1]
            or type(avatar_version) is not int
            or avatar_version <= 0
        ):
            raise BridgeError("not_found")
        is_group, username = session
        with self._refresh_lock:
            self._ensure_loaded_locked()
            session_rows = self._session_rows
        sess = session_rows.get(username)
        if sess is None or sess[0] != is_group:
            raise BridgeError("not_found")
            if (self._contacts.get(username) or ("", None))[1] is not None:
                raise BridgeError("not_found")
        dst = self._ensure_head_image_db()
        if dst is None:
            raise BridgeError("not_found")
        with self._head_img_lock:
            con = sqlite3.connect(f"file:{dst}?mode=ro", uri=True, timeout=5)
            try:
                row = con.execute(
                    "select update_time, image_buffer from head_image where username = ?",
                    (username,),
                ).fetchone()
            finally:
                con.close()
        if not row or type(row[0]) is not int or row[0] != avatar_version:
            raise BridgeError("not_found")
        buf = row[1]
        if not isinstance(buf, (bytes, bytearray, memoryview)):
            raise BridgeError("not_found")
        data = bytes(buf)
        if not (1 <= len(data) <= _AVATAR_MAX):
            raise BridgeError("unavailable")
        mime = _sniff_image(data)
        if mime not in _AVATAR_MIMES:
            raise BridgeError("unavailable")
        return mime, data

    def _asr_worker(self) -> None:
        while True:
            batch: list[dict] = []
            with self._asr_lock:
                while self._asr_pending and len(batch) < 8:
                    _, req = self._asr_pending.popitem(last=False)
                    batch.append(req)
            if not batch:
                self._asr_wake.wait(timeout=30.0)
                self._asr_wake.clear()
                continue
            done: set[str] = set()
            try:
                mp = self._ensure_media_db()
                if mp is None:
                    continue
                proc = subprocess.run(
                    [self._wxgf_python, str(self._voice_py)],
                    input=json.dumps({"items": batch, "mediaDb": str(mp), "refresh": False}),
                    text=True,
                    capture_output=True,
                    timeout=180,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout.strip().splitlines()[-1])
                    for k, v in (data.get("transcripts") or {}).items():
                        if isinstance(v, dict) and v.get("text"):
                            done.add(k)
            except Exception:
                pass
            now_m = time.monotonic()
            now_w = time.time()
            with self._asr_lock:
                for r in batch:
                    k = r["id"]
                    if k in done:
                        self._asr_cooldown.pop(k, None)
                        self._asr_retried.discard(k)
                    elif (now_w - int(r.get("createTime") or 0)) < 45 and k not in self._asr_retried:
                        self._asr_retried.add(k)
                        self._asr_cooldown[k] = now_m + 5.0
                    else:
                        self._asr_cooldown[k] = now_m + 600.0

    def _find_local_media_md5s_subset(
        self, username: str, svrs: set[int], lids: set[int]
    ) -> tuple[dict[int, str], dict[tuple[int, int, int], str]]:
        if not svrs and not lids:
            return {}, {}
        p = self._plain_dir / "message_resource.db"
        if not p.exists():
            return {}, {}
        by_svr: dict[int, str] = {}
        by_key: dict[tuple[int, int, int], str] = {}
        con = self._ro_conn("message_resource.db")
        try:
            row = con.execute("select rowid from ChatName2Id where user_name=?", (username,)).fetchone()
            if not row:
                return {}, {}
            cid = row[0]
            clauses: list[str] = []
            args: list[object] = [cid]
            sl = [s for s in svrs if s]
            ll = list(lids)
            if sl:
                clauses.append(f"message_svr_id in ({','.join('?' for _ in sl)})")
                args.extend(sl)
            if ll:
                clauses.append(f"message_local_id in ({','.join('?' for _ in ll)})")
                args.extend(ll)
            if not clauses:
                return {}, {}
            sql = (
                "select message_local_type, message_local_id, message_create_time, message_svr_id, packed_info "
                f"from MessageResourceInfo where chat_id=? and ({' or '.join(clauses)})"
            )
            for lt, lid, ct, svrid, packed in con.execute(sql, args):
                m = re.search(rb"([0-9a-f]{32})", packed or b"")
                if not m:
                    continue
                md5 = m.group(1).decode("ascii")
                if svrid:
                    by_svr[int(svrid)] = md5
                by_key[(int(lt or 0), int(lid or 0), int(ct or 0))] = md5
        finally:
            con.close()
        return by_svr, by_key

    def _scoped_index_sync(self, account_key: str, tid: str) -> tuple[Snapshot, str, dict[str, tuple[str, int]]]:
        if account_key != self._account_key:
            raise BridgeError("denied")
        if not self._sessions or not (self._plain_dir / "session.db").exists() or not (self._plain_dir / "contact.db").exists():
            with self._refresh_lock:
                self._ensure_loaded_locked()
        # Capture immutable pointer references without touching _refresh_lock.
        sessions = self._sessions
        tid_map = self._tid_map
        inv_ok = self._inventory_ok
        owner = self._self_id
        sns_posts = self._sns_posts_by_user
        sns_inters = self._sns_inter_by_peer
        sns_self_likes = self._sns_self_likes_by_peer
        sns_self_comments = self._sns_self_comments_by_peer
        sns_tl_cache = self._sns_tl_cache
        sns_user_sig_map = self._sns_user_sig
        s_key = tid_map.get(tid)
        if s_key is None:
            if inv_ok:
                raise BridgeError("not_found")
            raise BridgeError("unavailable")
        session = sessions[s_key]
        is_group, username = s_key

        tbl = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
        h8 = tbl[4:12]
        raw_msgs: list[tuple[str, int, int, int, int, int, str, int | None]] = []
        tbl_fps: list[tuple[str, str, int, int | None, int | None]] = []
        for rel in self._msg_rels:
            name = os.path.basename(rel)
            p = self._plain_dir / name
            if not p.exists():
                continue
            con = self._ro_conn(name)
            try:
                has_tbl = con.execute(
                    "select 1 from sqlite_master where type='table' and name=?", (tbl,)
                ).fetchone()
                if not has_tbl:
                    continue
                name_map = {rid: _b2s(u) for rid, u in con.execute("select rowid, user_name from Name2Id")}
                status_expr = "status" if self._table_has_status_col(con, tbl) else "NULL"
                cnt = 0
                max_lid: int | None = None
                max_seq: int | None = None
                for lid, svrid, ltype, seq, sid, ctime, status in con.execute(
                    f"select local_id, server_id, local_type, sort_seq, real_sender_id, create_time, {status_expr} from {tbl} order by sort_seq, local_id"
                ):
                    cnt += 1
                    if lid is not None and (max_lid is None or lid > max_lid):
                        max_lid = lid
                    if seq is not None and (max_seq is None or seq > max_seq):
                        max_seq = seq
                    status_i = int(status) if status is not None else None
                    raw_msgs.append((name, int(lid or 0), int(svrid or 0), int(ltype or 0), int(seq or 0), int(ctime or 0), name_map.get(sid, ""), status_i))
                tbl_fps.append((name, tbl, cnt, max_lid, max_seq))
            finally:
                con.close()

        raw_msgs.sort(key=lambda r: (r[4], r[1]))
        make_id = self._msg_id_assigner(h8)
        records: list[Record] = []
        msg_loc: dict[str, tuple[str, int]] = {}
        max_msg_pos: int | None = None
        max_self_seq: int | None = None
        max_self_ts: int | None = None
        for shard_name, lid, svrid, ltype, seq, ctime, raw_sender, status_i in raw_msgs:
            is_self = raw_sender == owner
            if is_self and username == "filehelper":
                continue
            if is_self and self._is_valid_self_anchor(ltype & 0xFFFFFFFF, svrid, status_i):
                if 0 <= seq <= _SAFE_MAX and (max_self_seq is None or seq > max_self_seq):
                    max_self_seq = seq
                eff_ct = _eff_epoch_sec(ctime)
                if eff_ct > 0 and (max_self_ts is None or eff_ct > max_self_ts):
                    max_self_ts = eff_ct
            actor = owner if is_self else ((raw_sender or " ") if is_group else username)
            rec_id = make_id(svrid, ltype, ctime, lid)
            msg_loc[rec_id] = (shard_name, lid)
            dt = _safe_epoch_dt(ctime)
            safe_pos = seq if (not is_self and 0 <= seq <= _SAFE_MAX) else None
            if safe_pos is not None:
                max_msg_pos = safe_pos if max_msg_pos is None else max(max_msg_pos, safe_pos)
            records.append(
                Record(
                    kind="message",
                    stream="msg",
                    id=rec_id,
                    actor_id=actor,
                    author="",
                    created_at=dt,
                    order=seq * 10_000_000 + lid,
                    content="",
                    session_id=username,
                    is_group=is_group,
                    first_available_at=dt,
                    read_position=safe_pos,
                )
            )

        max_sns_pos: int | None = None
        sns_sig = ""
        if not is_group:
            sns_sig = sns_user_sig_map.get(username, "")
            post_tids = list(sns_posts.get(username, ()))
            inter_lids = list(sns_inters.get(username, ()))
            self_like_tids = list(sns_self_likes.get(username, ()))
            self_comment_refs = list(sns_self_comments.get(username, ()))
            if post_tids or inter_lids or self_like_tids or self_comment_refs:
                sns_p = self._plain_dir / "sns.db"
                need_db_posts = [t for t in post_tids if (t not in sns_tl_cache or sns_tl_cache[t][2] is None)]
                if sns_p.exists() and (need_db_posts or inter_lids or self_like_tids or self_comment_refs):
                    con = self._ro_conn("sns.db")
                    con.text_factory = bytes
                    try:
                        for ptid in post_tids:
                            cached_tl = sns_tl_cache.get(ptid)
                            if cached_tl is not None and cached_tl[2] is not None:
                                ct = cached_tl[2]
                            else:
                                row = con.execute("select content from SnsTimeLine where tid=?", (ptid,)).fetchone()
                                mc = re.search(r"<createTime>(\d+)</createTime>", _b2s(row[0])) if row else None
                                if not mc:
                                    continue
                                ct = int(mc.group(1))
                            records.append(
                                Record(
                                    kind="post",
                                    stream="sns",
                                    id=str(ptid),
                                    actor_id=username,
                                    author="",
                                    created_at=_safe_epoch_dt(ct),
                                    order=ct * 1000,
                                    content="",
                                )
                            )
                        for i in range(0, len(inter_lids), 500):
                            chunk = inter_lids[i : i + 500]
                            ph = ",".join("?" for _ in chunk)
                            for lid, ct in con.execute(
                                f"select local_id, create_time from SnsMessage_tmp3 where local_id in ({ph})", chunk
                            ):
                                lid_i = int(lid)
                                ct_i = int(ct or 0)
                                dt = _safe_epoch_dt(ct_i)
                                max_sns_pos = lid_i if max_sns_pos is None else max(max_sns_pos, lid_i)
                                records.append(
                                    Record(
                                        kind="interaction",
                                        stream="sns",
                                        id=f"i:{lid_i}",
                                        actor_id=username,
                                        author="",
                                        created_at=dt,
                                        order=ct_i * 1000 + lid_i,
                                        content="",
                                        recipient_id=owner,
                                        first_available_at=dt,
                                        read_position=lid_i,
                                    )
                                )
                        for stid in self_like_tids:
                            cached_tl = sns_tl_cache.get(stid)
                            if cached_tl is not None and cached_tl[3] is not None:
                                like_ct = cached_tl[3]
                            else:
                                row = con.execute("select content from SnsTimeLine where tid=?", (stid,)).fetchone()
                                like_ct = _parse_self_like(_b2s(row[0]), owner) if row else None
                                if like_ct is None:
                                    continue
                            dt = _safe_epoch_dt(like_ct)
                            records.append(
                                Record(
                                    kind="interaction",
                                    stream="sns",
                                    id=f"sl:{stid}",
                                    actor_id=owner,
                                    author="",
                                    created_at=dt,
                                    order=like_ct * 1000 + 1,
                                    content="",
                                    recipient_id=username,
                                    first_available_at=dt,
                                    read_position=None,
                                )
                            )
                        sc_by_tid: dict[int, set[str]] = {}
                        for stid, cid_key in self_comment_refs:
                            sc_by_tid.setdefault(stid, set()).add(cid_key)
                        for stid, wanted_cids in sc_by_tid.items():
                            cached_tl = sns_tl_cache.get(stid)
                            if cached_tl is not None:
                                parsed_cs = cached_tl[4]
                            else:
                                row = con.execute("select user_name, content from SnsTimeLine where tid=?", (stid,)).fetchone()
                                if not row:
                                    continue
                                xs = _b2s(row[1])
                                author_s = _b2s(row[0]) or _xml_tag(xs, "username")
                                parsed_cs = tuple(
                                    (ck, pr, cc, ct_s, ir)
                                    for ck, pr, cc, ct_s, ir, _ru in _parse_self_comments(xs, author_s, owner)
                                )
                            for cid_key, peer, c_ct, _c_txt, _is_reply in parsed_cs:
                                if peer != username or cid_key not in wanted_cids:
                                    continue
                                dt = _safe_epoch_dt(c_ct)
                                records.append(
                                    Record(
                                        kind="interaction",
                                        stream="sns",
                                        id=f"sc:{stid}:{cid_key}",
                                        actor_id=owner,
                                        author="",
                                        created_at=dt,
                                        order=_self_comment_order(c_ct, cid_key),
                                        content="",
                                        recipient_id=username,
                                        first_available_at=dt,
                                        read_position=None,
                                    )
                                )
                    finally:
                        con.close()
                else:
                    for ptid in post_tids:
                        cached_tl = sns_tl_cache.get(ptid)
                        if cached_tl is None or cached_tl[2] is None:
                            continue
                        ct = cached_tl[2]
                        records.append(
                            Record(
                                kind="post",
                                stream="sns",
                                id=str(ptid),
                                actor_id=username,
                                author="",
                                created_at=_safe_epoch_dt(ct),
                                order=ct * 1000,
                                content="",
                            )
                        )

        complete_through: dict[ProgressKey, int] = {}
        if max_msg_pos is not None:
            complete_through[(s_key, "message", "msg")] = max_msg_pos
        if max_sns_pos is not None:
            complete_through[(s_key, "interaction", "sns")] = max_sns_pos

        sess_sig = self._session_sig(s_key, session, inv_ok, owner, tbl_fps, sns_sig, max_self_seq, max_self_ts)
        snap = Snapshot(
            account_key=account_key,
            revision=sess_sig,
            owner_id=owner,
            sessions=(session,),
            records=tuple(records),
            complete_through=complete_through,
            inventory_complete=inv_ok,
            max_self_seq=max_self_seq,
            max_self_ts=_safe_epoch_dt(max_self_ts) if max_self_ts is not None else None,
        )
        return snap, sess_sig, msg_loc

    def _hydrate_records_sync(
        self,
        account_key: str,
        tid: str,
        record_keys: set[RecordKey],
        *,
        msg_loc: Mapping[str, tuple[str, int]] | None = None,
        expected_sig: str | None = None,
    ) -> Snapshot:
        if account_key != self._account_key:
            raise BridgeError("denied")
        if not self._sessions or not (self._plain_dir / "session.db").exists() or not (self._plain_dir / "contact.db").exists():
            with self._refresh_lock:
                self._ensure_loaded_locked()
        sessions = self._sessions
        tid_map = self._tid_map
        contacts = self._contacts
        inv_ok = self._inventory_ok
        owner = self._self_id
        sns_user_sig_map = self._sns_user_sig
        s_key = tid_map.get(tid)
        if s_key is None:
            if inv_ok:
                raise BridgeError("not_found")
            raise BridgeError("unavailable")
        session = sessions[s_key]
        is_group, username = s_key
        catalog = self._catalog
        cur_sig = expected_sig
        if expected_sig is not None and catalog is not None and tid in catalog.sessions:
            cur_sig = catalog.sessions[tid].sig
            if cur_sig != expected_sig:
                disk_sig = self._session_disk_sig(s_key, session, inv_ok, owner, sns_user_sig_map)
                if disk_sig == expected_sig:
                    cur_sig = disk_sig
                else:
                    return Snapshot(
                        account_key=account_key,
                        revision=disk_sig,
                        owner_id=owner,
                        sessions=(session,),
                        records=(),
                        complete_through={},
                        inventory_complete=inv_ok,
                    )
        rev = cur_sig or self._revision
        complete_through: dict[ProgressKey, int] = {}

        msg_by_shard: dict[str, list[tuple[int, str]]] = {}
        unresolved_msg_rids: list[str] = []
        post_tids: list[int] = []
        inter_lids: list[int] = []
        self_like_tids: list[int] = []
        self_comment_targets: dict[int, set[str]] = {}
        for rk in record_keys:
            kind, stream, rid = rk
            if kind == "message" and stream == "msg":
                loc = msg_loc.get(rid) if msg_loc is not None else None
                if loc is not None:
                    msg_by_shard.setdefault(loc[0], []).append((loc[1], rid))
                else:
                    unresolved_msg_rids.append(rid)
            elif kind == "post" and stream == "sns" and not is_group:
                try:
                    post_tids.append(int(rid))
                except ValueError:
                    pass
            elif kind == "interaction" and stream == "sns" and not is_group and rid.startswith("i:"):
                try:
                    inter_lids.append(int(rid[2:]))
                except ValueError:
                    pass
            elif kind == "interaction" and stream == "sns" and not is_group and rid.startswith("sl:"):
                try:
                    self_like_tids.append(int(rid[3:]))
                except ValueError:
                    pass
            elif kind == "interaction" and stream == "sns" and not is_group and rid.startswith("sc:"):
                parts = rid.split(":", 2)
                if len(parts) == 3 and parts[2]:
                    try:
                        self_comment_targets.setdefault(int(parts[1]), set()).add(parts[2])
                    except ValueError:
                        pass

        tbl = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
        raw_msgs: list[tuple[str, int, int, int, int, int, object, object, str]] = []
        voice_keys: set[str] = set()
        media_svrs: set[int] = set()
        media_lids: set[int] = set()

        if unresolved_msg_rids:
            # Direct index lookup for open_media fallback when msg_loc isn't supplied.
            want_lids: dict[int, list[str]] = {}
            want_svrs: dict[int, list[str]] = {}
            for rid in unresolved_msg_rids:
                parts = rid.split(":")
                if len(parts) == 4 and parts[1] == "l" and parts[3].isdigit():
                    want_lids.setdefault(int(parts[3]), []).append(rid)
                elif len(parts) == 4 and parts[1] == "s" and parts[3].startswith("l") and parts[3][1:].isdigit():
                    want_lids.setdefault(int(parts[3][1:]), []).append(rid)
                elif len(parts) in (3, 4) and parts[1] == "s" and parts[2].isdigit():
                    want_svrs.setdefault(int(parts[2]), []).append(rid)
            for rel in self._msg_rels:
                shard_name = os.path.basename(rel)
                p = self._plain_dir / shard_name
                if not p.exists():
                    continue
                con = self._ro_conn(shard_name)
                try:
                    if not con.execute("select 1 from sqlite_master where type='table' and name=?", (tbl,)).fetchone():
                        continue
                    name_map = {rid: _b2s(u) for rid, u in con.execute("select rowid, user_name from Name2Id")}
                    if want_lids:
                        lids_list = list(want_lids.keys())
                        ph = ",".join("?" for _ in lids_list)
                        for lid, svrid, ltype, seq, sid, ctime, content, ct in con.execute(
                            f"select local_id, server_id, local_type, sort_seq, real_sender_id, create_time, message_content, WCDB_CT_message_content "
                            f"from {tbl} where local_id in ({ph})",
                            lids_list,
                        ):
                            lid_i = int(lid or 0)
                            svrid_i = int(svrid or 0)
                            ltype_i = int(ltype or 0)
                            ctime_i = int(ctime or 0)
                            for cand_rid in want_lids.get(lid_i, ()):
                                if cand_rid.endswith(f":l:{ctime_i}:{lid_i}") or cand_rid.endswith(f":s:{svrid_i}:l{lid_i}"):
                                    base = ltype_i & 0xFFFFFFFF
                                    if base == 34:
                                        voice_keys.add(f"{username}:s:{svrid_i}" if svrid_i else f"{username}:l:{ctime_i}:{lid_i}")
                                    elif base in (3, 43):
                                        if svrid_i:
                                            media_svrs.add(svrid_i)
                                        media_lids.add(lid_i)
                                    raw_msgs.append((cand_rid, lid_i, svrid_i, ltype_i, int(seq or 0), ctime_i, content, ct, name_map.get(sid, "")))
                    if want_svrs:
                        svrs_list = list(want_svrs.keys())
                        ph = ",".join("?" for _ in svrs_list)
                        for lid, svrid, ltype, seq, sid, ctime, content, ct in con.execute(
                            f"select local_id, server_id, local_type, sort_seq, real_sender_id, create_time, message_content, WCDB_CT_message_content "
                            f"from {tbl} where server_id in ({ph})",
                            svrs_list,
                        ):
                            lid_i = int(lid or 0)
                            svrid_i = int(svrid or 0)
                            ltype_i = int(ltype or 0)
                            ctime_i = int(ctime or 0)
                            base = ltype_i & 0xFFFFFFFF
                            for cand_rid in want_svrs.get(svrid_i, ()):
                                parts = cand_rid.split(":")
                                if len(parts) == 3 or (len(parts) == 4 and parts[3] == f"t{base}"):
                                    if base == 34:
                                        voice_keys.add(f"{username}:s:{svrid_i}" if svrid_i else f"{username}:l:{ctime_i}:{lid_i}")
                                    elif base in (3, 43):
                                        if svrid_i:
                                            media_svrs.add(svrid_i)
                                        media_lids.add(lid_i)
                                    raw_msgs.append((cand_rid, lid_i, svrid_i, ltype_i, int(seq or 0), ctime_i, content, ct, name_map.get(sid, "")))
                finally:
                    con.close()

        for shard_name, items in msg_by_shard.items():
            lid_to_rid = {lid: rid for lid, rid in items}
            lids = list(lid_to_rid.keys())
            p = self._plain_dir / shard_name
            if not p.exists():
                continue
            con = self._ro_conn(shard_name)
            try:
                name_map = {rid: _b2s(u) for rid, u in con.execute("select rowid, user_name from Name2Id")}
                for i in range(0, len(lids), 500):
                    chunk = lids[i : i + 500]
                    ph = ",".join("?" for _ in chunk)
                    for lid, svrid, ltype, seq, sid, ctime, content, ct in con.execute(
                        f"select local_id, server_id, local_type, sort_seq, real_sender_id, create_time, message_content, WCDB_CT_message_content "
                        f"from {tbl} where local_id in ({ph})",
                        chunk,
                    ):
                        lid_i = int(lid or 0)
                        svrid_i = int(svrid or 0)
                        ltype_i = int(ltype or 0)
                        seq_i = int(seq or 0)
                        ctime_i = int(ctime or 0)
                        rec_id = lid_to_rid.get(lid_i)
                        if rec_id is None:
                            continue
                        base = ltype_i & 0xFFFFFFFF
                        if base == 34:
                            voice_keys.add(f"{username}:s:{svrid_i}" if svrid_i else f"{username}:l:{ctime_i}:{lid_i}")
                        elif base in (3, 43):
                            if svrid_i:
                                media_svrs.add(svrid_i)
                            media_lids.add(lid_i)
                        raw_msgs.append((rec_id, lid_i, svrid_i, ltype_i, seq_i, ctime_i, content, ct, name_map.get(sid, "")))
            finally:
                con.close()

        voice_cache = self._load_voice_cache_keys(voice_keys)
        missing_voices: list[dict] = []
        by_svr, by_key = self._find_local_media_md5s_subset(username, media_svrs, media_lids)
        records: list[Record] = []
        for rec_id, lid, svrid, ltype, seq, ctime, content, ct, raw_sender in raw_msgs:
            is_self = raw_sender == owner
            if is_self and username == "filehelper":
                continue
            base = ltype & 0xFFFFFFFF
            grp_snd, txt, reply_to, sticker_xml = _parse_message_text(ltype, content, ct)
            if base == 34:
                vk = self._voice_key(username, svrid, lid, ctime)
                vt = voice_cache.get(vk)
                if vt:
                    txt = f"[语音] {vt}"
                else:
                    missing_voices.append({"id": vk, "chatId": username, "svrId": svrid, "localId": lid, "createTime": ctime})
            raw_actor = (grp_snd or raw_sender) if is_group else username
            actor = owner if is_self else (raw_actor or " ")
            if is_self or raw_actor:
                author_raw, author_avatar = contacts.get(actor, (actor, None))
                author_name = _clean_label(author_raw, actor, 128)
            else:
                author_raw, author_avatar = contacts.get(username, (username, None))
                author_name = _clean_label(author_raw, username, 128)
            r_key: RecordKey = ("message", "msg", rec_id)
            atts: list[Attachment] = []
            if base == 3:
                md5 = by_svr.get(svrid) or by_key.get((base, lid, ctime))
                if md5:
                    found = self._locate_img_dat(username, md5, ctime)
                    if found:
                        fpath, mime = found
                        atts.append(Attachment("img", mime))
                        self._remember_media(s_key, r_key, "img", _MediaTarget("img_dat", path=fpath))
            elif base == 43:
                md5 = by_svr.get(svrid) or by_key.get((base, lid, ctime))
                if md5:
                    self._attach_video_media(s_key, r_key, md5, ctime, atts)
            elif base == 47 and sticker_xml:
                self._attach_sticker_media(s_key, r_key, sticker_xml, atts)

            dt = _safe_epoch_dt(ctime)
            safe_pos = seq if (not is_self and 0 <= seq <= _SAFE_MAX) else None
            records.append(
                Record(
                    kind="message",
                    stream="msg",
                    id=rec_id,
                    actor_id=actor,
                    author=author_name,
                    created_at=dt,
                    order=seq * 10_000_000 + lid,
                    content=_clean_text(txt, 16384),
                    session_id=username,
                    is_group=is_group,
                    first_available_at=dt,
                    read_position=safe_pos,
                    reply_to=_clean_text(reply_to, 1024) if reply_to else None,
                    attachments=tuple(atts),
                    author_avatar_url=author_avatar,
                    is_system=(base in (10000, 10002)),
                )
            )

        if post_tids or inter_lids or self_like_tids or self_comment_targets:
            sns_p = self._plain_dir / "sns.db"
            if sns_p.exists():
                con = self._ro_conn("sns.db")
                con.text_factory = bytes
                try:
                    peer_raw, peer_avatar = contacts.get(username, (username, None))
                    peer_name = _clean_label(peer_raw, username, 128)
                    for i in range(0, len(post_tids), 500):
                        chunk = post_tids[i : i + 500]
                        ph = ",".join("?" for _ in chunk)
                        for ptid, _u, x in con.execute(
                            f"select tid, user_name, content from SnsTimeLine where tid in ({ph})", chunk
                        ):
                            xs = _b2s(x)
                            mc = re.search(r"<createTime>(\d+)</createTime>", xs)
                            if not mc:
                                continue
                            ct = int(mc.group(1))
                            parsed = _parse_sns_post(xs)
                            m_like = re.search(r"<like_flag>(\d)</like_flag>", xs)
                            liked = (m_like.group(1) == "1") if m_like else None
                            summary = _sns_summary(xs)
                            is_link = summary.startswith("[链接] ")
                            match_txt = summary[len("[链接] ") :].strip() if is_link else summary
                            locatable = bool(match_txt and (is_link or not summary.startswith("[")))
                            rec_id = str(int(ptid))
                            r_key = ("post", "sns", rec_id)
                            finder_card = self._build_sns_finder_card(s_key, r_key, parsed.get("finder_card"))
                            atts = []
                            if finder_card is not None:
                                link_card = None
                            else:
                                self._attach_sns_medias(s_key, r_key, parsed["medias"][:9], atts)
                                link_card = self._build_sns_link_card(s_key, r_key, parsed.get("link_card"))
                            records.append(
                                Record(
                                    kind="post",
                                    stream="sns",
                                    id=rec_id,
                                    actor_id=username,
                                    author=peer_name,
                                    created_at=_safe_epoch_dt(ct),
                                    order=ct * 1000,
                                    content=_clean_text(parsed["body"], 16384),
                                    attachments=tuple(atts),
                                    link_card=link_card,
                                    liked=liked,
                                    like_locatable=locatable,
                                    author_avatar_url=peer_avatar,
                                    finder_card=finder_card,
                                )
                            )
                    if self_like_tids and username != owner:
                        self_raw, self_avatar = contacts.get(owner, (owner, None))
                        self_name = _clean_label(self_raw, owner, 128)
                        peer_short = _clean_label(peer_raw, username, 40)
                        for i in range(0, len(self_like_tids), 500):
                            chunk = self_like_tids[i : i + 500]
                            ph = ",".join("?" for _ in chunk)
                            for stid, su, sx in con.execute(
                                f"select tid, user_name, content from SnsTimeLine where tid in ({ph})", chunk
                            ):
                                xs = _b2s(sx)
                                author_s = _b2s(su) or _xml_tag(xs, "username")
                                if author_s != username:
                                    continue
                                like_ct = _parse_self_like(xs, owner)
                                if like_ct is None:
                                    continue
                                stid_i = int(stid)
                                dt = _safe_epoch_dt(like_ct)
                                body = f"赞了{peer_short}的「{_sns_summary(xs)}」"
                                records.append(
                                    Record(
                                        kind="interaction",
                                        stream="sns",
                                        id=f"sl:{stid_i}",
                                        actor_id=owner,
                                        author=self_name,
                                        created_at=dt,
                                        order=like_ct * 1000 + 1,
                                        content=_clean_text(body, 16384),
                                        recipient_id=username,
                                        first_available_at=dt,
                                        read_position=None,
                                        author_avatar_url=self_avatar,
                                    )
                                )
                    if self_comment_targets and username != owner:
                        self_raw, self_avatar = contacts.get(owner, (owner, None))
                        self_name = _clean_label(self_raw, owner, 128)
                        peer_short = _clean_label(peer_raw, username, 40)
                        sc_tids = list(self_comment_targets.keys())
                        for i in range(0, len(sc_tids), 500):
                            chunk = sc_tids[i : i + 500]
                            ph = ",".join("?" for _ in chunk)
                            for stid, su, sx in con.execute(
                                f"select tid, user_name, content from SnsTimeLine where tid in ({ph})", chunk
                            ):
                                stid_i = int(stid)
                                wanted_cids = self_comment_targets.get(stid_i)
                                if not wanted_cids:
                                    continue
                                xs = _b2s(sx)
                                author_s = _b2s(su) or _xml_tag(xs, "username")
                                summary = _sns_summary(xs)
                                for cid_key, peer, c_ct, c_txt, is_reply, ref_u in _parse_self_comments(xs, author_s, owner):
                                    if peer != username or cid_key not in wanted_cids:
                                        continue
                                    dt = _safe_epoch_dt(c_ct)
                                    if author_s == owner:
                                        body = f"在你的「{summary}」回复：{c_txt}"
                                    elif is_reply:
                                        if ref_u and ref_u not in (username, owner):
                                            ref_short = _clean_label(contacts.get(ref_u, (ref_u, None))[0], ref_u, 40)
                                            body = f"在{peer_short}的「{summary}」回复{ref_short}：{c_txt}"
                                        else:
                                            body = f"在{peer_short}的「{summary}」回复：{c_txt}"
                                    else:
                                        body = f"评论了{peer_short}的「{summary}」：{c_txt}"
                                    records.append(
                                        Record(
                                            kind="interaction",
                                            stream="sns",
                                            id=f"sc:{stid_i}:{cid_key}",
                                            actor_id=owner,
                                            author=self_name,
                                            created_at=dt,
                                            order=_self_comment_order(c_ct, cid_key),
                                            content=_clean_text(body, 16384),
                                            recipient_id=username,
                                            first_available_at=dt,
                                            read_position=None,
                                            author_avatar_url=self_avatar,
                                        )
                                    )
                    feed_cache: dict[int, tuple[str, str] | None] = {}

                    def feed_info(fid: int) -> tuple[str, str] | None:
                        if fid in feed_cache:
                            return feed_cache[fid]
                        low = fid & 0x7FFFFFFFFFFFFFFF
                        for k in (fid, low, low - (1 << 63)):
                            row = con.execute(
                                "select user_name, content from SnsTimeLine where tid=?", (k,)
                            ).fetchone()
                            if row:
                                res = (_b2s(row[0]), _sns_summary(_b2s(row[1])))
                                feed_cache[fid] = res
                                return res
                        feed_cache[fid] = None
                        return None

                    for i in range(0, len(inter_lids), 500):
                        chunk = inter_lids[i : i + 500]
                        ph = ",".join("?" for _ in chunk)
                        for lid, ct, typ, fid, fr, nick, content, ref, dele, cflag in con.execute(
                            f"select local_id, create_time, type, feed_id, from_username, from_nickname, content, "
                            f"serialized_ref_buf, del_status, comment_flag from SnsMessage_tmp3 where local_id in ({ph})",
                            chunk,
                        ):
                            if typ not in (1, 2) or (dele or 0) != 0:
                                continue
                            if _b2s(fr) != username:
                                continue
                            fi = feed_info(int(fid or 0))
                            reply_me = typ == 2 and _pb_str(ref, 1) == owner
                            mine_post = (fi is not None and fi[0] == owner) or (fi is None and bool(int(cflag or 0) & 0x20000))
                            if not (mine_post or reply_me):
                                continue
                            lid_i = int(lid)
                            ct_i = int(ct or 0)
                            if fi is not None:
                                target_label = "你" if fi[0] == owner else _clean_label(contacts.get(fi[0], (fi[0], None))[0], fi[0], 40)
                                flabel = f"{target_label}的「{fi[1]}」"
                            else:
                                flabel = "你的动态" if mine_post else "一条动态"
                            if typ == 1:
                                body = f"赞了{flabel}"
                            elif reply_me:
                                body = f"在{flabel}回复你：{_b2s(content)}"
                            else:
                                body = f"评论了{flabel}：{_b2s(content)}"
                            author_lbl = _clean_label(contacts.get(username, (None, None))[0] or _b2s(nick) or username, username, 128)
                            dt = _safe_epoch_dt(ct_i)
                            records.append(
                                Record(
                                    kind="interaction",
                                    stream="sns",
                                    id=f"i:{lid_i}",
                                    actor_id=username,
                                    author=author_lbl,
                                    created_at=dt,
                                    order=ct_i * 1000 + lid_i,
                                    content=_clean_text(body, 16384),
                                    recipient_id=owner,
                                    first_available_at=dt,
                                    read_position=lid_i,
                                    author_avatar_url=peer_avatar,
                                )
                            )
                finally:
                    con.close()

        if missing_voices:
            self._enqueue_voices(missing_voices)
        return Snapshot(
            account_key=account_key,
            revision=rev,
            owner_id=owner,
            sessions=(session,),
            records=tuple(records),
            complete_through=complete_through,
            inventory_complete=inv_ok,
        )

    def _find_local_media_md5s(self, username: str) -> tuple[dict[int, str], dict[tuple[int, int, int], str]]:
        p = self._plain_dir / "message_resource.db"
        if not p.exists():
            return {}, {}
        by_svr: dict[int, str] = {}
        by_key: dict[tuple[int, int, int], str] = {}
        con = self._ro_conn("message_resource.db")
        try:
            row = con.execute("select rowid from ChatName2Id where user_name=?", (username,)).fetchone()
            if not row:
                return {}, {}
            for lt, lid, ct, svrid, packed in con.execute(
                "select message_local_type, message_local_id, message_create_time, message_svr_id, packed_info "
                "from MessageResourceInfo where chat_id=?",
                (row[0],),
            ):
                m = re.search(rb"([0-9a-f]{32})", packed or b"")
                if not m:
                    continue
                md5 = m.group(1).decode("ascii")
                if svrid:
                    by_svr[int(svrid)] = md5
                by_key[(int(lt or 0), int(lid or 0), int(ct or 0))] = md5
        finally:
            con.close()
        return by_svr, by_key

    def _locate_img_dat(self, username: str, md5: str, ctime: int) -> tuple[str, str] | None:
        if not self._img_key:
            return None
        base = self._account_dir / "msg/attach" / hashlib.md5(username.encode("utf-8")).hexdigest()
        months = list(
            dict.fromkeys(
                [time.strftime("%Y-%m", time.localtime(ctime)), time.strftime("%Y-%m", time.localtime(ctime - 86400))]
            )
        )
        for suf in ("", "_h", "_t"):
            for mon in months:
                f = base / mon / "Img" / f"{md5}{suf}.dat"
                if not f.is_file():
                    continue
                # Fast header check without decoding entire multi-MB image unless needed.
                try:
                    with f.open("rb") as fp:
                        head_buf = fp.read(64)
                    raw_head = self._decrypt_img_bytes(head_buf, head_only=True)
                except Exception:
                    continue
                mime = _sniff_image(raw_head)
                if mime:
                    return str(f), mime
                if raw_head[:4] == b"wxgf" and self._wxgf_python:
                    return str(f), "image/jpeg"
        return None

    def _locate_video_mp4(self, md5: str, ctime: int) -> str | None:
        base = self._account_dir / "msg/video"
        for mon in dict.fromkeys(
            [time.strftime("%Y-%m", time.localtime(ctime)), time.strftime("%Y-%m", time.localtime(ctime - 86400))]
        ):
            f = base / mon / f"{md5}.mp4"
            try:
                st = f.stat()
                if not f.is_file() or st.st_size < 12 or st.st_size > _VIDEO_MAX:
                    continue
                with f.open("rb") as fp:
                    hdr = fp.read(12)
                if hdr[4:8] == b"ftyp":
                    return str(f)
            except OSError:
                continue
        return None

    def _locate_video_thumb(self, md5: str, ctime: int) -> str | None:
        base = self._account_dir / "msg/video"
        for mon in dict.fromkeys(
            [time.strftime("%Y-%m", time.localtime(ctime)), time.strftime("%Y-%m", time.localtime(ctime - 86400))]
        ):
            f = base / mon / f"{md5}_thumb.jpg"
            if f.is_file():
                return str(f)
        return None

    def _attach_video_media(self, s_key: SessionKey, r_key: RecordKey, md5: str, ctime: int, atts: list[Attachment]) -> None:
        mp4 = self._locate_video_mp4(md5, ctime)
        thumb = self._locate_video_thumb(md5, ctime)
        if mp4:
            if thumb:
                atts.append(Attachment("video", "video/mp4", poster_id="thumb", poster_mime_type="image/jpeg"))
                self._remember_media(s_key, r_key, "thumb", _MediaTarget("video_thumb", path=thumb))
            else:
                atts.append(Attachment("video", "video/mp4"))
            self._remember_media(s_key, r_key, "video", _MediaTarget("video_mp4", path=mp4))
            return
        if thumb:
            atts.append(Attachment("thumb", "image/jpeg"))
            self._remember_media(s_key, r_key, "thumb", _MediaTarget("video_thumb", path=thumb))

    def _attach_sticker_media(self, s_key: SessionKey, r_key: RecordKey, sticker_xml: str, atts: list[Attachment]) -> None:
        attrs = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', sticker_xml))
        url = html.unescape(attrs.get("cdnurl") or "")
        if url and _STICKER_HOSTS.match(url):
            atts.append(Attachment("sticker", "image/gif"))
            self._remember_media(s_key, r_key, "sticker", _MediaTarget("sticker_url", url=url))

    def _attach_sns_medias(self, s_key: SessionKey, r_key: RecordKey, medias: list[dict], atts: list[Attachment]) -> None:
        for idx, md in enumerate(medias):
            aid = f"m{idx}"
            if md.get("video"):
                vurl = md.get("video_url") or ""
                vattrs = md.get("video_attrs") or {}
                if vurl and _SNS_HOSTS.match(vurl) and (vattrs.get("token") or "token=" in vurl):
                    cover_url = md.get("url") or ""
                    if cover_url and _SNS_HOSTS.match(cover_url):
                        poster_aid = f"{aid}_poster"
                        atts.append(Attachment(aid, "video/mp4", poster_id=poster_aid, poster_mime_type="image/jpeg"))
                        self._remember_media(
                            s_key,
                            r_key,
                            poster_aid,
                            _MediaTarget("sns_media", url=cover_url, attrs=md.get("attrs"), enc=md.get("enc") or ""),
                        )
                    else:
                        atts.append(Attachment(aid, "video/mp4"))
                    self._remember_media(
                        s_key,
                        r_key,
                        aid,
                        _MediaTarget(
                            "sns_video",
                            url=md.get("url") or "",
                            attrs=md.get("attrs"),
                            enc=md.get("enc") or "",
                            video_url=vurl,
                            video_attrs=vattrs,
                        ),
                    )
                    continue
            if md.get("url") and _SNS_HOSTS.match(md["url"]):
                atts.append(Attachment(aid, "image/jpeg"))
                self._remember_media(
                    s_key,
                    r_key,
                    aid,
                    _MediaTarget("sns_media", url=md["url"], attrs=md["attrs"], enc=md["enc"]),
                )

    def _build_sns_link_card(
        self, s_key: SessionKey, r_key: RecordKey, raw_card: dict | None
    ) -> LinkCard | None:
        if not raw_card:
            return None
        thumb = raw_card.get("thumb")
        thumb_id = None
        thumb_mime = None
        if thumb and thumb.get("url") and _SNS_HOSTS.match(thumb["url"]):
            thumb_id = "link_thumb"
            thumb_mime = "image/jpeg"
            self._remember_media(
                s_key,
                r_key,
                thumb_id,
                _MediaTarget(
                    "sns_link_thumb",
                    url=thumb["url"],
                    attrs=thumb.get("attrs"),
                    enc=thumb.get("enc") or "",
                ),
            )
        return LinkCard(
            url=raw_card["url"],
            title=raw_card["title"],
            source_name=raw_card.get("source_name"),
            description=raw_card.get("description"),
            thumbnail_id=thumb_id,
            thumbnail_mime_type=thumb_mime,
        )

    def _build_sns_finder_card(
        self, s_key: SessionKey, r_key: RecordKey, raw_card: dict | None
    ) -> FinderCard | None:
        if not raw_card:
            return None
        cover_id = None
        cover_mime = None
        cover_url = raw_card.get("cover_url")
        if cover_url and cover_url.startswith("https://") and _SNS_HOSTS.match(cover_url):
            cover_id = "finder_cover"
            cover_mime = "image/jpeg"
            self._remember_media(s_key, r_key, cover_id, _MediaTarget("sns_finder_img", url=cover_url))
        avatar_id = None
        avatar_mime = None
        avatar_url = raw_card.get("avatar_url")
        if avatar_url and avatar_url.startswith("https://") and _SNS_HOSTS.match(avatar_url):
            avatar_id = "finder_avatar"
            avatar_mime = "image/jpeg"
            self._remember_media(s_key, r_key, avatar_id, _MediaTarget("sns_finder_img", url=avatar_url))
        return FinderCard(
            account_name=raw_card["account_name"],
            media_kind=raw_card["media_kind"],
            description=raw_card.get("description"),
            verified=bool(raw_card.get("verified")),
            duration_seconds=raw_card.get("duration_seconds"),
            media_count=raw_card.get("media_count"),
            width=raw_card.get("width"),
            height=raw_card.get("height"),
            cover_id=cover_id,
            cover_mime_type=cover_mime,
            avatar_id=avatar_id,
            avatar_mime_type=avatar_mime,
        )

    def _decode_wxgf_sync(self, cache_key: tuple[str, int, int], raw: bytes) -> bytes:
        with self._lock:
            cached = self._wxgf_cache.get(cache_key)
            if cached is not None:
                self._wxgf_cache.move_to_end(cache_key)
                return cached
        if not self._wxgf_python:
            raise BridgeError("unavailable")
        proc = subprocess.run(
            [self._wxgf_python, "-c", _WXGF_DECODE_HELPER],
            input=raw,
            capture_output=True,
            timeout=20,
        )
        if proc.returncode != 0 or _sniff_image(proc.stdout) != "image/jpeg" or len(proc.stdout) > _IMG_MAX:
            raise BridgeError("unavailable")
        out = proc.stdout
        with self._lock:
            self._wxgf_cache[cache_key] = out
            self._wxgf_cache.move_to_end(cache_key)
            while len(self._wxgf_cache) > 32:
                self._wxgf_cache.popitem(last=False)
        return out

    def _decrypt_img_bytes(self, b: bytes, *, head_only: bool = False) -> bytes:
        assert self._img_key is not None
        aes_key, xor_key = self._img_key
        if b[:6] != _IMG_MAGIC:
            sample = b[:32] if head_only else b
            return bytes(v ^ xor_key for v in sample)
        a, x = struct.unpack("<II", b[6:14])
        rest = b[15:]
        al = (a // 16 + 1) * 16
        if head_only:
            blk = rest[: min(al, 32)]
            if len(blk) < 16:
                return b""
            return _aes_ecb_decrypt(aes_key, blk[:16])
        head = _aes_ecb_decrypt(aes_key, rest[:al])
        pad = head[-1]
        if 1 <= pad <= 16:
            head = head[:-pad]
        if x:
            return head + rest[al : len(rest) - x] + bytes(v ^ xor_key for v in rest[len(rest) - x :])
        return head + rest[al:]

    def _remember_media(self, s_key: SessionKey, r_key: RecordKey, att_id: str, target: _MediaTarget) -> None:
        with self._lock:
            if len(self._media_index) >= self._media_max:
                self._media_index.clear()
            self._media_index[(s_key, r_key, att_id)] = target

    def _snapshot_scoped_sync(self, account_key: str, tid: str) -> Snapshot:
        if account_key != self._account_key:
            raise BridgeError("denied")
        with self._refresh_lock:
            self._ensure_loaded_locked()
            rev = self._revision
        sessions = self._sessions
        tid_map = self._tid_map
        inv_ok = self._inventory_ok
        owner = self._self_id
        s_key = tid_map.get(tid)
        if s_key is None:
            if inv_ok:
                raise BridgeError("not_found")
            raise BridgeError("unavailable")
        session = sessions[s_key]
        contacts = self._contacts
        is_group, username = s_key
        post_tids = list(self._sns_posts_by_user.get(username, ())) if not is_group else []
        inter_lids = list(self._sns_inter_by_peer.get(username, ())) if not is_group else []
        self_like_tids = list(self._sns_self_likes_by_peer.get(username, ())) if not is_group else []
        self_comment_targets: dict[int, set[str]] = {}
        if not is_group:
            for stid, cid_key in self._sns_self_comments_by_peer.get(username, ()):
                self_comment_targets.setdefault(stid, set()).add(cid_key)

        voice_cache = self._load_voice_cache()
        missing_voices: list[dict] = []
        by_svr, by_key = self._find_local_media_md5s(username)
        tbl = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
        h8 = tbl[4:12]

        raw_msgs = []
        for rel in self._msg_rels:
            name = os.path.basename(rel)
            p = self._plain_dir / name
            if not p.exists():
                continue
            con = self._ro_conn(name)
            try:
                has_tbl = con.execute(
                    "select 1 from sqlite_master where type='table' and name=?", (tbl,)
                ).fetchone()
                if not has_tbl:
                    continue
                name_map = {rid: _b2s(u) for rid, u in con.execute("select rowid, user_name from Name2Id")}
                status_expr = "status" if self._table_has_status_col(con, tbl) else "NULL"
                for row in con.execute(
                    f"select local_id, server_id, local_type, sort_seq, real_sender_id, create_time, message_content, WCDB_CT_message_content, {status_expr} "
                    f"from {tbl} order by sort_seq, local_id"
                ):
                    raw_msgs.append((*row[:8], name_map.get(row[4], ""), int(row[8]) if row[8] is not None else None))
            finally:
                con.close()

        raw_msgs.sort(key=lambda r: (int(r[3] or 0), int(r[0] or 0)))
        make_id = self._msg_id_assigner(h8)
        records: list[Record] = []
        max_msg_pos: int | None = None
        max_self_seq: int | None = None
        max_self_ts: int | None = None
        for lid, svrid, ltype, seq, _sid, ctime, content, ct, raw_sender, status_i in raw_msgs:
            lid = int(lid or 0)
            svrid = int(svrid or 0)
            ltype = int(ltype or 0)
            seq = int(seq or 0)
            ctime = int(ctime or 0)
            is_self = raw_sender == owner
            if is_self and username == "filehelper":
                continue
            base = ltype & 0xFFFFFFFF
            if is_self and self._is_valid_self_anchor(base, svrid, status_i):
                if 0 <= seq <= _SAFE_MAX and (max_self_seq is None or seq > max_self_seq):
                    max_self_seq = seq
                eff_ct = _eff_epoch_sec(ctime)
                if eff_ct > 0 and (max_self_ts is None or eff_ct > max_self_ts):
                    max_self_ts = eff_ct
            grp_snd, txt, reply_to, sticker_xml = _parse_message_text(ltype, content, ct)
            if base == 34:
                vk = self._voice_key(username, svrid, lid, ctime)
                vt = voice_cache.get(vk)
                if vt:
                    txt = f"[语音] {vt}"
                else:
                    missing_voices.append({"id": vk, "chatId": username, "svrId": svrid, "localId": lid, "createTime": ctime})
            raw_actor = (grp_snd or raw_sender) if is_group else username
            actor = owner if is_self else (raw_actor or " ")
            if is_self or raw_actor:
                author_raw, author_avatar = contacts.get(actor, (actor, None))
                author_name = _clean_label(author_raw, actor, 128)
            else:
                author_raw, author_avatar = contacts.get(username, (username, None))
                author_name = _clean_label(author_raw, username, 128)
            rec_id = make_id(svrid, ltype, ctime, lid)
            r_key: RecordKey = ("message", "msg", rec_id)
            atts: list[Attachment] = []
            if base == 3:
                md5 = by_svr.get(svrid) or by_key.get((base, lid, ctime))
                if md5:
                    found = self._locate_img_dat(username, md5, ctime)
                    if found:
                        fpath, mime = found
                        atts.append(Attachment("img", mime))
                        self._remember_media(s_key, r_key, "img", _MediaTarget("img_dat", path=fpath))
            elif base == 43:
                md5 = by_svr.get(svrid) or by_key.get((base, lid, ctime))
                if md5:
                    self._attach_video_media(s_key, r_key, md5, ctime, atts)
            elif base == 47 and sticker_xml:
                self._attach_sticker_media(s_key, r_key, sticker_xml, atts)

            dt = _safe_epoch_dt(ctime)
            safe_pos = seq if (not is_self and 0 <= seq <= _SAFE_MAX) else None
            if safe_pos is not None:
                max_msg_pos = safe_pos if max_msg_pos is None else max(max_msg_pos, safe_pos)
            records.append(
                Record(
                    kind="message",
                    stream="msg",
                    id=rec_id,
                    actor_id=actor,
                    author=author_name,
                    created_at=dt,
                    order=seq * 10_000_000 + lid,
                    content=_clean_text(txt, 16384),
                    session_id=username,
                    is_group=is_group,
                    first_available_at=dt,
                    read_position=safe_pos,
                    reply_to=_clean_text(reply_to, 1024) if reply_to else None,
                    attachments=tuple(atts),
                    author_avatar_url=author_avatar,
                    is_system=(base in (10000, 10002)),
                )
            )

        max_sns_pos: int | None = None
        if post_tids or inter_lids or self_like_tids or self_comment_targets:
            sns_p = self._plain_dir / "sns.db"
            if sns_p.exists():
                con = self._ro_conn("sns.db")
                con.text_factory = bytes
                try:
                    peer_raw, peer_avatar = contacts.get(username, (username, None))
                    peer_name = _clean_label(peer_raw, username, 128)
                    for i in range(0, len(post_tids), 500):
                        chunk = post_tids[i : i + 500]
                        ph = ",".join("?" for _ in chunk)
                        for ptid, _u, x in con.execute(
                            f"select tid, user_name, content from SnsTimeLine where tid in ({ph})", chunk
                        ):
                            xs = _b2s(x)
                            mc = re.search(r"<createTime>(\d+)</createTime>", xs)
                            if not mc:
                                continue
                            ct = int(mc.group(1))
                            parsed = _parse_sns_post(xs)
                            m_like = re.search(r"<like_flag>(\d)</like_flag>", xs)
                            liked = (m_like.group(1) == "1") if m_like else None
                            summary = _sns_summary(xs)
                            is_link = summary.startswith("[链接] ")
                            match_txt = summary[len("[链接] ") :].strip() if is_link else summary
                            locatable = bool(match_txt and (is_link or not summary.startswith("[")))
                            rec_id = str(int(ptid))
                            r_key = ("post", "sns", rec_id)
                            finder_card = self._build_sns_finder_card(s_key, r_key, parsed.get("finder_card"))
                            atts = []
                            if finder_card is not None:
                                link_card = None
                            else:
                                self._attach_sns_medias(s_key, r_key, parsed["medias"][:9], atts)
                                link_card = self._build_sns_link_card(s_key, r_key, parsed.get("link_card"))
                            records.append(
                                Record(
                                    kind="post",
                                    stream="sns",
                                    id=rec_id,
                                    actor_id=username,
                                    author=peer_name,
                                    created_at=_safe_epoch_dt(ct),
                                    order=ct * 1000,
                                    content=_clean_text(parsed["body"], 16384),
                                    attachments=tuple(atts),
                                    link_card=link_card,
                                    liked=liked,
                                    like_locatable=locatable,
                                    author_avatar_url=peer_avatar,
                                    finder_card=finder_card,
                                )
                            )
                    if self_like_tids and username != owner:
                        self_raw, self_avatar = contacts.get(owner, (owner, None))
                        self_name = _clean_label(self_raw, owner, 128)
                        peer_short = _clean_label(peer_raw, username, 40)
                        for i in range(0, len(self_like_tids), 500):
                            chunk = self_like_tids[i : i + 500]
                            ph = ",".join("?" for _ in chunk)
                            for stid, su, sx in con.execute(
                                f"select tid, user_name, content from SnsTimeLine where tid in ({ph})", chunk
                            ):
                                xs = _b2s(sx)
                                author_s = _b2s(su) or _xml_tag(xs, "username")
                                if author_s != username:
                                    continue
                                like_ct = _parse_self_like(xs, owner)
                                if like_ct is None:
                                    continue
                                stid_i = int(stid)
                                dt = _safe_epoch_dt(like_ct)
                                body = f"赞了{peer_short}的「{_sns_summary(xs)}」"
                                records.append(
                                    Record(
                                        kind="interaction",
                                        stream="sns",
                                        id=f"sl:{stid_i}",
                                        actor_id=owner,
                                        author=self_name,
                                        created_at=dt,
                                        order=like_ct * 1000 + 1,
                                        content=_clean_text(body, 16384),
                                        recipient_id=username,
                                        first_available_at=dt,
                                        read_position=None,
                                        author_avatar_url=self_avatar,
                                    )
                                )
                    if self_comment_targets and username != owner:
                        self_raw, self_avatar = contacts.get(owner, (owner, None))
                        self_name = _clean_label(self_raw, owner, 128)
                        peer_short = _clean_label(peer_raw, username, 40)
                        sc_tids = list(self_comment_targets.keys())
                        for i in range(0, len(sc_tids), 500):
                            chunk = sc_tids[i : i + 500]
                            ph = ",".join("?" for _ in chunk)
                            for stid, su, sx in con.execute(
                                f"select tid, user_name, content from SnsTimeLine where tid in ({ph})", chunk
                            ):
                                stid_i = int(stid)
                                wanted_cids = self_comment_targets.get(stid_i)
                                if not wanted_cids:
                                    continue
                                xs = _b2s(sx)
                                author_s = _b2s(su) or _xml_tag(xs, "username")
                                summary = _sns_summary(xs)
                                for cid_key, peer, c_ct, c_txt, is_reply, ref_u in _parse_self_comments(xs, author_s, owner):
                                    if peer != username or cid_key not in wanted_cids:
                                        continue
                                    dt = _safe_epoch_dt(c_ct)
                                    if author_s == owner:
                                        body = f"在你的「{summary}」回复：{c_txt}"
                                    elif is_reply:
                                        if ref_u and ref_u not in (username, owner):
                                            ref_short = _clean_label(contacts.get(ref_u, (ref_u, None))[0], ref_u, 40)
                                            body = f"在{peer_short}的「{summary}」回复{ref_short}：{c_txt}"
                                        else:
                                            body = f"在{peer_short}的「{summary}」回复：{c_txt}"
                                    else:
                                        body = f"评论了{peer_short}的「{summary}」：{c_txt}"
                                    records.append(
                                        Record(
                                            kind="interaction",
                                            stream="sns",
                                            id=f"sc:{stid_i}:{cid_key}",
                                            actor_id=owner,
                                            author=self_name,
                                            created_at=dt,
                                            order=_self_comment_order(c_ct, cid_key),
                                            content=_clean_text(body, 16384),
                                            recipient_id=username,
                                            first_available_at=dt,
                                            read_position=None,
                                            author_avatar_url=self_avatar,
                                        )
                                    )
                    feed_cache: dict[int, tuple[str, str] | None] = {}

                    def feed_info(fid: int) -> tuple[str, str] | None:
                        if fid in feed_cache:
                            return feed_cache[fid]
                        low = fid & 0x7FFFFFFFFFFFFFFF
                        for k in (fid, low, low - (1 << 63)):
                            row = con.execute(
                                "select user_name, content from SnsTimeLine where tid=?", (k,)
                            ).fetchone()
                            if row:
                                res = (_b2s(row[0]), _sns_summary(_b2s(row[1])))
                                feed_cache[fid] = res
                                return res
                        feed_cache[fid] = None
                        return None

                    for i in range(0, len(inter_lids), 500):
                        chunk = inter_lids[i : i + 500]
                        ph = ",".join("?" for _ in chunk)
                        for lid, ct, typ, fid, fr, nick, content, ref, dele, cflag in con.execute(
                            f"select local_id, create_time, type, feed_id, from_username, from_nickname, content, "
                            f"serialized_ref_buf, del_status, comment_flag from SnsMessage_tmp3 where local_id in ({ph})",
                            chunk,
                        ):
                            if typ not in (1, 2) or (dele or 0) != 0:
                                continue
                            fr_s = _b2s(fr)
                            if fr_s != username:
                                continue
                            fi = feed_info(int(fid or 0))
                            reply_me = typ == 2 and _pb_str(ref, 1) == owner
                            mine_post = (fi is not None and fi[0] == owner) or (fi is None and bool(int(cflag or 0) & 0x20000))
                            if not (mine_post or reply_me):
                                continue
                            lid_i = int(lid)
                            ct_i = int(ct or 0)
                            if fi is not None:
                                target_label = "你" if fi[0] == owner else _clean_label(contacts.get(fi[0], (fi[0], None))[0], fi[0], 40)
                                flabel = f"{target_label}的「{fi[1]}」"
                            else:
                                flabel = "你的动态" if mine_post else "一条动态"
                            if typ == 1:
                                body = f"赞了{flabel}"
                            elif reply_me:
                                body = f"在{flabel}回复你：{_b2s(content)}"
                            else:
                                body = f"评论了{flabel}：{_b2s(content)}"
                            author_lbl = _clean_label(contacts.get(username, (None, None))[0] or _b2s(nick) or username, username, 128)
                            dt = _safe_epoch_dt(ct_i)
                            max_sns_pos = lid_i if max_sns_pos is None else max(max_sns_pos, lid_i)
                            records.append(
                                Record(
                                    kind="interaction",
                                    stream="sns",
                                    id=f"i:{lid_i}",
                                    actor_id=username,
                                    author=author_lbl,
                                    created_at=dt,
                                    order=ct_i * 1000 + lid_i,
                                    content=_clean_text(body, 16384),
                                    recipient_id=owner,
                                    first_available_at=dt,
                                    read_position=lid_i,
                                    author_avatar_url=peer_avatar,
                                )
                            )
                finally:
                    con.close()

        if missing_voices:
            self._enqueue_voices(missing_voices)
        complete_through: dict[ProgressKey, int] = {}
        if max_msg_pos is not None:
            complete_through[(s_key, "message", "msg")] = max_msg_pos
        if max_sns_pos is not None:
            complete_through[(s_key, "interaction", "sns")] = max_sns_pos

        return Snapshot(
            account_key=account_key,
            revision=rev,
            owner_id=owner,
            sessions=(session,),
            records=tuple(records),
            complete_through=complete_through,
            inventory_complete=inv_ok,
            max_self_seq=max_self_seq,
            max_self_ts=_safe_epoch_dt(max_self_ts) if max_self_ts is not None else None,
        )

    def _fetch_finder_img_sync(self, target: _MediaTarget) -> tuple[str, bytes]:
        u = target.url
        if not u.startswith("https://") or not _SNS_HOSTS.match(u):
            raise BridgeError("denied")
        req = urllib.request.Request(u, headers={"User-Agent": "MicroMessenger"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(_SNS_IMG_MAX + 1)
        if len(raw) > _SNS_IMG_MAX:
            raise BridgeError("unavailable")
        mime = _sniff_image(raw)
        if not mime:
            raise BridgeError("unavailable")
        return mime, raw

    def _fetch_media_bytes_sync(self, target: _MediaTarget) -> bytes:
        if target.kind == "sns_finder_img":
            return self._fetch_finder_img_sync(target)[1]
        if target.kind == "img_dat":
            p = Path(target.path)
            if not p.is_file() or not p.resolve().is_relative_to(self._account_dir.resolve()):
                raise BridgeError("not_found")
            st = p.stat()
            raw = self._decrypt_img_bytes(p.read_bytes())
            if _sniff_image(raw):
                if len(raw) > _IMG_MAX:
                    raise BridgeError("unavailable")
                return raw
            if raw[:4] == b"wxgf" and self._wxgf_python:
                return self._decode_wxgf_sync((str(p), st.st_mtime_ns, st.st_size), raw)
            raise BridgeError("unavailable")
        if target.kind == "video_thumb":
            p = Path(target.path)
            if not p.is_file() or not p.resolve().is_relative_to(self._account_dir.resolve()):
                raise BridgeError("not_found")
            raw = p.read_bytes()
            if not _sniff_image(raw) or len(raw) > _IMG_MAX:
                raise BridgeError("unavailable")
            return raw
        if target.kind == "sticker_url":
            if not _STICKER_HOSTS.match(target.url):
                raise BridgeError("denied")
            req = urllib.request.Request(target.url, headers={"User-Agent": "MicroMessenger"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read(_STICKER_MAX + 1)
            if len(raw) > _STICKER_MAX or not _sniff_image(raw):
                raise BridgeError("unavailable")
            return raw
        if target.kind == "sns_video":
            u = target.video_url
            if not _SNS_HOSTS.match(u):
                raise BridgeError("denied")
            at = target.video_attrs or {}
            if at.get("token"):
                u = u + ("&" if "?" in u else "?") + f"token={at['token']}&idx={at.get('enc_idx') or '1'}"
            elif "token=" not in u:
                raise BridgeError("unavailable")
            req = urllib.request.Request(u, headers={"User-Agent": "MicroMessenger"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read(_VIDEO_MAX + 1)
            if len(raw) > _VIDEO_MAX:
                raise BridgeError("unavailable")
            if raw[4:8] == b"ftyp":
                return raw
            try:
                from timeline import wx_isaac64  # bundled pure-python keystream helper
            except ImportError:
                import wx_isaac64

            n = min(_VIDEO_ENC_LEN, len(raw))
            for seed in dict.fromkeys((at.get("key"), target.enc)):
                if seed and str(seed).isdigit():
                    ks = wx_isaac64.keystream(int(seed), n)
                    dec = bytes(a ^ b for a, b in zip(raw[:n], ks)) + raw[n:]
                    if dec[4:8] == b"ftyp":
                        return dec
            raise BridgeError("unavailable")
        if target.kind == "sns_media":
            u = target.url
            if not _SNS_HOSTS.match(u):
                raise BridgeError("denied")
            at = target.attrs or {}
            if at.get("token"):
                u = u + ("&" if "?" in u else "?") + f"token={at['token']}&idx={at.get('enc_idx') or '1'}"
            elif "token=" not in u:
                raise BridgeError("unavailable")
            req = urllib.request.Request(u, headers={"User-Agent": "MicroMessenger"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read(_SNS_IMG_MAX + 1)
            if len(raw) > _SNS_IMG_MAX:
                raise BridgeError("unavailable")
            if _sniff_image(raw):
                return raw
            try:
                from timeline import wx_isaac64  # bundled pure-python keystream helper
            except ImportError:
                import wx_isaac64

            for seed in dict.fromkeys((at.get("key"), target.enc)):
                if seed and str(seed).isdigit():
                    ks = wx_isaac64.keystream(int(seed), len(raw))
                    dec = bytes(a ^ b for a, b in zip(raw, ks))
                    if _sniff_image(dec):
                        return dec
            raise BridgeError("unavailable")
        if target.kind == "sns_link_thumb":
            u = target.url
            if not _SNS_HOSTS.match(u):
                raise BridgeError("denied")
            at = target.attrs or {}
            candidates = []
            if at.get("token"):
                tok_u = u + ("&" if "?" in u else "?") + f"token={at['token']}&idx={at.get('enc_idx') or '1'}"
                candidates = [u, tok_u] if at.get("enc_idx") == "0" else [tok_u, u]
            else:
                candidates = [u]
            seeds = tuple(dict.fromkeys(s for s in (at.get("key"), target.enc) if s and str(s).isdigit() and int(s) > 0))
            for cand in candidates:
                try:
                    req = urllib.request.Request(cand, headers={"User-Agent": "MicroMessenger"})
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        raw = resp.read(_SNS_IMG_MAX + 1)
                except Exception:
                    continue
                if len(raw) > _SNS_IMG_MAX:
                    continue
                if _sniff_image(raw):
                    return raw
                if seeds:
                    try:
                        from timeline import wx_isaac64  # bundled pure-python keystream helper
                    except ImportError:
                        import wx_isaac64

                    for seed in seeds:
                        ks = wx_isaac64.keystream(int(seed), len(raw))
                        dec = bytes(a ^ b for a, b in zip(raw, ks))
                        if _sniff_image(dec):
                            return dec
            raise BridgeError("unavailable")
        raise BridgeError("not_found")

    async def identity(self) -> str:
        return self._account_key

    def _revision_sync(self) -> str:
        with self._refresh_lock:
            return self._sync_locked()

    async def revision(self, account_key: str) -> str:
        if account_key != self._account_key:
            raise BridgeError("denied")
        return await asyncio.to_thread(self._revision_sync)

    def _catalog_state_sync(self, account_key: str, min_since: datetime) -> CatalogState:
        with self._refresh_lock:
            cat, _diff, _rev = self._refresh_catalog_locked(account_key, min_since)
            assert cat is not None
            return cat

    def _refresh_catalog_sync(
        self, account_key: str, active_since: datetime | None,
    ) -> tuple[CatalogState | None, tuple[str, ...] | None, str]:
        with self._refresh_lock:
            return self._refresh_catalog_locked(account_key, active_since)

    async def catalog_state(self, account_key: str, min_since: datetime) -> CatalogState:
        return await asyncio.to_thread(self._catalog_state_sync, account_key, min_since)

    async def refresh_catalog(
        self, account_key: str, active_since: datetime | None,
    ) -> tuple[CatalogState | None, tuple[str, ...] | None, str]:
        return await asyncio.to_thread(self._refresh_catalog_sync, account_key, active_since)

    async def snapshot(self, account_key: str, timeline_id: str | None = None) -> Snapshot:
        if timeline_id is None:
            raise BridgeError("unavailable")
        return await asyncio.to_thread(self._snapshot_scoped_sync, account_key, timeline_id)

    async def scoped_index(self, account_key: str, timeline_id: str) -> tuple[Snapshot, str, dict[str, tuple[str, int]]]:
        return await asyncio.to_thread(self._scoped_index_sync, account_key, timeline_id)

    async def hydrate_records(
        self,
        account_key: str,
        timeline_id: str,
        record_keys: set[RecordKey],
        *,
        msg_loc: Mapping[str, tuple[str, int]] | None = None,
        expected_sig: str | None = None,
    ) -> Snapshot:
        return await asyncio.to_thread(
            self._hydrate_records_sync, account_key, timeline_id, record_keys, msg_loc=msg_loc, expected_sig=expected_sig,
        )

    @asynccontextmanager
    async def open_media(
        self, account_key: str, session: SessionKey, record: RecordKey, attachment_id: str
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        if account_key != self._account_key:
            raise BridgeError("denied")
        with self._lock:
            target = self._media_index.get((session, record, attachment_id))
        if target is None:
            tid = wx_timeline_id(account_key, session)
            await self.hydrate_records(account_key, tid, {record})
            with self._lock:
                target = self._media_index.get((session, record, attachment_id))
        if target is None:
            raise BridgeError("not_found")
        if target.kind == "video_mp4":
            p = Path(target.path)
            if not p.is_file() or not p.resolve().is_relative_to(self._account_dir.resolve()):
                raise BridgeError("not_found")
            st = p.stat()
            if st.st_size < 12 or st.st_size > _VIDEO_MAX:
                raise BridgeError("unavailable")

            async def file_chunks() -> AsyncIterator[bytes]:
                fp = await asyncio.to_thread(p.open, "rb")
                try:
                    head = await asyncio.to_thread(fp.read, _CHUNK)
                    if len(head) < 12 or head[4:8] != b"ftyp":
                        raise BridgeError("unavailable")
                    yield head
                    while True:
                        buf = await asyncio.to_thread(fp.read, _CHUNK)
                        if not buf:
                            break
                        yield buf
                finally:
                    fp.close()

            yield file_chunks()
            return
        data = await asyncio.to_thread(self._fetch_media_bytes_sync, target)

        async def chunks() -> AsyncIterator[bytes]:
            for offset in range(0, len(data), _CHUNK):
                yield data[offset : offset + _CHUNK]

        yield chunks()

    def _sns_like_target_sync(self, account_key: str, session: SessionKey, record_key: RecordKey) -> dict:
        if account_key != self._account_key:
            raise BridgeError("denied")
        if (
            not isinstance(session, tuple)
            or len(session) != 2
            or type(session[0]) is not bool
            or session[0]
            or not isinstance(session[1], str)
            or not session[1]
        ):
            raise BridgeError("not_found")
        if not isinstance(record_key, tuple) or len(record_key) != 3 or record_key[0] != "post" or record_key[1] != "sns":
            raise BridgeError("not_found")
        try:
            feed_tid = int(record_key[2])
        except ValueError:
            raise BridgeError("not_found") from None
        username = session[1]
        with self._refresh_lock:
            self._ensure_loaded_locked()
            contacts = self._contacts
        display_name = _clean_label(contacts.get(username, (username, None))[0], username, 128)
        sns_p = self._plain_dir / "sns.db"
        if not sns_p.exists():
            raise BridgeError("not_found")
        con = self._ro_conn("sns.db")
        con.text_factory = bytes
        try:
            row = con.execute(
                "select user_name, content from SnsTimeLine where tid = ?",
                (feed_tid,),
            ).fetchone()
        finally:
            con.close()
        if not row or _b2s(row[0]) != username:
            raise BridgeError("not_found")
        xs = _b2s(row[1])
        m_like = re.search(r"<like_flag>(\d)</like_flag>", xs)
        liked = (m_like.group(1) == "1") if m_like else None
        summary = _sns_summary(xs)
        is_link = summary.startswith("[链接] ")
        match_txt = summary[len("[链接] ") :].strip() if is_link else summary
        locatable = bool(match_txt and (is_link or not summary.startswith("[")))
        return {
            "chatId": username,
            "displayName": display_name,
            "feedTid": str(feed_tid),
            "feedSummary": summary,
            "liked": liked,
            "locatable": locatable,
        }

    async def sns_like_target(self, account_key: str, session: SessionKey, record_key: RecordKey) -> dict:
        """Read-only lookup of a Moments post's like state and OCR match metadata."""
        return await asyncio.to_thread(self._sns_like_target_sync, account_key, session, record_key)

    async def local_avatar_versions(self, account_key: str) -> dict[SessionKey, int]:
        """Return {session_key: update_time_int} for active URL-less sessions present in head_image.db."""
        return await asyncio.to_thread(self._local_avatar_versions_sync, account_key)

    @asynccontextmanager
    async def open_avatar(
        self, account_key: str, session: SessionKey, avatar_version: int
    ) -> AsyncIterator[tuple[str, AsyncIterator[bytes]]]:
        """Recheck account, active URL-less session and version; yield (mime_type, chunks) from head_image.db."""
        mime, data = await asyncio.to_thread(self._read_avatar_sync, account_key, session, avatar_version)

        async def chunks() -> AsyncIterator[bytes]:
            for offset in range(0, len(data), _CHUNK):
                yield data[offset : offset + _CHUNK]

        yield mime, chunks()


def create_reader() -> WeChatReader:
    return WeChatReader()
