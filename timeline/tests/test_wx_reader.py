"""Unit tests for wx_reader.py migrated from groupchat-bridge."""
import asyncio
import hashlib
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from timeline_bridge import BridgeError, request_params, result_payload
from wechat import WeChatAdapter, timeline_id
from wechat.adapter import SAFE_MAX


def media_address(tid, entry, ref):
    address = {"timelineId": tid, "entryId": entry["id"],
               "mediaId": hashlib.sha256(ref.encode("utf-8")).hexdigest()[:24]}
    request_params("readMedia", address)
    return address


class WxReaderTests(unittest.IsolatedAsyncioTestCase):
    def test_wx_reader_finder_feed_cover_and_duration(self):
        import sys
        from pathlib import Path
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from timeline import wx_reader
        xml = (
            '<TimelineObject><ContentObject><type>28</type><finderFeed>'
            '<nickname>测试号</nickname><desc>一条视频号分享</desc>'
            '<mediaList><media>'
            '<coverUrl>https://wxapp.tc.qq.com/251/20304/stodownload?encfilekey=abc&amp;token=xyz</coverUrl>'
            '<thumbUrl>https://wxapp.tc.qq.com/251/20304/thumb?token=xyz</thumbUrl>'
            '<videoPlayDuration>1742</videoPlayDuration>'
            '</media></mediaList></finderFeed></ContentObject></TimelineObject>'
        )
        parsed = wx_reader._parse_sns_post(xml)
        self.assertEqual(parsed['body'], '[视频号] 测试号 (29:02)：一条视频号分享')
        self.assertEqual(len(parsed['medias']), 1)
        self.assertFalse(parsed['medias'][0]['video'])
        self.assertTrue(parsed['medias'][0]['url'].startswith('https://wxapp.tc.qq.com/'))
        self.assertIn('token=xyz', parsed['medias'][0]['url'])
        self.assertEqual(wx_reader._fmt_duration('35'), '0:35')
        self.assertEqual(wx_reader._fmt_duration('3661'), '1:01:01')
        self.assertIsNone(wx_reader._SNS_HOSTS.match('https://evil.example.com/x.jpg'))
        self.assertIsNone(wx_reader._SNS_HOSTS.match('https://other.tc.qq.com/x.jpg'))
        bad_xml = xml.replace('https://wxapp.tc.qq.com/', 'https://evil.example.com/')
        self.assertEqual(wx_reader._parse_sns_post(bad_xml)['medias'], [])

    async def test_wx_reader_incremental_sqlite_edge_cases(self):
        import os, sqlite3, tempfile
        from pathlib import Path
        from timeline import wx_reader as wxr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "plain"
            plain.mkdir(mode=0o700)
            ddir = root / "wx" / "wxid_self_1" / "db_storage"
            ddir.mkdir(parents=True)
            cfg = root / "wechat.json"
            keys = root / "keys.json"
            keys.write_text(json.dumps({"wxid": "wxid_self_1", "keys_by_db": {
                "session/session.db": "00" * 32,
                "contact/contact.db": "00" * 32,
                "message/message_0.db": "00" * 32,
                "sns/sns.db": "00" * 32,
            }}), encoding="utf-8")
            cfg.write_text(json.dumps({
                "wxid": "wxid_self_1", "selfId": "wxid_self", "wechatDataDir": str(root / "wx"), "dbKeysFile": str(keys),
            }), encoding="utf-8")

            def init_contact():
                c = sqlite3.connect(plain / "contact.db")
                c.execute("CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT, flag INT, chat_room_notify INT)")
                c.execute("CREATE TABLE stranger(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT)")
                c.executemany("INSERT INTO contact VALUES(?,?,?,?,?,?,?)", [
                    ("peer1", "Peer One", "", "", "", 0, 1),
                    ("peer2", "Peer Two", "", "", "", 0, 1),
                    ("filehelper", "File Helper", "", "", "", 0, 1),
                ])
                c.commit(); c.close()

            def init_session():
                c = sqlite3.connect(plain / "session.db")
                c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, last_timestamp INT, last_msg_type INT, last_msg_sub_type INT, last_msg_sender TEXT, last_sender_display_name TEXT)")
                c.executemany("INSERT INTO SessionTable VALUES(?,?,?,?,?,?,?)", [
                    ("peer1", "hi", 1000, 1, 0, "peer1", ""),
                    ("peer2", "yo", 1000, 1, 0, "peer2", ""),
                    ("filehelper", "note", 1000, 1, 0, "wxid_self", ""),
                ])
                c.commit(); c.close()

            def tbl_for(u):
                return "Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()

            def init_msg0():
                c = sqlite3.connect(plain / "message_0.db")
                c.execute("CREATE TABLE Name2Id(user_name TEXT)")
                c.executemany("INSERT INTO Name2Id(user_name) VALUES(?)", [("wxid_self",), ("peer1",), ("peer2",)])
                for u in ("peer1", "peer2", "filehelper"):
                    c.execute(f"CREATE TABLE {tbl_for(u)}(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT, create_time INT, message_content TEXT, WCDB_CT_message_content INT)")
                # peer1: normal message (seq=100) + unsafe sort_seq (> SAFE_MAX)
                c.execute(f"INSERT INTO {tbl_for('peer1')} VALUES(1, 501, 1, 100, 2, 1000, 'm1', 0)")
                c.execute(f"INSERT INTO {tbl_for('peer1')} VALUES(2, 0, 1, ?, 2, 1010, 'm2', 0)", (SAFE_MAX + 5,))
                # peer2: normal message
                c.execute(f"INSERT INTO {tbl_for('peer2')} VALUES(1, 601, 1, 200, 3, 1000, 'p2', 0)")
                # filehelper: self message must be excluded
                c.execute(f"INSERT INTO {tbl_for('filehelper')} VALUES(1, 701, 1, 300, 1, 2000, 'self', 0)")
                c.commit(); c.close()

            def init_sns():
                c = sqlite3.connect(plain / "sns.db")
                c.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT, pack_info_buf TEXT)")
                c.execute("CREATE TABLE SnsMessage_tmp3(local_id INTEGER PRIMARY KEY, create_time INT, type INT, feed_id INT, from_username TEXT, serialized_ref_buf BLOB, del_status INT, comment_flag INT, content TEXT)")
                c.execute("INSERT INTO SnsTimeLine VALUES(11, 'peer1', '<TimelineObject><username>peer1</username><createTime>1020</createTime><contentDesc>hi</contentDesc><like_flag>0</like_flag></TimelineObject>', '')")
                c.execute("INSERT INTO SnsMessage_tmp3 VALUES(1, 1030, 1, 0, 'peer2', NULL, 0, 131072, '')")
                c.commit(); c.close()

            init_contact(); init_session(); init_msg0(); init_sns()
            reader = wxr.WeChatReader(config_path=cfg, plain_dir=plain)
            reader._inventory_ok = True
            rev_seq = [1]
            reader._sync_locked = lambda: f"rev-{rev_seq[0]}"
            adapter = WeChatAdapter(reader, poll_interval=0.01)

            since_iso = datetime.fromtimestamp(900, tz=timezone.utc).isoformat()
            t_p1 = timeline_id(reader._account_key, (False, "peer1"))
            t_p2 = timeline_id(reader._account_key, (False, "peer2"))
            t_fh = timeline_id(reader._account_key, (False, "filehelper"))
            res = await adapter.list_timelines({"since": since_iso, "readWatermarks": {}, "page": {"limit": 50, "archived": False}})
            rows = {r["timelineId"]: r for r in res["items"]}
            # filehelper self msg excluded -> NO_ACTIVITY & 0 unread
            self.assertEqual(rows[t_fh]["unreadCount"], 0)
            self.assertEqual(rows[t_fh]["lastActivityAt"], "1970-01-01T00:00:00.000000Z")
            # peer1 has 2 unread; with a watermark on msg stream, unsafe sort_seq triggers dotOnly=True
            self.assertEqual(rows[t_p1]["unreadCount"], 2)
            mk_p1 = next(iter(adapter._catalog.sessions[t_p1].tails[("message", "msg")][:1]))
            res_dot = await adapter.list_timelines({"since": since_iso, "readWatermarks": {t_p1: {mk_p1: 50}}, "page": {"limit": 50, "archived": False}})
            r_p1_dot = {r["timelineId"]: r for r in res_dot["items"]}[t_p1]
            self.assertTrue(r_p1_dot["dotOnly"])
            # peer2 has 1 msg + 1 SNS interaction = 2 unread
            self.assertEqual(rows[t_p2]["unreadCount"], 2)

            # scoped_index sig matches CatalogState sig bit-for-bit, and hydrate_records(msg_loc=None) works!
            snap_idx, sess_sig, msg_loc = await reader.scoped_index(reader._account_key, t_p1)
            self.assertEqual(sess_sig, adapter._catalog.sessions[t_p1].sig)
            h8 = tbl_for("peer1")[4:12]
            hyd = await reader.hydrate_records(reader._account_key, t_p1, {("message", "msg", f"{h8}:s:501"), ("message", "msg", f"{h8}:l:1010:2")})
            self.assertEqual(sorted(r.content for r in hyd.records), ["m1", "m2"])

            # Mutate ONLY peer2 table in message_0.db -> diff == (t_p2,), peer1 sig unchanged!
            old_p1_sig = adapter._catalog.sessions[t_p1].sig
            c = sqlite3.connect(plain / "message_0.db")
            c.execute(f"INSERT INTO {tbl_for('peer2')} VALUES(2, 602, 1, 201, 3, 1040, 'p2-new', 0)")
            c.commit(); c.close()
            st = (plain / "message_0.db").stat()
            os.utime(plain / "message_0.db", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            rev_seq[0] += 1
            cat2, diff2, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
            self.assertEqual(diff2, (t_p2,))
            self.assertEqual(cat2.sessions[t_p1].sig, old_p1_sig)
            self.assertEqual(sum(len(e) for _k, e in cat2.sessions[t_p2].tails.values()), 3)

            # Toggle like_flag on peer1's SNS post -> only t_p1 sig changes, contact.db untouched!
            c_sig_before = reader._contact_sig
            c = sqlite3.connect(plain / "sns.db")
            c.execute("UPDATE SnsTimeLine SET content='<TimelineObject><username>peer1</username><createTime>1020</createTime><contentDesc>hi</contentDesc><like_flag>1</like_flag></TimelineObject>' WHERE tid=11")
            c.commit(); c.close()
            st = (plain / "sns.db").stat()
            os.utime(plain / "sns.db", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            rev_seq[0] += 1
            cat3, diff3, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
            self.assertEqual(diff3, (t_p1,))
            self.assertNotEqual(cat3.sessions[t_p1].sig, old_p1_sig)
            self.assertEqual(reader._contact_sig, c_sig_before)

    async def test_unified_self_read_clears_messages_and_earlier_interactions(self):
        import os, sqlite3, tempfile
        from pathlib import Path
        from timeline import wx_reader as wxr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "plain"
            plain.mkdir(mode=0o700)
            ddir = root / "wx" / "wxid_self_1" / "db_storage"
            ddir.mkdir(parents=True)
            cfg = root / "wechat.json"
            keys = root / "keys.json"
            keys.write_text(json.dumps({"wxid": "wxid_self_1", "keys_by_db": {
                "session/session.db": "00" * 32,
                "contact/contact.db": "00" * 32,
                "message/message_0.db": "00" * 32,
                "sns/sns.db": "00" * 32,
            }}), encoding="utf-8")
            cfg.write_text(json.dumps({
                "wxid": "wxid_self_1", "selfId": "wxid_self", "wechatDataDir": str(root / "wx"), "dbKeysFile": str(keys),
            }), encoding="utf-8")

            def tbl_for(u):
                return "Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()

            c = sqlite3.connect(plain / "contact.db")
            c.execute("CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT, flag INT, chat_room_notify INT)")
            c.execute("CREATE TABLE stranger(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT)")
            c.executemany("INSERT INTO contact VALUES(?,?,?,?,?,?,?)", [
                ("peer1", "Peer One", "", "", "", 0, 1),
                ("grp1@chatroom", "Group One", "", "", "", 0, 1),
            ])
            c.commit(); c.close()

            c = sqlite3.connect(plain / "session.db")
            c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, last_timestamp INT, last_msg_type INT, last_msg_sub_type INT, last_msg_sender TEXT, last_sender_display_name TEXT)")
            c.executemany("INSERT INTO SessionTable VALUES(?,?,?,?,?,?,?)", [
                ("peer1", "hi", 1500, 1, 0, "peer1", ""),
                ("grp1@chatroom", "yo", 1500, 1, 0, "peer1", "Peer One"),
            ])
            c.commit(); c.close()

            c = sqlite3.connect(plain / "message_0.db")
            c.execute("CREATE TABLE Name2Id(user_name TEXT)")
            c.executemany("INSERT INTO Name2Id(user_name) VALUES(?)", [("wxid_self",), ("peer1",)])
            for u in ("peer1", "grp1@chatroom"):
                c.execute(
                    f"CREATE TABLE {tbl_for(u)}(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT, create_time INT, status INT, message_content TEXT, WCDB_CT_message_content INT)"
                )
            # peer1:
            # - incoming seq=100, ts=1000 (cleared by self seq=200)
            # - valid self seq=200, ts=1200 (svrid=900, status=3)
            # - ignored self anchors: system(10000), recall(10002), svrid=0, status=5
            # - incoming seq=300, ts=1300 (remains unread!)
            c.executemany(f"INSERT INTO {tbl_for('peer1')} VALUES(?,?,?,?,?,?,?,?,?)", [
                (1, 501, 1, 100, 2, 1000, 3, "in-old", 0),
                (2, 900, 1, 200, 1, 1200, 3, "self-ok", 0),
                (3, 901, 10000, 999, 1, 1900, 4, "sys", 0),
                (4, 902, 10002, 999, 1, 1900, 2, "recall", 0),
                (5, 0, 1, 999, 1, 1900, 0, "unsent", 0),
                (6, 903, 1, 999, 1, 1900, 5, "failed", 0),
                (7, 502, 1, 300, 2, 1300, 3, "in-new", 0),
            ])
            # grp1@chatroom:
            # - incoming seq=100, ts=1000 (cleared by self seq=250)
            # - valid self seq=250, ts=1250 (svrid=910, status=2)
            # - incoming seq=350, ts=1350 (unread)
            c.executemany(f"INSERT INTO {tbl_for('grp1@chatroom')} VALUES(?,?,?,?,?,?,?,?,?)", [
                (1, 601, 1, 100, 2, 1000, 3, "g-old", 0),
                (2, 910, 1, 250, 1, 1250, 2, "g-self", 0),
                (3, 602, 1, 350, 2, 1350, 3, "g-new", 0),
            ])
            c.commit(); c.close()

            c = sqlite3.connect(plain / "sns.db")
            c.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT, pack_info_buf TEXT)")
            c.execute("CREATE TABLE SnsMessage_tmp3(local_id INTEGER PRIMARY KEY, create_time INT, type INT, feed_id INT, from_username TEXT, from_nickname TEXT, serialized_ref_buf BLOB, del_status INT, comment_flag INT, content TEXT)")
            # SNS interactions from peer1:
            # - lid=1, ts=1100 (< 1200 -> cleared!)
            # - lid=2, ts=1200 (== 1200 -> stays unread, avoids same-second false clear!)
            # - lid=3, ts=1250 (> 1200 -> stays unread!)
            c.executemany("INSERT INTO SnsMessage_tmp3 VALUES(?,?,?,?,?,?,?,?,?,?)", [
                (1, 1100, 1, 0, "peer1", "Peer", None, 0, 131072, ""),
                (2, 1200, 1, 0, "peer1", "Peer", None, 0, 131072, ""),
                (3, 1250, 2, 0, "peer1", "Peer", None, 0, 131072, "nice"),
            ])
            c.commit(); c.close()

            reader = wxr.WeChatReader(config_path=cfg, plain_dir=plain)
            reader._inventory_ok = True
            rev_seq = [1]
            reader._sync_locked = lambda: f"rev-{rev_seq[0]}"
            adapter = WeChatAdapter(reader, poll_interval=0.01)

            since_iso = datetime.fromtimestamp(900, tz=timezone.utc).isoformat()
            t_p1 = timeline_id(reader._account_key, (False, "peer1"))
            t_g1 = timeline_id(reader._account_key, (True, "grp1@chatroom"))

            # Cold read_timeline(since=...) BEFORE list_timelines matches catalog row exactly!
            cold_detail = await adapter.read_timeline({"timelineId": t_p1, "since": since_iso})
            self.assertEqual(cold_detail["row"]["unreadCount"], 3)  # 1 new msg + 2 sns (>= 1200)

            res = await adapter.list_timelines({"since": since_iso, "readWatermarks": {}, "page": {"limit": 50, "archived": False}})
            rows = {r["timelineId"]: r for r in res["items"]}
            self.assertEqual(rows[t_p1], cold_detail["row"])
            self.assertEqual(rows[t_g1]["unreadCount"], 1)  # 1 new group msg

            # Saved Teams watermark on SNS lid=2 clears lid=2 while keeping lid=3 and new msg
            mk_sns = adapter._catalog.sessions[t_p1].tails[("interaction", "sns")][0]
            res_wm = await adapter.list_timelines({"since": since_iso, "readWatermarks": {t_p1: {mk_sns: 2}}, "page": {"limit": 50, "archived": False}})
            self.assertEqual({r["timelineId"]: r for r in res_wm["items"]}[t_p1]["unreadCount"], 2)

            # New valid self message synced from phone clears both messages and earlier SNS interactions
            old_g1_sig = adapter._catalog.sessions[t_g1].sig
            c = sqlite3.connect(plain / "message_0.db")
            c.execute(f"INSERT INTO {tbl_for('peer1')} VALUES(8, 950, 1, 400, 1, 1400, 3, 'phone-reply', 0)")
            c.commit(); c.close()
            st = (plain / "message_0.db").stat()
            os.utime(plain / "message_0.db", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            rev_seq[0] += 1
            cat2, diff2, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
            self.assertEqual(diff2, (t_p1,))
            self.assertEqual(cat2.sessions[t_g1].sig, old_g1_sig)
            adapter._catalog = cat2
            res_after = await adapter.list_timelines({"since": since_iso, "readWatermarks": {}, "page": {"limit": 50, "archived": False}})
            self.assertEqual({r["timelineId"]: r for r in res_after["items"]}[t_p1]["unreadCount"], 0)
            meta = await adapter.read_timeline({"timelineId": t_p1, "since": since_iso, "metadataOnly": True})
            self.assertEqual(meta["row"]["unreadCount"], 0)

    async def test_wx_reader_finder_card_parsing_dedup_and_media_fence(self):
        import io, sqlite3, tempfile
        from timeline import wx_reader as wxr
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "plain"
            plain.mkdir(mode=0o700)
            ddir = root / "wx" / "wxid_self_1" / "db_storage"
            ddir.mkdir(parents=True)
            cfg = root / "wechat.json"
            keys = root / "keys.json"
            keys.write_text(json.dumps({"wxid": "wxid_self_1", "keys_by_db": {
                "session/session.db": "00" * 32,
                "contact/contact.db": "00" * 32,
                "message/message_0.db": "00" * 32,
                "sns/sns.db": "00" * 32,
            }}), encoding="utf-8")
            cfg.write_text(json.dumps({
                "wxid": "wxid_self_1", "selfId": "wxid_self", "wechatDataDir": str(root / "wx"), "dbKeysFile": str(keys),
            }), encoding="utf-8")

            c = sqlite3.connect(plain / "contact.db")
            c.execute("CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT, flag INT, chat_room_notify INT)")
            c.execute("CREATE TABLE stranger(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT)")
            c.execute("INSERT INTO contact VALUES('peer1', '林安', '', '', '', 0, 1)")
            c.commit(); c.close()

            c = sqlite3.connect(plain / "session.db")
            c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, last_timestamp INT, last_msg_type INT, last_msg_sub_type INT, last_msg_sender TEXT, last_sender_display_name TEXT)")
            c.execute("INSERT INTO SessionTable VALUES('peer1', '', 1000, 1, 0, 'peer1', '')")
            c.commit(); c.close()

            c = sqlite3.connect(plain / "message_0.db")
            c.execute("CREATE TABLE Name2Id(user_name TEXT)")
            c.execute("INSERT INTO Name2Id(user_name) VALUES('wxid_self')")
            c.commit(); c.close()

            posts = [
                # 1. Video with friend caption, verified=1, portrait, http cover/avatar, stray co_title/url/media/location
                (101, "peer1", """<TimelineObject><username>peer1</username><createTime>1001</createTime>
                    <contentDesc>好友原配文</contentDesc><like_flag>0</like_flag>
                    <location poiName="某地"/>
                    <ContentObject><type>7</type><title>占位标题</title><contentUrl>https://support.weixin.qq.com/update/</contentUrl>
                    <mediaList><media><type>2</type><url>https://wxapp.tc.qq.com/stray.jpg</url></media></mediaList>
                    <finderFeed><nickname>山野\n手记\u202e</nickname><desc>雪线日出\t记录</desc><authIconType>1</authIconType>
                    <avatar>http://wx.qlogo.cn/mmhead/avatar1</avatar>
                    <mediaList><media><mediaType>4</mediaType><videoPlayDuration>85</videoPlayDuration>
                    <width>1080</width><height>1920</height>
                    <thumbUrl>http://wxapp.tc.qq.com/cover1?token=abc</thumbUrl></media></mediaList>
                    </finderFeed></ContentObject></TimelineObject>"""),
                # 2. Pure forward, duplicate-ignored when desc present, unverified, missing duration/cover/avatar
                (102, "peer1", """<TimelineObject><username>peer1</username><createTime>1002</createTime>
                    <contentDesc></contentDesc><like_flag>0</like_flag>
                    <ContentObject><finderFeed><nickname>山野漫谈</nickname><desc>无封面视频</desc><authIconType>0</authIconType>
                    <mediaList><media><mediaType>4</mediaType><width>1920</width><height>1080</height></media></mediaList>
                    </finderFeed></ContentObject></TimelineObject>"""),
                # 3. Dedup: friend contentDesc equals finder desc -> keep content, omit description
                (103, "peer1", """<TimelineObject><username>peer1</username><createTime>1003</createTime>
                    <contentDesc>同一句文案</contentDesc><like_flag>0</like_flag>
                    <ContentObject><finderFeed><nickname>同文号</nickname><desc>同一句文案</desc><authIconType>2</authIconType>
                    <mediaList><media><mediaType>4</mediaType><width>1080</width><height>1080</height>
                    <thumbUrl>https://finder.video.qq.com/cover3</thumbUrl></media></mediaList>
                    </finderFeed></ContentObject></TimelineObject>"""),
                # 4. Image finder with float dims, mediaCount=6, tokenless cover
                (104, "peer1", """<TimelineObject><username>peer1</username><createTime>1004</createTime>
                    <contentDesc></contentDesc><like_flag>0</like_flag>
                    <ContentObject><finderFeed><nickname>山间画报</nickname><mediaCount>6</mediaCount>
                    <mediaList><media><mediaType>2</mediaType><width>1080.0</width><height>1080.0</height>
                    <thumbUrl>http://wxapp.tc.qq.com/251/20304/stodownload?m=notok</thumbUrl></media></mediaList>
                    </finderFeed></ContentObject></TimelineObject>"""),
            ]
            c = sqlite3.connect(plain / "sns.db")
            c.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT, pack_info_buf TEXT)")
            c.execute("CREATE TABLE SnsMessage_tmp3(local_id INTEGER PRIMARY KEY, create_time INT, type INT, feed_id INT, from_username TEXT, from_nickname TEXT, serialized_ref_buf BLOB, del_status INT, comment_flag INT, content TEXT)")
            for tid_i, u, xml in posts:
                c.execute("INSERT INTO SnsTimeLine VALUES(?,?,?,?)", (tid_i, u, xml, ""))
            c.commit(); c.close()

            reader = wxr.WeChatReader(config_path=cfg, plain_dir=plain)
            reader._inventory_ok = True
            reader._sync_locked = lambda: "rev-finder"
            adapter = WeChatAdapter(reader, poll_interval=0.05)
            tid = timeline_id(reader._account_key, (False, "peer1"))
            page = await adapter.read_timeline({"timelineId": tid})
            result_payload("readTimeline", {"timelineId": tid}, page)
            items = page["items"]
            self.assertEqual(len(items), 4)
            i1, i2, i3, i4 = items

            # Verify no stray mediaRefs / linkCard / placeholder text
            for item in items:
                self.assertNotIn("mediaRefs", item)
                self.assertNotIn("linkCard", item)
                self.assertNotIn("[视频号]", item["content"])
                self.assertNotIn("support.weixin.qq.com", item["content"])
                self.assertNotIn("http", json.dumps(item["finderCard"]))

            self.assertEqual(i1["content"], "好友原配文")
            self.assertEqual(i1["finderCard"]["accountName"], "山野 手记")
            self.assertEqual(i1["finderCard"]["description"], "雪线日出 记录")
            self.assertIs(i1["finderCard"]["verified"], True)
            self.assertEqual(i1["finderCard"]["durationSeconds"], 85)
            self.assertEqual((i1["finderCard"]["width"], i1["finderCard"]["height"]), (1080, 1920))
            self.assertIn("coverRef", i1["finderCard"])
            self.assertIn("avatarRef", i1["finderCard"])

            self.assertEqual(i2["content"], "")
            self.assertNotIn("verified", i2["finderCard"])
            self.assertNotIn("durationSeconds", i2["finderCard"])
            self.assertNotIn("coverRef", i2["finderCard"])
            self.assertNotIn("avatarRef", i2["finderCard"])

            self.assertEqual(i3["content"], "同一句文案")
            self.assertNotIn("description", i3["finderCard"])
            self.assertIs(i3["finderCard"]["verified"], True)

            self.assertEqual(i4["content"], "")
            self.assertEqual(i4["finderCard"]["mediaKind"], "image")
            self.assertEqual(i4["finderCard"]["mediaCount"], 6)
            self.assertEqual((i4["finderCard"]["width"], i4["finderCard"]["height"]), (1080, 1080))
            self.assertIn("coverRef", i4["finderCard"])

            # range.entryIds and before pagination return identical fields and refs
            exact = await adapter.read_timeline({"timelineId": tid, "range": {"entryIds": [i4["id"], i1["id"]]}})
            result_payload("readTimeline", {"timelineId": tid, "range": {"entryIds": [i4["id"], i1["id"]]}}, exact)
            self.assertEqual(exact["items"], [i4, i1])
            earlier = await adapter.read_timeline({"timelineId": tid, "before": i4["id"]})
            self.assertEqual(earlier["items"], [i1, i2, i3])

            # readMedia verifies image/jpeg normalization & upgrades http:// -> https:// & accepts tokenless cover
            seen_urls = []
            jpeg = b"\xff\xd8\xff\xe0" + b"0" * 64

            class FakeResp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self, n=-1): return jpeg

            def fake_urlopen(req, timeout=15):
                seen_urls.append(req.full_url)
                return FakeResp()

            with patch("urllib.request.urlopen", fake_urlopen):
                for entry_obj, ref_key in ((i1, "coverRef"), (i1, "avatarRef"), (i4, "coverRef")):
                    addr = media_address(tid, entry_obj, entry_obj["finderCard"][ref_key])
                    media = await adapter.read_media(addr)
                    self.assertEqual(media.mime_type, "image/jpeg")
                    data = b"".join([ch async for ch in media.chunks])
                    self.assertEqual(data, jpeg)
            self.assertTrue(all(u.startswith("https://") for u in seen_urls))
            self.assertEqual(len(seen_urls), 3)

            # Cross-entry readMedia refused
            cross = media_address(tid, i2, i1["finderCard"]["coverRef"])
            with self.assertRaisesRegex(BridgeError, "not_found"):
                await adapter.read_media(cross)

            # Direct fetch rejects http:// and disallowed host
            with self.assertRaisesRegex(BridgeError, "denied"):
                reader._fetch_finder_img_sync(wxr._MediaTarget("sns_finder_img", url="http://wxapp.tc.qq.com/a"))
            with self.assertRaisesRegex(BridgeError, "denied"):
                reader._fetch_finder_img_sync(wxr._MediaTarget("sns_finder_img", url="https://evil.example/a.jpg"))

    def test_create_reader_respects_wechat_config_env(self):
        import os, tempfile
        from pathlib import Path
        from timeline import wx_reader as wxr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ddir = root / "wx" / "wxid_self_1" / "db_storage"
            ddir.mkdir(parents=True)
            plain = root / "plain"
            plain.mkdir(mode=0o700)
            keys = root / "keys.json"
            keys.write_text(json.dumps({"wxid": "wxid_self_1", "keys_by_db": {}}), encoding="utf-8")
            env_cfg = root / "env-wechat.config.json"
            env_cfg.write_text(json.dumps({
                "wxid": "wxid_self_1", "selfId": "wxid_self", "wechatDataDir": str(root / "wx"), "dbKeysFile": str(keys),
            }), encoding="utf-8")
            arg_cfg = root / "arg-wechat.config.json"
            arg_cfg.write_text(json.dumps({
                "wxid": "wxid_self_1", "selfId": "wxid_self", "wechatDataDir": str(root / "wx"), "dbKeysFile": str(keys),
            }), encoding="utf-8")
            fake_home = root / "home"
            fake_home.mkdir()
            with patch.dict(os.environ, {"WECHAT_CONFIG": str(env_cfg), "HOME": str(fake_home)}):
                reader = wxr.create_reader()
                self.assertEqual(reader._config_path, env_cfg)
                override = wxr.WeChatReader(config_path=arg_cfg, plain_dir=plain)
                self.assertEqual(override._config_path, arg_cfg)
            tilde_cfg = fake_home / "wechat.config.json"
            tilde_cfg.write_text(env_cfg.read_text(encoding="utf-8"), encoding="utf-8")
            with patch.dict(os.environ, {"WECHAT_CONFIG": "~/wechat.config.json", "HOME": str(fake_home)}):
                reader = wxr.create_reader()
                self.assertEqual(reader._config_path, tilde_cfg)

    async def test_inplace_self_anchor_updates_converge_catalog_and_hydrate(self):
        import os, sqlite3, tempfile
        from pathlib import Path
        from timeline import wx_reader as wxr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "plain"
            plain.mkdir(mode=0o700)
            ddir = root / "wx" / "wxid_self_1" / "db_storage"
            ddir.mkdir(parents=True)
            cfg = root / "wechat.json"
            keys = root / "keys.json"
            keys.write_text(json.dumps({"wxid": "wxid_self_1", "keys_by_db": {
                "session/session.db": "00" * 32,
                "contact/contact.db": "00" * 32,
                "message/message_0.db": "00" * 32,
            }}), encoding="utf-8")
            cfg.write_text(json.dumps({
                "wxid": "wxid_self_1", "selfId": "wxid_self", "wechatDataDir": str(root / "wx"), "dbKeysFile": str(keys),
            }), encoding="utf-8")

            def tbl_for(u):
                return "Msg_" + hashlib.md5(u.encode("utf-8")).hexdigest()

            c = sqlite3.connect(plain / "contact.db")
            c.execute("CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT, flag INT, chat_room_notify INT)")
            c.execute("CREATE TABLE stranger(username TEXT, remark TEXT, nick_name TEXT, small_head_url TEXT, big_head_url TEXT)")
            c.executemany("INSERT INTO contact VALUES(?,?,?,?,?,?,?)", [
                ("peer_status", "Peer Status", "", "", "", 0, 1),
                ("peer_nostatus", "Peer NoStatus", "", "", "", 0, 1),
                ("filehelper", "File Helper", "", "", "", 0, 1),
            ])
            c.commit(); c.close()

            c = sqlite3.connect(plain / "session.db")
            c.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, last_timestamp INT, last_msg_type INT, last_msg_sub_type INT, last_msg_sender TEXT, last_sender_display_name TEXT)")
            c.executemany("INSERT INTO SessionTable VALUES(?,?,?,?,?,?,?)", [
                ("peer_status", "hi", 1500, 1, 0, "peer_status", ""),
                ("peer_nostatus", "hi", 1500, 1, 0, "peer_nostatus", ""),
                ("filehelper", "note", 1500, 1, 0, "wxid_self", ""),
            ])
            c.commit(); c.close()

            c = sqlite3.connect(plain / "message_0.db")
            c.execute("CREATE TABLE Name2Id(user_name TEXT)")
            c.executemany("INSERT INTO Name2Id(user_name) VALUES(?)", [("wxid_self",), ("peer_status",), ("peer_nostatus",)])
            # Table WITH status column
            c.execute(
                f"CREATE TABLE {tbl_for('peer_status')}(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT, create_time INT, status INT, message_content TEXT, WCDB_CT_message_content INT)"
            )
            c.executemany(f"INSERT INTO {tbl_for('peer_status')} VALUES(?,?,?,?,?,?,?,?,?)", [
                (1, 501, 1, 100, 2, 1000, 3, "incoming-1", 0),
                # Self message initially written with server_id=0, status=0 (not yet a valid self anchor)
                (2, 0, 1, 200, 1, 1200, 0, "self-sending", 0),
            ])
            # Table WITHOUT status column
            c.execute(
                f"CREATE TABLE {tbl_for('peer_nostatus')}(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT, create_time INT, message_content TEXT, WCDB_CT_message_content INT)"
            )
            c.executemany(f"INSERT INTO {tbl_for('peer_nostatus')} VALUES(?,?,?,?,?,?,?,?)", [
                (1, 601, 1, 100, 3, 1000, "incoming-ns", 0),
                (2, 0, 1, 200, 1, 1200, "self-ns-sending", 0),
            ])
            # filehelper with self row (must stay excluded and match fingerprint)
            c.execute(
                f"CREATE TABLE {tbl_for('filehelper')}(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT, create_time INT, status INT, message_content TEXT, WCDB_CT_message_content INT)"
            )
            c.execute(f"INSERT INTO {tbl_for('filehelper')} VALUES(1, 701, 1, 300, 1, 1500, 2, 'self-fh', 0)")
            c.commit(); c.close()

            reader = wxr.WeChatReader(config_path=cfg, plain_dir=plain)
            reader._inventory_ok = True
            rev_seq = [1]
            reader._sync_locked = lambda: f"rev-{rev_seq[0]}"
            adapter = WeChatAdapter(reader, poll_interval=0.01)

            since_iso = datetime.fromtimestamp(900, tz=timezone.utc).isoformat()
            t_ps = timeline_id(reader._account_key, (False, "peer_status"))
            t_ns = timeline_id(reader._account_key, (False, "peer_nostatus"))

            def bump_msg0():
                st = (plain / "message_0.db").stat()
                os.utime(plain / "message_0.db", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
                rev_seq[0] += 1

            # Initial catalog build
            res0 = await adapter.list_timelines({"since": since_iso, "readWatermarks": {}, "page": {"limit": 50, "archived": False}})
            rows0 = {r["timelineId"]: r for r in res0["items"]}
            self.assertEqual(rows0[t_ps]["unreadCount"], 1)
            self.assertEqual(rows0[t_ns]["unreadCount"], 1)

            # Verify fingerprint parity (touching mtime without SQL mutation must NOT rescan any table)
            bump_msg0()
            with patch.object(reader, "_scan_msg_table_state", wraps=reader._scan_msg_table_state) as scan_spy:
                cat_noop, diff_noop, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
                self.assertEqual(diff_noop, ())
                self.assertEqual(scan_spy.call_count, 0)
                adapter._catalog = cat_noop

            # 1) In-place update: server_id 0 -> 950, status 0 -> 2 (count/max_lid/max_seq unchanged!)
            c = sqlite3.connect(plain / "message_0.db")
            c.execute(f"UPDATE {tbl_for('peer_status')} SET server_id=950, status=2 WHERE local_id=2")
            c.commit(); c.close()
            bump_msg0()
            cat1, diff1, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
            self.assertEqual(diff1, (t_ps,))
            adapter._catalog = cat1
            _snap1, idx_sig1, _loc1 = await reader.scoped_index(reader._account_key, t_ps)
            self.assertEqual(cat1.sessions[t_ps].sig, idx_sig1)
            page1 = await adapter.read_timeline({"timelineId": t_ps, "since": since_iso})
            self.assertEqual(page1["row"]["unreadCount"], 0)
            self.assertEqual([it["content"] for it in page1["items"]], ["incoming-1", "self-sending"])

            # 2) In-place update: status 2 -> 5 (failed) then 5 -> 2 (resent)
            c = sqlite3.connect(plain / "message_0.db")
            c.execute(f"UPDATE {tbl_for('peer_status')} SET status=5 WHERE local_id=2")
            c.commit(); c.close()
            bump_msg0()
            cat2, diff2, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
            self.assertEqual(diff2, (t_ps,))
            adapter._catalog = cat2
            _snap2, idx_sig2, _loc2 = await reader.scoped_index(reader._account_key, t_ps)
            self.assertEqual(cat2.sessions[t_ps].sig, idx_sig2)
            page2 = await adapter.read_timeline({"timelineId": t_ps, "since": since_iso})
            self.assertEqual(page2["row"]["unreadCount"], 1)

            c = sqlite3.connect(plain / "message_0.db")
            c.execute(f"UPDATE {tbl_for('peer_status')} SET status=2 WHERE local_id=2")
            c.commit(); c.close()
            bump_msg0()
            cat3, diff3, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
            self.assertEqual(diff3, (t_ps,))
            adapter._catalog = cat3
            page3 = await adapter.read_timeline({"timelineId": t_ps, "since": since_iso})
            self.assertEqual(page3["row"]["unreadCount"], 0)

            # 3) In-place recall: local_type 1 -> 10002 and 1 -> 10000 both invalidate self anchor
            for recall_type in (10002, 10000):
                c = sqlite3.connect(plain / "message_0.db")
                c.execute(f"UPDATE {tbl_for('peer_status')} SET local_type=? WHERE local_id=2", (recall_type,))
                c.commit(); c.close()
                bump_msg0()
                cat_r, diff_r, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
                self.assertEqual(diff_r, (t_ps,))
                adapter._catalog = cat_r
                _snap_r, idx_sig_r, _loc_r = await reader.scoped_index(reader._account_key, t_ps)
                self.assertEqual(cat_r.sessions[t_ps].sig, idx_sig_r)
                page_r = await adapter.read_timeline({"timelineId": t_ps, "since": since_iso})
                self.assertEqual(page_r["row"]["unreadCount"], 1)

                c = sqlite3.connect(plain / "message_0.db")
                c.execute(f"UPDATE {tbl_for('peer_status')} SET local_type=1 WHERE local_id=2")
                c.commit(); c.close()
                bump_msg0()
                cat4, diff4, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
                self.assertEqual(diff4, (t_ps,))
                adapter._catalog = cat4

            # 4) Table WITHOUT status column: server_id 0 -> 960 in-place update converges
            c = sqlite3.connect(plain / "message_0.db")
            c.execute(f"UPDATE {tbl_for('peer_nostatus')} SET server_id=960 WHERE local_id=2")
            c.commit(); c.close()
            bump_msg0()
            cat_ns, diff_ns, _ = await reader.refresh_catalog(reader._account_key, adapter._catalog.active_since)
            self.assertEqual(diff_ns, (t_ns,))
            adapter._catalog = cat_ns
            _snap_ns, idx_sig_ns, _loc_ns = await reader.scoped_index(reader._account_key, t_ns)
            self.assertEqual(cat_ns.sessions[t_ns].sig, idx_sig_ns)
            page_ns = await adapter.read_timeline({"timelineId": t_ns, "since": since_iso})
            self.assertEqual(page_ns["row"]["unreadCount"], 0)

            # 5) Hydrate disk-sig fallback:
            # 5a) Reverse race: DB updated in-place BEFORE refresh_catalog runs; read_timeline must succeed
            #     without throwing unavailable, AND subsequent refresh_catalog still emits diff=(t_ps,).
            stale_sig = adapter._catalog.sessions[t_ps].sig
            adapter._scoped_cache.clear()
            c = sqlite3.connect(plain / "message_0.db")
            c.execute(f"UPDATE {tbl_for('peer_status')} SET status=5 WHERE local_id=2")
            c.commit(); c.close()
            bump_msg0()
            page_race = await adapter.read_timeline({"timelineId": t_ps, "since": since_iso})
            self.assertEqual(page_race["row"]["unreadCount"], 1)
            self.assertEqual([it["content"] for it in page_race["items"]], ["incoming-1", "self-sending"])

            # Subsequent refresh_catalog still detects the change and emits diff=(t_ps,)
            cat_after_race, diff_after_race, _ = await reader.refresh_catalog(
                reader._account_key, adapter._catalog.active_since
            )
            self.assertEqual(diff_after_race, (t_ps,))
            self.assertNotEqual(cat_after_race.sessions[t_ps].sig, stale_sig)

            # 5b) Forward race: once catalog has moved on, hydrate_records with genuinely stale expected_sig
            #     still returns empty records and the current disk revision so caller retries.
            h8 = tbl_for("peer_status")[4:12]
            hyd_stale = await reader.hydrate_records(
                reader._account_key,
                t_ps,
                {("message", "msg", f"{h8}:s:501")},
                expected_sig=stale_sig,
            )
            self.assertEqual(hyd_stale.records, ())
            self.assertEqual(hyd_stale.revision, cat_after_race.sessions[t_ps].sig)

    def test_msg_table_fingerprint_parity_edge_cases(self):
        import sqlite3, tempfile
        from pathlib import Path
        from timeline import wx_reader as wxr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "plain"
            plain.mkdir(mode=0o700)
            ddir = root / "wx" / "wxid_self_1" / "db_storage"
            ddir.mkdir(parents=True)
            cfg = root / "wechat.json"
            keys = root / "keys.json"
            keys.write_text(json.dumps({"wxid": "wxid_self_1", "keys_by_db": {}}), encoding="utf-8")
            cfg.write_text(json.dumps({
                "wxid": "wxid_self_1", "selfId": "wxid_self", "wechatDataDir": str(root / "wx"), "dbKeysFile": str(keys),
            }), encoding="utf-8")
            reader = wxr.WeChatReader(config_path=cfg, plain_dir=plain)

            con = sqlite3.connect(":memory:")
            try:
                con.execute("CREATE TABLE Name2Id(user_name TEXT)")
                con.executemany("INSERT INTO Name2Id(user_name) VALUES(?)", [("wxid_self",), ("peer",), ("wxid_self",)])
                name_map = {rid: u for rid, u in con.execute("select rowid, user_name from Name2Id")}
                self_rids = tuple(rid for rid, u in name_map.items() if u == "wxid_self")
                self.assertEqual(len(self_rids), 2)

                # Empty table
                con.execute(
                    "CREATE TABLE Msg_empty(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT, create_time INT, status INT)"
                )
                fp_sql_e = reader._msg_table_fingerprint(con, "Msg_empty", self_rids, is_filehelper=False)
                fp_py_e, *_ = reader._scan_msg_table_state(
                    con, name_map, "Msg_empty", "peer", "wxid_self", 0, 0, include_voices=False
                )
                self.assertEqual(fp_sql_e, fp_py_e)

                # Multi-self-rid + NULLs + out-of-range sort_seq/create_time + high-32-bit local_type
                con.execute(
                    "CREATE TABLE Msg_edge(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT, create_time INT, status INT)"
                )
                con.executemany("INSERT INTO Msg_edge VALUES(?,?,?,?,?,?,?)", [
                    (1, 901, (2 << 32) | 10002, 500, 1, 1700000500, 2),  # high-32-bit recall -> invalid anchor
                    (2, 902, 1, SAFE_MAX + 10, 3, 1700000600, 2),        # unsafe sort_seq, valid ts (2nd self_rid)
                    (3, 903, 1, 300, 3, 10**15, 2),                      # overflow create_time, valid seq
                    (4, 904, None, None, 1, None, None),                 # NULL fields -> valid seq=0, invalid ts
                    (5, None, 1, 400, 1, 1700000700, 2),                 # NULL server_id -> invalid anchor
                    (6, 905, 1, 450, None, 1700000800, 2),               # NULL real_sender_id -> non-self
                ])
                fp_sql = reader._msg_table_fingerprint(con, "Msg_edge", self_rids, is_filehelper=False)
                fp_py, *_ = reader._scan_msg_table_state(
                    con, name_map, "Msg_edge", "peer", "wxid_self", 0, 0, include_voices=False
                )
                self.assertEqual(fp_sql, fp_py)
                self.assertEqual(fp_sql[5], 300)
                self.assertEqual(fp_sql[6], 1700000600)
            finally:
                con.close()
