import asyncio
import base64
import unittest
import gc
import hashlib
import json
import weakref
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

from timeline_bridge import BridgeError, json_bytes, request_params, result_payload
from wechat import Attachment, Record, Session, Snapshot, WeChatAdapter, timeline_id
from wechat.adapter import SAFE_MAX, _session_key

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
PEER = Session("peer", "Peer")
GROUP = Session("peer", "Group with same raw ID", is_group=True, muted=True)
OTHER = Session("other", "Other")
MESSAGES = PEER.key, "message", "chat"
REACTIONS = PEER.key, "interaction", "social"
GIF = Attachment("photo", "image/gif")


def legacy_hash(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def media_address(tid, entry, ref):
    address = {"timelineId": tid, "entryId": entry["id"],
               "mediaId": hashlib.sha256(ref.encode("utf-8")).hexdigest()[:24]}
    request_params("readMedia", address)
    return address


def moment(day):
    return BASE + timedelta(days=day)


def message(label, *, day=1, author="peer", pos=1, stream="chat", session=PEER, **extra):
    return Record(
        "message", stream, label, author, author.title(), moment(day), 2**80, label,
        session_id=session.id, is_group=session.is_group, read_position=pos,
        first_available_at=extra.pop("first_available_at", moment(day)), **extra,
    )


def interaction(label, actor, recipient, *, day=2, pos=1):
    return Record(
        "interaction", "social", label, actor, actor.title(), moment(day), 2**80, label,
        recipient_id=recipient, read_position=pos, first_available_at=moment(day), reply_to="A sample reply",
    )


class Reader:
    def __init__(self, records=(), sessions=(PEER,), marks=None, complete=True):
        self.account = "authorized_fixture"
        self.view = Snapshot(self.account, "1", "owner", sessions, records, marks or {}, complete)
        self.media_calls = []
        self.closed = 0
        self.wait_media = None
        self.snapshot_calls = []

    @property
    def view(self):
        return self._view

    @view.setter
    def view(self, snapshot):
        self._view = snapshot
        records, marks = defaultdict(list), defaultdict(dict)
        for record in snapshot.records:
            records[_session_key(record, snapshot.owner_id)].append(record)
        for key, position in snapshot.complete_through.items():
            marks[key[0]][key] = position
        self.by_timeline_id = {
            timeline_id(snapshot.account_key, session.key): replace(
                snapshot, sessions=(session,), records=tuple(records[session.key]), complete_through=marks[session.key]
            ) for session in snapshot.sessions
        }

    async def identity(self):
        return self.account

    async def revision(self, account_key):
        if account_key != self.account:
            raise BridgeError("denied")
        return self.view.revision

    async def snapshot(self, account_key, timeline_id=None):
        await self.revision(account_key)
        self.snapshot_calls.append(timeline_id)
        if timeline_id is None:
            return self.view
        target = self.by_timeline_id.get(timeline_id)
        if target is None:
            raise BridgeError("not_found" if self.view.inventory_complete else "unavailable")
        return target

    @asynccontextmanager
    async def open_media(self, account_key, session, record, attachment_id):
        await self.revision(account_key)
        self.media_calls.append((session, record, attachment_id))
        if not any(
            row.key == record and _session_key(row, self.view.owner_id) == session
            and any(attachment_id in (a.id, a.poster_id) for a in row.attachments)
            for row in self.view.records
        ):
            raise BridgeError("not_found")

        async def chunks():
            yield b"GIF89a"
            if self.wait_media is not None:
                await self.wait_media.wait()
            yield b"synthetic"

        try:
            yield chunks()
        finally:
            self.closed += 1


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def list(self, *, since=BASE, marks=None, page=None, summary=False, **extra):
        params = {"since": since.isoformat(), "readWatermarks": marks or {}, **extra}
        if not summary:
            params["page"] = page or {"limit": 50, "archived": False}
        request_params("listTimelines", params)
        result = await self.adapter.list_timelines(params)
        result_payload("listTimelines", params, result)
        json_bytes({"type": "result", "requestId": "fixture", "result": result})
        return result

    async def browse(self, timeline, **extra):
        params = {"timelineId": timeline, **extra}
        request_params("readTimeline", params)
        result = await self.adapter.read_timeline(params)
        result_payload("readTimeline", params, result)
        json_bytes({"type": "result", "requestId": "fixture", "result": result})
        return result

    async def older_list_page(self, page):
        edge = page["items"][-1]
        return await self.list(page={"limit": 50, "archived": False, "before": {
            "at": edge["lastActivityAt"], "timelineId": edge["timelineId"],
        }})

    async def progress(self, tid, *items):
        return await self.browse(tid, progressFor=[item["id"] for item in items])

    async def timeline_id(self):
        return (await self.list())["items"][0]["timelineId"]

    def set_up(self, *args, **kwargs):
        self.reader = Reader(*args, **kwargs)
        self.adapter = WeChatAdapter(self.reader, poll_interval=0.001)

    async def test_speaker_keys_use_actor_id_and_stay_local_to_chat_and_account(self):
        avatar = "https://example.test/face.png"
        first = replace(message("first", author="peer", session=GROUP, author_avatar_url=avatar), author="Same Name")
        second = replace(first, id="second", actor_id="other", created_at=moment(2))
        renamed = replace(first, id="renamed", author="Renamed", author_avatar_url=None, created_at=moment(3))
        own = replace(first, id="own", actor_id="owner", created_at=moment(4))
        unknown = replace(first, id="unknown", actor_id=" ", created_at=moment(5))
        self.set_up((first, second, renamed, own, unknown, message("direct", author="peer")), (PEER, GROUP))
        account = self.reader.account
        tid = timeline_id(account, GROUP.key)
        items = (await self.browse(tid))["items"]
        first_item, second_item, renamed_item, own_item, unknown_item = items
        self.assertEqual(first_item["author"], second_item["author"])
        self.assertEqual(first_item["authorAvatarUrl"], second_item["authorAvatarUrl"])
        key = first_item["speakerKey"]
        self.assertNotEqual(key, second_item["speakerKey"])
        self.assertEqual(key, renamed_item["speakerKey"])
        self.assertTrue(own_item["isSelf"])
        self.assertNotIn("speakerKey", own_item)
        self.assertNotIn("speakerKey", unknown_item)
        exact = await self.browse(tid, range={"entryIds": [first_item["id"]]})
        self.assertEqual(exact["items"], [first_item])
        self.assertEqual((await self.browse(tid, before=second_item["id"]))["items"], [first_item])
        direct, = (await self.browse(timeline_id(account, PEER.key)))["items"]
        self.assertNotEqual(key, direct["speakerKey"])

        self.set_up((first,), (GROUP,))
        self.reader.account = "alternate_fixture"
        self.reader.view = replace(self.reader.view, account_key=self.reader.account)
        other_account, = (await self.browse(timeline_id(self.reader.account, GROUP.key)))["items"]
        self.assertNotEqual(key, other_account["speakerKey"])

    async def test_system_notice_keeps_id_progress_and_exact_history(self):
        ordinary = replace(message("reported recall", author_avatar_url="https://example.test/face.png",
                                   reply_to="Earlier message", attachments=(GIF,)), content="对方撤回了一条消息")
        reclassified = replace(ordinary, id="notice", created_at=moment(2), first_available_at=moment(2),
                               read_position=2)
        self.set_up((ordinary, reclassified), marks={MESSAGES: 2})
        tid = await self.timeline_id()
        reported, previous = (await self.browse(tid))["items"]
        self.assertEqual(previous["kind"], "")
        self.reader.view = replace(self.reader.view, revision="2", records=(ordinary, replace(reclassified, is_system=True)))

        reported_after, notice = (await self.browse(tid))["items"]
        self.assertEqual(reported_after, reported)
        self.assertEqual((reported["kind"], reported["author"], reported["isSelf"]), ("", "Peer", False))
        for field in ("speakerKey", "authorAvatarUrl", "replyTo", "mediaRefs"):
            self.assertIn(field, reported)
        self.assertEqual(notice, {
            "id": previous["id"], "kind": "系统消息", "author": "系统消息", "isSelf": False,
            "createdAt": previous["createdAt"], "content": previous["content"], "emojiSet": "wechat",
        })
        self.assertEqual((await self.browse(tid, before=notice["id"]))["items"], [reported])
        self.assertEqual(await self.browse(tid, range={"entryIds": [notice["id"], reported["id"]]}),
                         {"items": [notice, reported]})
        first = (await self.progress(tid, reported))["watermark"]
        stream, = first
        self.assertEqual(first[stream], 1)
        self.assertEqual(await self.progress(tid, notice), {"watermark": {stream: 2}})
        self.assertEqual((await self.list(marks={tid: first}))["items"][0]["unreadCount"], 1)
        self.assertEqual((await self.list(marks={tid: {stream: 2}}))["items"][0]["unreadCount"], 0)

    async def test_system_notice_presentation_does_not_change_actor_or_non_message_semantics(self):
        incoming = message("incoming")
        post = replace(incoming, kind="post", id="post", content="A post")
        like = replace(interaction("like", "peer", "owner"), like_target=post.id)
        outgoing = message("owner notice", day=3, author="owner", pos=2)
        records = incoming, post, like, outgoing
        self.set_up(records, marks={MESSAGES: 2, REACTIONS: 1})
        tid = await self.timeline_id()
        before = await self.browse(tid, since=BASE.isoformat())
        last = before["items"][-1]
        self.assertIs(last["isSelf"], True)
        self.assertEqual(before["row"]["unreadCount"], 2)
        progress = await self.progress(tid, last)
        self.assertEqual(sorted(progress["watermark"].values()), [1, 1])

        self.reader.view = replace(self.reader.view, revision="2", records=(
            incoming, *(replace(record, is_system=True) for record in records[1:]),
        ))
        after = await self.browse(tid, since=BASE.isoformat())
        notice = dict(last, kind="系统消息", author="系统消息", isSelf=False)
        self.assertEqual(after, dict(before, items=[*before["items"][:-1], notice]))
        self.assertEqual(await self.progress(tid, notice), progress)

    async def test_merged_contact_group_and_unread_policy(self):
        # This fixture represents an externally read message; source read state is not consulted.
        ms = message("externally-read", attachments=(GIF,))
        post = Record("post", "chat", ms.id, "peer", "Peer", moment(12), ms.order, "Public post")
        other_post = replace(post, id="1", actor_id="other", author="Other")
        self.set_up(
            (ms, post, other_post, interaction("inbound", "peer", "owner"),
             interaction("outbound", "owner", "peer"), interaction("third-party", "peer", "other"),
             message("self", day=4, author="owner"), message("group", day=3, author="other", session=GROUP)),
            (PEER, GROUP, OTHER), {MESSAGES: 1, REACTIONS: 1},
        )
        rows = (await self.list())["items"]
        self.assertEqual([row["title"] for row in rows], [PEER.title, GROUP.title, OTHER.title])
        person, group, post_only = rows
        self.assertEqual((person["lastActivityAt"], person["unreadCount"]), ("2026-01-05T00:00:00.000000Z", 2))
        self.assertTrue(group["muted"])
        self.assertEqual((group["lastActivityAt"], group["unreadCount"], group["dotOnly"]), ("2026-01-04T00:00:00.000000Z", 1, False))
        self.assertEqual((post_only.get("preview"), post_only["unreadCount"], post_only["lastActivityAt"]),
                         (None, 0, "1970-01-01T00:00:00.000000Z"))
        page = await self.browse(person["timelineId"])
        by_body = {item["content"]: item for item in page["items"]}
        self.assertEqual(set(by_body), {"externally-read", "Public post", "inbound", "outbound", "self"})
        self.assertEqual(len({item["id"] for item in by_body.values()}), 5)
        self.assertTrue(by_body["self"]["isSelf"])
        self.assertTrue(by_body["outbound"]["isSelf"])
        self.assertFalse(by_body["inbound"]["isSelf"])
        self.assertEqual(by_body["inbound"]["replyTo"], "A sample reply")
        self.assertEqual(by_body["inbound"]["author"], "Peer")
        self.assertEqual(by_body["inbound"]["kind"], "互动")
        self.assertEqual(by_body["Public post"]["kind"], "动态")
        summary = await self.list(summary=True, muteOverrides={group["timelineId"]: False})
        self.assertEqual((summary["unreadCount"], summary["hasDot"]), (3, False))
        manifest = (await self.adapter.manifest()).wire()
        self.assertEqual(manifest["title"], "微信")
        if "icon" in manifest:
            prefix, encoded = manifest["icon"].split(",", 1)
            self.assertEqual(prefix, "data:image/png;base64")
            self.assertTrue(base64.b64decode(encoded).startswith(b"\x89PNG\r\n\x1a\n"))
        exact = await self.browse(person["timelineId"], range={"entryIds": [by_body["inbound"]["id"]]})
        self.assertEqual(exact["items"][0]["replyTo"], "A sample reply")
        self.assertTrue(all("watermark" not in item for item in by_body.values()))
        saved = (await self.progress(person["timelineId"], by_body["externally-read"], by_body["inbound"]))["watermark"]
        self.assertEqual(len(saved), 2)
        for anchor in (by_body["Public post"], by_body["self"]):
            self.assertEqual(await self.progress(person["timelineId"], anchor), {"watermark": saved})
        self.assertEqual(await self.progress(post_only["timelineId"],
                                             (await self.browse(post_only["timelineId"]))["items"][0]), {})
        self.assertEqual((await self.list())["items"][0]["unreadCount"], 2)  # preview is read-only
        self.assertEqual((await self.list(marks={person["timelineId"]: saved}))["items"][0]["unreadCount"], 0)

    async def test_authorized_summary_matches_tray_page_and_detail_without_reading_bodies(self):
        group = replace(GROUP, preview=" Lin: \n [图片]\x00 ")
        self.set_up((message("hidden body", session=group),), (group,))
        latest = (await self.list(summary=True))["latest"]
        self.assertEqual(latest["preview"], "Lin: [图片]")
        self.assertNotIn("hidden body", repr(latest))
        self.assertEqual((await self.list())["items"], [latest])
        detail = await self.browse(latest["timelineId"], since=BASE.isoformat(), metadataOnly=True)
        self.assertEqual(detail, {"row": latest, "items": []})
        for rev, value in enumerate(("", "  \n ", None, "a" * 499 + "🌳"), 2):
            self.reader.view = replace(self.reader.view, revision=str(rev), sessions=(replace(group, preview=value),))
            preview = (await self.list())["items"][0].get("preview")
            self.assertEqual(preview, "a" * 499 if rev == 5 else None)

    async def test_detail_before_catalog_uses_only_authorized_scope_and_matches_row(self):
        self.set_up((message("old", pos=1), message("new", day=2, pos=2), message("other", session=OTHER, author=OTHER.id)),
                    (PEER, OTHER), {MESSAGES: 2})
        tid = timeline_id(self.reader.account, PEER.key)
        self.assertNotEqual(tid, timeline_id("other_account", PEER.key))
        since = BASE.isoformat()
        page = await self.browse(tid, since=since)
        self.assertEqual(self.reader.snapshot_calls, [tid])
        self.assertEqual(page["row"]["unreadCount"], 2)
        mark = (await self.progress(tid, page["items"][0]))["watermark"]
        detail = await self.browse(tid, since=since, readWatermark=mark, metadataOnly=True)
        self.assertEqual(self.reader.snapshot_calls, [tid, tid, tid])
        self.assertEqual(detail["items"], [])
        self.assertEqual(detail["row"]["unreadCount"], 1)
        catalog = await self.list(marks={tid: mark})
        self.assertEqual(detail["row"], next(row for row in catalog["items"] if row["timelineId"] == tid))
        with self.assertRaisesRegex(BridgeError, "not_found"):
            await self.browse("0" * 16, since=since)

    async def test_scoped_snapshot_rejects_mixed_sessions_records_and_progress(self):
        self.set_up((message("peer"),), (PEER, OTHER), {MESSAGES: 1})
        tid = timeline_id(self.reader.account, PEER.key)
        scoped = await self.reader.snapshot(self.reader.account, tid)
        wrong_record = message("other", session=OTHER, author=OTHER.id)
        for mixed in (self.reader.view, replace(scoped, sessions=(OTHER,)),
                      replace(scoped, records=(*scoped.records, wrong_record)),
                      replace(scoped, complete_through={(OTHER.key, "message", "chat"): 1})):
            async def bad_snapshot(_account, _tid):
                return mixed

            with patch.object(self.reader, "snapshot", bad_snapshot):
                with self.assertRaisesRegex(BridgeError, "unavailable"):
                    await self.browse(tid, since=BASE.isoformat(), metadataOnly=True)

    async def test_short_id_collision_fences_catalog_and_scoped_reads(self):
        self.set_up(sessions=(PEER, OTHER))
        with patch("wechat.adapter.timeline_id", return_value="a" * 16):
            with self.assertRaisesRegex(BridgeError, "unavailable"):
                await self.list()
        with self.assertRaisesRegex(BridgeError, "unavailable"):
            await self.browse(timeline_id(self.reader.account, PEER.key), since=BASE.isoformat())

    async def test_equal_display_positions_multiple_pages_and_exact_selection(self):
        records = tuple(message(f"m-{n}", pos=n) for n in range(123))
        self.set_up(records, (PEER, OTHER), {MESSAGES: 122})
        tid = await self.timeline_id()
        page1 = await self.browse(tid)
        page2 = await self.browse(tid, before=page1["items"][0]["id"])
        page3 = await self.browse(tid, before=page2["items"][0]["id"])
        self.assertIs(page1["hasMore"], True)
        self.assertIs(page2["hasMore"], True)
        self.assertNotIn("hasMore", page3)
        self.assertEqual([len(page["items"]) for page in (page1, page2, page3)], [50, 50, 23])
        all_ids = [item["id"] for p in (page3, page2, page1) for item in p["items"]]
        self.assertEqual(len(set(all_ids)), 123)
        arbitrary = all_ids[::6][:20][::-1]
        exact = await self.browse(tid, range={"entryIds": arbitrary})
        self.assertEqual([i["id"] for i in exact["items"]], arbitrary)
        self.assertTrue(all("watermark" not in i for i in exact["items"]))
        with self.assertRaisesRegex(BridgeError, "not_found"):
            await self.browse(tid, range={"entryIds": [arbitrary[0], "missing"]})
        other = (await self.list())["items"][1]["timelineId"]
        anchor = page1["items"][0]["id"]
        with self.assertRaisesRegex(BridgeError, "invalid_cursor"):
            await self.browse(other, before=anchor)
        with self.assertRaisesRegex(BridgeError, "invalid_cursor"):
            await self.browse(tid, before="missing")
        self.reader.view = replace(self.reader.view, revision="2", records=records[::-1])
        self.assertEqual(await self.browse(tid, before=anchor), page2)
        self.assertEqual(await self.browse(tid), page1)
        anchor_body = page1["items"][0]["content"]
        self.reader.view = replace(self.reader.view, revision="3", records=tuple(
            record for record in records if record.content != anchor_body
        ))
        with self.assertRaisesRegex(BridgeError, "invalid_cursor"):
            await self.browse(tid, before=anchor)

    async def test_progress_is_componentwise_and_scoped_without_entry_bodies(self):
        records = (message("old", pos=1), interaction("inbound", "peer", "owner", pos=2),
                   message("new", day=3, pos=3), message("other", session=OTHER, author=OTHER.id))
        marks = {MESSAGES: 3, REACTIONS: 2, (OTHER.key, "message", "chat"): 1}
        self.set_up(records, (PEER, OTHER), marks)
        tid, other_tid = (timeline_id(self.reader.account, session.key) for session in (PEER, OTHER))
        old, inbound, new = (await self.browse(tid))["items"]
        other = (await self.browse(other_tid))["items"][0]
        old_mark = (await self.progress(tid, old))["watermark"]
        new_mark = (await self.progress(tid, new))["watermark"]
        reaction_mark = (await self.progress(tid, inbound))["watermark"]
        self.assertEqual(list(old_mark.values()), [1])
        message_key, = old_mark
        reaction_key, = reaction_mark.keys() - old_mark.keys()
        self.assertEqual(new_mark, {message_key: 3, reaction_key: 2})
        self.assertEqual(reaction_mark, {message_key: 1, reaction_key: 2})
        self.assertEqual(await self.progress(tid, new, inbound, old, other, {"id": "missing"}),
                         {"watermark": new_mark})
        self.assertEqual(await self.progress(tid, other, {"id": "missing"}), {})
        self.assertEqual(await self.progress(other_tid, new), {})
        self.assertEqual(self.reader.snapshot_calls, [tid, other_tid, tid, tid, tid, tid, tid, other_tid])

    async def test_one_latest_anchor_clears_old_unread_outside_history_page(self):
        records = tuple(message(f"msg-{n}", day=n, pos=n) for n in range(1, 61))
        own = message("own", day=61, author="owner", pos=None)
        self.set_up((*records, interaction("older reaction", "peer", "owner"), own),
                    marks={MESSAGES: 60, REACTIONS: 1})
        tid = await self.timeline_id()
        page = await self.browse(tid, since=BASE.isoformat())
        self.assertTrue(page["hasMore"])
        self.assertEqual(page["row"]["unreadCount"], 61)
        self.assertTrue(page["items"][-1]["isSelf"])
        saved = (await self.progress(tid, page["items"][-1]))["watermark"]
        self.assertEqual(sorted(saved.values()), [1, 60])
        self.assertEqual((await self.list(marks={tid: saved}))["items"][0]["unreadCount"], 0)

    async def test_stale_anchor_stops_at_later_lower_position_or_tie_in_each_stream(self):
        anchor = message("own", day=4, author="owner", pos=None)
        records = (message("old", pos=1), message("backfill", day=3, pos=5), anchor,
                   message("later predecessor", day=5, pos=2),
                   interaction("first", "peer", "owner", day=1, pos=1),
                   interaction("tie early", "peer", "owner", day=3, pos=3),
                   interaction("tie late", "peer", "owner", day=6, pos=3))
        self.set_up(records, marks={MESSAGES: 5, REACTIONS: 3})
        tid = await self.timeline_id()
        items = (await self.browse(tid))["items"]
        anchor_item = next(item for item in items if item["content"] == "own")
        saved = (await self.progress(tid, anchor_item))["watermark"]
        self.assertEqual(sorted(saved.values()), [1, 1])
        self.assertEqual((await self.list(marks={tid: saved}))["items"][0]["unreadCount"], 4)
        self.reader.view = replace(self.reader.view, revision="2", complete_through={MESSAGES: 5})
        self.assertEqual(list((await self.progress(tid, anchor_item))["watermark"].values()), [1])
        self.reader.view = replace(self.reader.view, revision="3", records=tuple(r for r in records if r != anchor))
        self.assertEqual(await self.progress(tid, anchor_item), {})

    async def test_read_anchor_does_not_turn_known_pre_pair_records_unread(self):
        self.set_up((message("old display", day=-2, pos=1), message("still pre-pair", day=-1, pos=2)),
                    marks={MESSAGES: 2})
        tid = await self.timeline_id()
        items = (await self.browse(tid))["items"]
        saved = (await self.progress(tid, items[0]))["watermark"]
        for marks in ({}, {tid: saved}):
            self.assertEqual((await self.list(marks=marks))["items"][0]["unreadCount"], 0)
        self.reader.view = replace(self.reader.view, revision="2", records=(
            *self.reader.view.records, message("newly eligible backfill", day=-1, pos=3, first_available_at=moment(2)),
        ))
        self.assertEqual((await self.list(marks={tid: saved}))["items"][0]["unreadCount"], 1)

    async def test_fast_scoped_progress_matches_standard_watermark_through(self):
        tie_a = message("tie-a", day=4, author="owner", pos=None)
        tie_b = replace(message("tie-b", day=4, author="peer", pos=6), order=tie_a.order)
        tie_post = Record("post", "chat", "post-4", "peer", "Peer", moment(4), tie_a.order, "latest-post")
        records = (
            message("old", day=1, pos=1),
            message("backfill", day=3, pos=5),
            interaction("first", "peer", "owner", day=1, pos=1),
            interaction("tie early", "peer", "owner", day=3, pos=3),
            tie_a,
            tie_b,
            tie_post,
            message("later predecessor", day=5, pos=2),
            interaction("tie late", "peer", "owner", day=6, pos=3),
        )
        marks = {MESSAGES: 6, REACTIONS: 3}

        class FastReader(Reader):
            async def snapshot_meta(self, account_key, timeline_id):
                snap = await self.snapshot(account_key, timeline_id)
                return replace(snap, records=tuple(replace(r, content="") for r in snap.records))

            async def hydrate_records(self, account_key, timeline_id, record_keys):
                snap = await self.snapshot(account_key, timeline_id)
                wanted = set(record_keys)
                return {r.key: r for r in snap.records if r.key in wanted}

        std_reader = Reader(records=records, sessions=(PEER,), marks=marks)
        fast_reader = FastReader(records=records, sessions=(PEER,), marks=marks)
        std = WeChatAdapter(std_reader)
        fast = WeChatAdapter(fast_reader)
        tid = timeline_id(std_reader.account, PEER.key)
        std_items = (await std.read_timeline({"timelineId": tid}))["items"]
        fast_items = (await fast.read_timeline({"timelineId": tid}))["items"]
        self.assertEqual(std_items, fast_items)
        for item in std_items:
            with self.subTest(content=item["content"]):
                std_prog = await std.read_timeline({"timelineId": tid, "progressFor": [item["id"]]})
                fast_prog = await fast.read_timeline({"timelineId": tid, "progressFor": [item["id"]]})
                self.assertEqual(fast_prog, std_prog)
        for pair in ((std_items[0], std_items[5]), (std_items[4], std_items[6]), (std_items[5], std_items[-1])):
            ids = [x["id"] for x in pair]
            self.assertEqual(
                await fast.read_timeline({"timelineId": tid, "progressFor": ids}),
                await std.read_timeline({"timelineId": tid, "progressFor": ids}),
            )

    async def test_late_backfill_sealed_frontier_and_initial_eligibility(self):
        old = message("old", day=4, pos=SAFE_MAX - 1)
        self.set_up((old,), marks={MESSAGES: SAFE_MAX - 1})
        tid = await self.timeline_id()
        first = (await self.browse(tid))["items"][0]
        first_mark = (await self.progress(tid, first))["watermark"]
        backfill = message("late", day=1, pos=SAFE_MAX, first_available_at=moment(6))
        self.reader.view = replace(self.reader.view, revision="2", records=(old, backfill))
        self.assertEqual((await self.list(since=moment(5)))["items"][0]["unreadCount"], 1)
        self.assertEqual((await self.list(marks={tid: first_mark}))["items"][0]["unreadCount"], 1)
        unsealed = (await self.browse(tid))["items"]
        self.assertEqual(await self.progress(tid, unsealed[0]), {})
        self.assertEqual(await self.progress(tid, unsealed[1]), {"watermark": first_mark})
        self.reader.view = replace(self.reader.view, revision="3", complete_through={MESSAGES: SAFE_MAX})
        sealed = (await self.browse(tid))["items"]
        self.assertEqual(await self.progress(tid, sealed[0]), {})
        sealed_mark = (await self.progress(tid, sealed[1]))["watermark"]
        self.assertEqual(list(sealed_mark.values()), [SAFE_MAX])
        self.assertEqual((await self.list(marks={tid: sealed_mark}))["items"][0]["unreadCount"], 0)

    async def test_unsafe_read_position_disables_stream_watermark(self):
        for bad in (SAFE_MAX + 1, True, None):
            with self.subTest(position=bad):
                self.set_up((message("first"),), marks={MESSAGES: 1})
                tid = await self.timeline_id()
                item = (await self.browse(tid))["items"][0]
                saved = (await self.progress(tid, item))["watermark"]
                self.reader.view = replace(
                    self.reader.view, revision="2", records=(message("first"), message("second", pos=bad)),
                )
                self.assertEqual(await self.progress(tid, *(await self.browse(tid))["items"]), {})
                with self.assertRaisesRegex(BridgeError, "unavailable"):
                    await self.list(marks={tid: saved})

    async def test_tied_read_positions_advance_only_after_the_entire_batch(self):
        early, late = message("same-pos-earlier", day=1), message("same-pos-later", day=3)
        between = message("higher-pos", day=2, pos=2)
        self.set_up((early, late, between), marks={MESSAGES: 2})
        tid = await self.timeline_id()
        items = (await self.browse(tid))["items"]
        self.assertEqual(await self.progress(tid, *items[:2]), {})
        mark = (await self.progress(tid, items[2]))["watermark"]
        self.assertEqual(list(mark.values()), [2])
        self.assertEqual((await self.list())["items"][0]["unreadCount"], 3)
        self.assertEqual((await self.list(marks={tid: mark}))["items"][0]["unreadCount"], 0)

    async def test_unknown_eligibility_never_fabricates_a_dot(self):
        self.set_up((message("known"), message("unknown", pos=2, first_available_at=None)))
        unknown_and_known = (await self.list())["items"][0]
        self.assertTrue(unknown_and_known["dotOnly"])
        self.assertEqual(unknown_and_known["unreadCount"], 0)
        with self.assertRaisesRegex(BridgeError, "unavailable"):
            await self.list(since=moment(2))

    async def test_partial_inventory_allows_only_positive_membership_answers(self):
        self.set_up((message("partial"),), marks={MESSAGES: 1})
        tid = await self.timeline_id()
        self.reader.view = replace(self.reader.view, inventory_complete=False, revision="2")
        with self.assertRaisesRegex(BridgeError, "unavailable"):
            await self.list()
        anchor, = (await self.browse(tid))["items"]
        self.assertEqual(anchor["content"], "partial")
        self.assertEqual(list((await self.progress(tid, anchor))["watermark"].values()), [1])
        self.assertEqual(await self.progress(tid, {"id": "missing"}), {})
        with self.assertRaisesRegex(BridgeError, "unavailable"):
            await self.browse(tid, range={"entryIds": ["missing"]})

    async def test_catalog_matches_summary_and_pages_across_revisions(self):
        sessions = tuple(Session(f"peer{i}", f"Peer {i}") for i in range(103))
        self.set_up(sessions=sessions)
        summary = await self.list(summary=True)
        first = await self.list()
        second = await self.older_list_page(first)
        self.reader.view = replace(self.reader.view, revision="2", sessions=sessions[::-1])
        self.assertEqual(await self.older_list_page(first), second)
        third = await self.older_list_page(second)
        self.assertEqual([len(p["items"]) for p in (first, second, third)], [50, 50, 3])
        self.assertEqual(len({r["timelineId"] for p in (first, second, third) for r in p["items"]}), 103)
        self.assertEqual([p["hasMore"] for p in (first, second, third)], [True, True, False])
        self.assertEqual(summary, {"pinned": [], "latest": first["items"][0], "count": 103,
                                   "archivedCount": 0, "unreadCount": 0, "hasDot": False})
        pinned = first["items"][0]["timelineId"]
        archived = first["items"][1]["timelineId"]
        summary = await self.list(summary=True, pinned=[pinned], archived=[archived])
        self.assertEqual(summary["pinned"], [first["items"][0]])
        self.assertEqual(summary["latest"], first["items"][2])
        self.assertEqual((summary["count"], summary["archivedCount"]), (102, 1))
        self.assertEqual(await self.list(page={"limit": 50, "archived": True}, archived=[archived]),
                         {"items": [first["items"][1]], "hasMore": False})
        self.assertEqual(self.reader.snapshot_calls, [None, None])

    async def test_directory_scans_1500_sessions_once_without_retaining_records(self):
        calls = 0
        iterations = 0
        body_records = []
        sessions = tuple(Session(f"peer{i}", f"Peer {i}") for i in range(1500))

        class StreamingReader(Reader):
            async def snapshot(self, account_key, timeline_id=None):
                nonlocal calls
                calls += 1
                baseline = await super().snapshot(account_key, timeline_id)

                def records():
                    nonlocal iterations
                    iterations += 1
                    for i, session in enumerate(sessions):
                        record = message(f"synthetic-body-{i}", author=session.id, session=session)
                        body_records.append(weakref.ref(record))
                        yield record

                return replace(baseline, records=records())

        self.adapter = WeChatAdapter(StreamingReader(sessions=sessions))
        page = await self.list()
        gc.collect()
        self.assertEqual((calls, iterations), (1, 1))
        self.assertTrue(all(ref() is None for ref in body_records))
        timeline_ids = set()
        for index in range(30):
            self.assertEqual(len(page["items"]), 50)
            self.assertTrue(all("preview" not in row and "content" not in row for row in page["items"]))
            timeline_ids.update(row["timelineId"] for row in page["items"])
            if index < 29:
                page = await self.older_list_page(page)
        self.assertEqual(len(timeline_ids), 1500)
        self.assertEqual((calls, iterations), (1, 1))
        self.assertFalse(page["hasMore"])

    async def test_large_unicode_browse_respects_sdk_frame_limit(self):
        long_body = "界" * 16384
        records = tuple(replace(message(f"m{n}", pos=n), content=long_body) for n in range(100))
        self.set_up(records, marks={MESSAGES: 49})
        tid = await self.timeline_id()
        page = await self.browse(tid)
        rest = await self.browse(tid, before=page["items"][0]["id"])
        oldest = await self.browse(tid, before=rest["items"][0]["id"])
        self.assertEqual(sum(len(p["items"]) for p in (page, rest, oldest)), 100)
        self.assertTrue(all(i["content"] == long_body for i in page["items"]))
        exact = await self.browse(tid, range={"entryIds": [i["id"] for i in page["items"][:20]]})
        self.assertEqual(len(exact["items"]), 20)

    async def test_author_avatars_and_legacy_constructor_in_browse_and_exact(self):
        avatar = "https://avatar.example.invalid/peer.png"
        session = replace(PEER, avatar_url=avatar, preview="Authorized fixture preview")
        legacy = Record("message", "chat", "legacy", "peer", "Peer", moment(1), 0, "Legacy message",
                        "peer", False, None, moment(1), 1, None, (GIF,))
        records = (legacy, message("with avatar", author_avatar_url=avatar),
                   message("credential URL", author_avatar_url="https://user:pass@example.invalid/avatar"),
                   message("HTTP URL", author_avatar_url="http://example.invalid/avatar"),
                   message("long URL", author_avatar_url=avatar + "a" * 2048),
                   message("whitespace URL", author_avatar_url="https://bad host.invalid/avatar"))
        self.set_up(records, (session,))
        row = (await self.list())["items"][0]
        self.assertEqual(row["avatarUrl"], avatar)
        self.assertEqual(row["preview"], session.preview)
        tid = row["timelineId"]
        entries = {item["content"]: item for item in (await self.browse(tid))["items"]}
        self.assertTrue(all(item["emojiSet"] == "wechat" for item in entries.values()))
        self.assertEqual(entries["with avatar"]["authorAvatarUrl"], avatar)
        for body in ("Legacy message", "credential URL", "HTTP URL", "long URL", "whitespace URL"):
            self.assertNotIn("authorAvatarUrl", entries[body])
        picked = [entries["with avatar"], entries["Legacy message"]]
        exact = await self.browse(tid, range={"entryIds": [item["id"] for item in picked]})
        self.assertEqual(exact, {"items": picked})

    async def test_likes_are_explicit_and_opaque_per_account_and_timeline(self):
        upstream = "private-upstream-feed/618"
        original = replace(interaction("First like", "peer", "owner"), like_target=upstream)
        same_feed = replace(interaction("Second like", "owner", "peer"), like_target=upstream, stream="replies")
        another_feed = replace(interaction("Another like", "peer", "owner"), like_target=upstream + "/other")
        comment = replace(interaction("点赞", "peer", "owner"), reply_to="Same display summary as the likes")
        wrong_kind = message("Non-interaction", like_target=upstream)
        other_scope = replace(interaction("Different person", "other", "owner"), like_target=upstream)
        records = (original, same_feed, another_feed, comment, wrong_kind, other_scope)
        self.set_up(records, (PEER, OTHER))
        tid, other_tid = (timeline_id(self.reader.account, session.key) for session in (PEER, OTHER))
        browse = await self.browse(tid)
        entries = {item["content"]: item for item in browse["items"]}
        first = entries["First like"]
        self.assertEqual(first["kind"], "点赞")
        self.assertEqual(first["replyTo"], original.reply_to)
        target = first["likeTarget"]
        self.assertRegex(target, r"^[a-zA-Z0-9_-]{1,128}$")
        self.assertEqual(entries["Second like"]["likeTarget"], target)
        self.assertNotEqual(entries["Another like"]["likeTarget"], target)
        other = (await self.browse(other_tid))["items"][0]
        self.assertNotEqual(other["likeTarget"], target)
        self.assertEqual(entries["点赞"]["kind"], "互动")
        self.assertNotIn("likeTarget", entries["点赞"])
        self.assertNotIn("likeTarget", entries["Non-interaction"])
        self.assertNotIn(upstream, json.dumps(browse))
        self.assertEqual(await self.browse(tid, range={"entryIds": [first["id"]]}), {"items": [first]})
        self.reader.account = "second_fixture_account"
        self.reader.view = replace(self.reader.view, account_key=self.reader.account, records=(original,))
        self.adapter = WeChatAdapter(self.reader)
        second = (await self.browse(timeline_id(self.reader.account, PEER.key)))["items"][0]
        self.assertNotEqual(second["likeTarget"], target)

    async def test_media_metadata_and_poster_share_exact_scoped_addressing(self):
        video = Attachment("internal-video", "video/mp4", "旅行.mp4", "internal-poster", "image/png")
        default_poster = Attachment("internal-video2", "video/webm", poster_id="internal-poster2")
        boundary_name = "🌳" * 127 + "a"
        file = Attachment("internal-file", "text/html", "/path/hidden.html")
        media_items = (video, default_poster, file, replace(GIF, name=boundary_name),
                       Attachment("overlong", "Image/WebP", boundary_name + "b"),
                       Attachment("path", "audio/mpeg", r"dir\track.mp3"),
                       Attachment("control", "application/pdf", "wrong\nname.pdf"))
        record = message("demo attachments", attachments=media_items)
        other_record = message("another entry", day=2, attachments=(video,))
        self.set_up((record, other_record), (PEER, OTHER))
        tid, other_tid = (timeline_id(self.reader.account, session.key) for session in (PEER, OTHER))
        entry, other_entry = (await self.browse(tid))["items"]
        expected_id = "e_" + legacy_hash("wechat-entry-v1", self.reader.account, PEER.key, record.key)
        self.assertEqual(entry["id"], expected_id)
        main_ref = "m_" + legacy_hash("wechat-media-v1", expected_id, video.id)
        poster_ref = "m_" + legacy_hash("wechat-media-v1", expected_id, video.poster_id)
        refs = entry["mediaRefs"]
        self.assertEqual(len(refs), len(media_items))
        self.assertEqual(refs[0], {"ref": main_ref, "mimeType": "video/mp4", "name": video.name,
                                   "posterRef": poster_ref})
        self.assertNotIn(poster_ref, [ref["ref"] for ref in refs])
        self.assertEqual(refs[2]["mimeType"], "application/octet-stream")
        self.assertEqual(refs[3]["name"], boundary_name)
        self.assertEqual(refs[4]["mimeType"], "image/webp")
        self.assertTrue(all("name" not in refs[i] for i in (2, 4, 5, 6)))
        self.assertNotIn("internal-", json.dumps(entry))
        self.assertEqual(await self.browse(tid, range={"entryIds": [entry["id"]]}), {"items": [entry]})
        poster = media_address(tid, entry, poster_ref)
        for invalid in (dict(poster, timelineId=other_tid), dict(poster, entryId=other_entry["id"])):
            with self.assertRaisesRegex(BridgeError, "not_found"):
                await self.adapter.read_media(invalid)
        self.assertEqual(self.reader.media_calls, [])
        resources = ((main_ref, video.id, "video/mp4"), (poster_ref, video.poster_id, "image/png"),
                     (refs[1]["posterRef"], default_poster.poster_id, "image/jpeg"),
                     (refs[2]["ref"], file.id, "application/octet-stream"))
        for ref, source_id, mime in resources:
            media = await self.adapter.read_media(media_address(tid, entry, ref))
            self.assertEqual(media.mime_type, mime)
            self.assertTrue([chunk async for chunk in media.chunks])
            self.assertEqual(self.reader.media_calls[-1], (PEER.key, record.key, source_id))
        pending = await self.adapter.read_media(poster)
        changed = replace(record, attachments=(replace(video, poster_id=None),))
        self.reader.view = replace(self.reader.view, revision="2", records=(changed, other_record))
        with self.assertRaisesRegex(BridgeError, "not_found"):
            await self.adapter.read_media(poster)
        with self.assertRaisesRegex(BridgeError, "not_found"):
            await anext(pending.chunks)

    async def test_invalid_or_duplicate_poster_is_not_resolved(self):
        clip = Attachment("movie", "video/mp4", poster_id="poster")
        for attachments in ((replace(clip, poster_id=clip.id),), (clip, Attachment("poster", "image/png")),
                            (clip, replace(clip, id="other-movie")),
                            (replace(clip, poster_mime_type="image/svg+xml"),),
                            (replace(clip, mime_type="image/png"),)):
            with self.subTest(attachments=attachments):
                self.set_up((message("bad poster", attachments=attachments),))
                tid = timeline_id(self.reader.account, PEER.key)
                with self.assertRaisesRegex(BridgeError, "unavailable"):
                    await self.browse(tid)
                self.assertEqual(self.reader.media_calls, [])

    async def test_media_scope_cleanup_and_account_fence(self):
        alternate = Attachment("alternate", "image/png")
        rec = message("local", attachments=(GIF, alternate))
        wrong_entry = message("also-local", day=2, attachments=(GIF,))
        self.set_up((rec, wrong_entry), (PEER, OTHER))
        peer, other = (timeline_id(self.reader.account, session.key) for session in (PEER, OTHER))
        entry, other_entry = (await self.browse(peer))["items"]
        address = media_address(peer, entry, entry["mediaRefs"][0]["ref"])
        for invalid in (dict(address, timelineId=other), dict(address, entryId=other_entry["id"]),
                        dict(address, mediaId="0" * 24)):
            with self.assertRaisesRegex(BridgeError, "not_found"):
                await self.adapter.read_media(invalid)
        self.assertEqual(self.reader.media_calls, [])
        moved = replace(rec, attachments=(alternate, GIF))
        self.reader.view = replace(self.reader.view, revision="2", records=(moved, wrong_entry))
        media = await self.adapter.read_media(address)
        self.assertEqual(media.mime_type, "image/gif")
        self.assertEqual(b"".join([chunk async for chunk in media.chunks]), b"GIF89asynthetic")
        self.assertEqual(self.reader.media_calls, [(PEER.key, rec.key, GIF.id)])
        self.assertEqual(self.reader.closed, 1)
        media = await self.adapter.read_media(address)
        self.reader.wait_media = asyncio.Event()
        self.assertEqual(await anext(media.chunks), b"GIF89a")
        waiting = asyncio.create_task(anext(media.chunks))
        await asyncio.sleep(0)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertEqual(self.reader.closed, 2)
        self.reader.account = "different_account"
        self.assertEqual((await self.adapter.manifest()).account_key, "different_account")
        with self.assertRaisesRegex(BridgeError, "denied"):
            await self.browse(peer)
        with self.assertRaisesRegex(BridgeError, "denied"):
            await self.progress(peer, entry)
        with self.assertRaisesRegex(BridgeError, "denied"):
            await self.adapter.read_media(address)

    async def test_watch_invalidates_on_connection_and_revision_change(self):
        self.set_up()
        notifications = asyncio.Queue()
        task = asyncio.create_task(self.adapter.watch(notifications.put))
        try:
            self.assertIsNone(await asyncio.wait_for(notifications.get(), 1))
            self.reader.view = replace(self.reader.view, revision="2")
            self.assertIsNone(await asyncio.wait_for(notifications.get(), 1))
            self.assertTrue(notifications.empty())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_duplicate_stable_source_identity_is_unavailable(self):
        self.set_up((message("same", pos=1), message("same", pos=2)))
        with self.assertRaisesRegex(BridgeError, "unavailable"):
            await self.list()

    async def test_more_than_16_read_streams_do_not_overflow_gateway_state(self):
        records = tuple(message(f"m{i}", stream=f"s{i}") for i in range(17))
        frontiers = {(PEER.key, "message", r.stream): 1 for r in records}
        self.set_up(records, marks=frontiers)
        tid = await self.timeline_id()
        self.assertEqual(await self.progress(tid, *(await self.browse(tid))["items"]), {})

class MomentsLikeActionsTest(unittest.IsolatedAsyncioTestCase):
    ACTOR = "000000000000000000000001"

    def _make_reader(self, posts):
        class LikeReader(Reader):
            def __init__(self, records):
                super().__init__(records, (PEER,))
                self.targets = {}
                for r in records:
                    if r.kind == "post":
                        self.targets[r.key] = {
                            "chatId": PEER.id, "displayName": "Peer", "feedTid": r.id,
                            "feedSummary": r.content[:24], "liked": r.liked, "locatable": r.like_locatable,
                        }

            async def sns_like_target(self, account_key, session, record_key):
                if account_key != self.account:
                    raise BridgeError("denied")
                return dict(self.targets[record_key])

        return LikeReader(posts)

    async def test_disabled_by_default_and_async_like_lifecycle(self):
        p_ok = Record("post", "sns", "101", "peer", "Peer", moment(2), 1, "周末去爬山了", liked=False, like_locatable=True)
        p_liked = Record("post", "sns", "102", "peer", "Peer", moment(3), 1, "已赞动态", liked=True, like_locatable=True)
        p_img = Record("post", "sns", "103", "peer", "Peer", moment(4), 1, "[图片]", liked=False, like_locatable=False)
        p_msg = message("hi", day=5, pos=1)
        reader = self._make_reader((p_ok, p_liked, p_img, p_msg))

        # Disabled by default
        off = WeChatAdapter(reader)
        tid = timeline_id(reader.account, PEER.key)
        res_off = await off.read_timeline({"timelineId": tid})
        result_payload("readTimeline", {"timelineId": tid}, res_off)
        self.assertTrue(all("actions" not in item for item in res_off["items"]))
        with self.assertRaisesRegex(BridgeError, "denied"):
            await off.invoke_action({"timelineId": tid, "entryId": res_off["items"][0]["id"], "actionId": "like",
                                     "version": "like:0", "idempotencyKey": "k0", "actorId": self.ACTOR})

        # Enabled with injectable async runner
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def runner(actor_id, target):
            calls.append((actor_id, target["feedTid"]))
            started.set()
            await release.wait()
            reader.targets[p_ok.key]["liked"] = True
            return {"ok": True, "already": False, "verified": "screen"}

        adapter = WeChatAdapter(reader, enable_actions=True, action_actor_id=self.ACTOR, action_runner=runner)
        changed = []

        async def on_changed(ids):
            changed.append(ids)

        adapter._changed_cb = on_changed
        detail = await adapter.read_timeline({"timelineId": tid})
        result_payload("readTimeline", {"timelineId": tid}, detail, allow_actions=True)
        by_text = {item["content"]: item for item in detail["items"]}

        self.assertEqual(by_text["周末去爬山了"]["actions"][0]["state"], "idle")
        self.assertEqual(by_text["周末去爬山了"]["actions"][0]["label"], "赞")
        self.assertEqual(by_text["已赞动态"]["actions"][0]["state"], "done")
        self.assertTrue(by_text["已赞动态"]["actions"][0]["disabled"])
        self.assertNotIn("actions", by_text["[图片]"])
        self.assertNotIn("actions", by_text["hi"])

        ok_item = by_text["周末去爬山了"]
        liked_item = by_text["已赞动态"]
        img_item = by_text["[图片]"]
        msg_item = by_text["hi"]

        # Reject wrong actor / non-post / stale version / non-locatable
        with self.assertRaisesRegex(BridgeError, "denied"):
            await adapter.invoke_action({"timelineId": tid, "entryId": ok_item["id"], "actionId": "like",
                                         "version": "like:0", "idempotencyKey": "k-actor", "actorId": "intruder"})
        with self.assertRaisesRegex(BridgeError, "denied"):
            await adapter.invoke_action({"timelineId": tid, "entryId": msg_item["id"], "actionId": "like",
                                         "version": "like:0", "idempotencyKey": "k-msg", "actorId": self.ACTOR})
        stale = await adapter.invoke_action({"timelineId": tid, "entryId": ok_item["id"], "actionId": "like",
                                             "version": "like:1", "idempotencyKey": "k-stale", "actorId": self.ACTOR})
        self.assertEqual(stale["status"], "rejected")
        already = await adapter.invoke_action({"timelineId": tid, "entryId": liked_item["id"], "actionId": "like",
                                               "version": "like:1", "idempotencyKey": "k-already", "actorId": self.ACTOR})
        self.assertEqual(already["status"], "already_done")
        img_res = await adapter.invoke_action({"timelineId": tid, "entryId": img_item["id"], "actionId": "like",
                                               "version": "like:0", "idempotencyKey": "k-img", "actorId": self.ACTOR})
        self.assertEqual(img_res["status"], "unavailable")
        self.assertEqual(calls, [])

        # Async running -> done -> idempotency replay
        req = {"timelineId": tid, "entryId": ok_item["id"], "actionId": "like",
               "version": "like:0", "idempotencyKey": "k-run", "actorId": self.ACTOR}
        res_run = await adapter.invoke_action(req)
        result_payload("invokeAction", req, res_run, allow_actions=True)
        self.assertEqual(res_run["status"], "running")
        await asyncio.wait_for(started.wait(), 1)
        mid = await adapter.read_timeline({"timelineId": tid})
        mid_item = {item["content"]: item for item in mid["items"]}["周末去爬山了"]
        self.assertEqual(mid_item["actions"][0]["state"], "running")

        release.set()
        await asyncio.gather(*tuple(adapter._action_tasks))
        self.assertEqual(calls, [(self.ACTOR, "101")])
        self.assertEqual(changed, [[tid]])

        replay = await adapter.invoke_action(req)
        self.assertEqual(replay["status"], "done")
        self.assertEqual(replay["actions"][0]["label"], "已赞")
        after = await adapter.read_timeline({"timelineId": tid})
        after_item = {item["content"]: item for item in after["items"]}["周末去爬山了"]
        self.assertEqual(after_item["actions"][0]["state"], "done")
        self.assertEqual(len(calls), 1)

    async def test_queued_race_already_liked_account_switch_and_failure_note(self):
        p_a = Record("post", "sns", "201", "peer", "Peer", moment(2), 1, "动态A", liked=False, like_locatable=True)
        p_b = Record("post", "sns", "202", "peer", "Peer", moment(3), 1, "动态B", liked=False, like_locatable=True)
        p_c = Record("post", "sns", "203", "peer", "Peer", moment(4), 1, "动态C", liked=False, like_locatable=True)
        p_d = Record("post", "sns", "204", "peer", "Peer", moment(5), 1, "动态D", liked=False, like_locatable=True)
        p_photo = Record(
            "post", "sns", "205", "peer", "Peer", moment(6), 1, "",
            attachments=(Attachment("m0", "image/jpeg"),), liked=False, like_locatable=False,
        )
        reader = self._make_reader((p_a, p_b, p_c, p_d, p_photo))
        tid = timeline_id(reader.account, PEER.key)
        started_a = asyncio.Event()
        release_a = asyncio.Event()
        calls = []

        async def runner(actor_id, target):
            calls.append((actor_id, target["feedTid"], target["accountKey"], target["version"], target["idempotencyKey"]))
            if target["feedTid"] == "201":
                started_a.set()
                await release_a.wait()
                return {"ok": False, "code": "not_locked", "error": "电脑未锁屏，请锁屏后再点"}
            if target["feedTid"] == "204":
                return {"ok": True, "already": False, "verified": "screen"}
            raise AssertionError(f"unexpected runner call for {target['feedTid']}")

        adapter = WeChatAdapter(reader, enable_actions=True, action_actor_id=self.ACTOR, action_runner=runner)
        changed = []

        async def on_changed(ids):
            changed.append(ids)

        adapter._changed_cb = on_changed
        detail = await adapter.read_timeline({"timelineId": tid})
        result_payload("readTimeline", {"timelineId": tid}, detail, allow_actions=True)
        by_text = {item["content"]: item for item in detail["items"]}
        self.assertNotIn("actions", by_text[""])

        # Queue A (holds lock), B (gets liked externally while queued), C (target summary changes while queued)
        req_a = {"timelineId": tid, "entryId": by_text["动态A"]["id"], "actionId": "like",
                 "version": "like:0", "idempotencyKey": "q-a", "actorId": self.ACTOR}
        req_b = {"timelineId": tid, "entryId": by_text["动态B"]["id"], "actionId": "like",
                 "version": "like:0", "idempotencyKey": "q-b", "actorId": self.ACTOR}
        req_c = {"timelineId": tid, "entryId": by_text["动态C"]["id"], "actionId": "like",
                 "version": "like:0", "idempotencyKey": "q-c", "actorId": self.ACTOR}
        await adapter.invoke_action(req_a)
        await asyncio.wait_for(started_a.wait(), 1)
        await adapter.invoke_action(req_b)
        await adapter.invoke_action(req_c)

        reader.targets[p_b.key]["liked"] = True
        reader.targets[p_c.key]["feedSummary"] = "已改标题"
        release_a.set()
        await asyncio.gather(*tuple(adapter._action_tasks))

        # Only A actually invoked the GUI runner.
        self.assertEqual([c[1] for c in calls], ["201"])
        self.assertEqual(changed, [[tid], [tid], [tid]])

        # Failure note appears on re-read for A; B is already_done; C is rejected with note.
        after = await adapter.read_timeline({"timelineId": tid})
        result_payload("readTimeline", {"timelineId": tid}, after, allow_actions=True)
        after_by_text = {item["content"]: item for item in after["items"]}
        self.assertEqual(after_by_text["动态A"]["actions"][0]["state"], "idle")
        self.assertEqual(after_by_text["动态A"]["actions"][0]["note"], "电脑未锁屏，请锁屏后再点")
        self.assertEqual(after_by_text["动态B"]["actions"][0]["state"], "done")
        self.assertEqual((await adapter.invoke_action(req_b))["status"], "already_done")
        self.assertEqual((await adapter.invoke_action(req_c))["status"], "rejected")
        self.assertIn("目标已变化", after_by_text["动态C"]["actions"][0]["note"])

        # Account switch while queued refuses to invoke runner.
        calls.clear()
        started_a.clear()
        release_a.clear()
        req_a2 = {**req_a, "idempotencyKey": "q-a2"}
        req_d = {"timelineId": tid, "entryId": by_text["动态D"]["id"], "actionId": "like",
                 "version": "like:0", "idempotencyKey": "q-d", "actorId": self.ACTOR}
        await adapter.invoke_action(req_a2)
        await asyncio.wait_for(started_a.wait(), 1)
        await adapter.invoke_action(req_d)
        reader.account = "other_account"
        release_a.set()
        await asyncio.gather(*tuple(adapter._action_tasks))

        self.assertEqual([c[1] for c in calls], ["201"])
        res_d = await adapter.invoke_action(req_d)
        self.assertEqual(res_d["status"], "rejected")
        self.assertIn("账号已切换", res_d["message"])


class MinimalStateSinglePathTests(unittest.IsolatedAsyncioTestCase):
    async def test_generic_reader_watermark_change_does_not_rescan(self):
        rec = message("m1", day=2, pos=5)
        reader = Reader((rec,), (PEER,), marks={MESSAGES: 5})
        adapter = WeChatAdapter(reader, poll_interval=0.001)
        tid = timeline_id(reader.account, PEER.key)
        params = {"since": BASE.isoformat(), "readWatermarks": {}, "page": {"limit": 50, "archived": False}}
        first = await adapter.list_timelines(params)
        self.assertEqual(first["items"][0]["unreadCount"], 1)
        items = (await adapter.read_timeline({"timelineId": tid}))["items"]
        mark = (await adapter.read_timeline({"timelineId": tid, "progressFor": [items[0]["id"]]}))["watermark"]
        second = await adapter.list_timelines({**params, "readWatermarks": {tid: mark}})
        self.assertEqual(second["items"][0]["unreadCount"], 0)
        self.assertEqual(reader.snapshot_calls, [None, tid, tid])

    async def test_incremental_watch_diff_window_expansion_and_scoped_cache_isolation(self):
        from wechat.adapter import CatalogState, SessionState, _stream_key

        s_a = Session("a", "Alice")
        s_b = Session("b", "Bob")
        acct = "inc_fixture"
        tid_a = timeline_id(acct, s_a.key)
        tid_b = timeline_id(acct, s_b.key)
        mk_a = _stream_key(tid_a, "message", "msg")

        class IncReader:
            def __init__(self):
                self.rev = "r1"
                self.sig_a = "sig-a-1"
                self.sig_b = "sig-b-1"
                self.scoped_calls = []
                self.hydrate_calls = []
                self.catalog_calls = []
                self.cat = None
                self.next_refresh = None
                self.before_refresh = None

            def make_cat(self, active_since, *, sig_a=None, sig_b=None, b_count=1, a_old=False):
                sa = sig_a or self.sig_a
                sb = sig_b or self.sig_b
                a_tails = [(moment(2), 2)]
                if a_old and active_since <= BASE:
                    a_tails.insert(0, (BASE, 1))
                st_a = SessionState(s_a, tid_a, moment(2), {("message", "msg"): (mk_a, tuple(a_tails))}, sa)
                b_tails = tuple((moment(3 + i), 1 + i) for i in range(b_count))
                st_b = SessionState(
                    s_b, tid_b, moment(3 + b_count - 1),
                    {("message", "msg"): (_stream_key(tid_b, "message", "msg"), b_tails)}, sb,
                )
                return CatalogState(acct, self.rev, "owner", active_since, True, {tid_a: st_a, tid_b: st_b})

            async def identity(self):
                return acct

            async def revision(self, account_key):
                return self.rev

            async def catalog_state(self, account_key, min_since):
                self.catalog_calls.append(min_since)
                self.cat = self.make_cat(min_since, a_old=(min_since <= BASE))
                return self.cat

            async def refresh_catalog(self, account_key, active_since):
                if self.before_refresh is not None:
                    await self.before_refresh()
                if self.next_refresh is not None:
                    out = self.next_refresh
                    self.next_refresh = None
                    return out
                return self.cat, (), self.rev

            async def scoped_index(self, account_key, tid):
                self.scoped_calls.append(tid)
                if tid == tid_a:
                    rec = Record("message", "msg", "a:1", "a", "Alice", moment(2), 2, "", "a", False, None, moment(2), 2)
                    snap = Snapshot(acct, self.sig_a, "owner", (s_a,), (rec,), {(s_a.key, "message", "msg"): 2}, True)
                    return snap, self.sig_a, {"a:1": ("message_0.db", 1)}
                raise BridgeError("not_found")

            async def hydrate_records(self, account_key, tid, record_keys, *, msg_loc=None, expected_sig=None):
                self.hydrate_calls.append((tid, msg_loc, expected_sig))
                rec = Record("message", "msg", "a:1", "a", "Alice", moment(2), 2, "hello", "a", False, None, moment(2), 2)
                return Snapshot(acct, expected_sig or self.sig_a, "owner", (s_a,), (rec,), {}, True)

            async def snapshot(self, account_key, tid=None):
                raise AssertionError("snapshot should not be used")

            def open_media(self, *args):
                raise AssertionError("unused")

        reader = IncReader()
        adapter = WeChatAdapter(reader, poll_interval=0.005)
        # Initial list starts dynamic window at day=1
        res1 = await adapter.list_timelines({"since": moment(1).isoformat(), "readWatermarks": {}, "page": {"limit": 50, "archived": False}})
        by_id = {row["timelineId"]: row for row in res1["items"]}
        self.assertEqual((by_id[tid_a]["unreadCount"], by_id[tid_b]["unreadCount"]), (1, 1))
        self.assertEqual(len(reader.catalog_calls), 1)

        # Unread clear (watermark change) + metadataOnly hit CatalogState with 0 extra catalog/scoped calls
        meta = await adapter.read_timeline({"timelineId": tid_a, "since": moment(1).isoformat(), "readWatermark": {mk_a: 2}, "metadataOnly": True})
        self.assertEqual(meta["row"]["unreadCount"], 0)
        res2 = await adapter.list_timelines({"since": moment(1).isoformat(), "readWatermarks": {tid_a: {mk_a: 2}}, "page": {"limit": 50, "archived": False}})
        self.assertEqual({row["timelineId"]: row for row in res2["items"]}[tid_a]["unreadCount"], 0)
        self.assertEqual(len(reader.catalog_calls), 1)

        # Load tid_a into scoped cache once
        detail = await adapter.read_timeline({"timelineId": tid_a})
        self.assertEqual(detail["items"][0]["content"], "hello")
        self.assertEqual(reader.scoped_calls, [tid_a])
        self.assertEqual(reader.hydrate_calls[0], (tid_a, {"a:1": ("message_0.db", 1)}, "sig-a-1"))

        # Unrelated update on tid_b via watch emits exact changed([tid_b]), keeps tid_a hot in scoped cache
        notifications = asyncio.Queue()
        reader.rev = "r2"
        reader.sig_b = "sig-b-2"
        reader.cat = reader.make_cat(moment(1), sig_b="sig-b-2", b_count=2)
        reader.next_refresh = (reader.cat, (tid_b,), "r2")
        task = asyncio.create_task(adapter.watch(notifications.put))
        try:
            self.assertIsNone(await asyncio.wait_for(notifications.get(), 1))
            reader.rev = "r3"
            reader.sig_b = "sig-b-3"
            reader.cat = reader.make_cat(moment(1), sig_b="sig-b-3", b_count=3)
            reader.next_refresh = (reader.cat, (tid_b,), "r3")
            self.assertEqual(await asyncio.wait_for(notifications.get(), 1), [tid_b])
            # Empty diff is silent
            reader.rev = "r4"
            reader.next_refresh = (reader.cat, (), "r4")
            await asyncio.sleep(0.02)
            self.assertTrue(notifications.empty())
            # tid_a scoped cache stayed HOT!
            prog = await adapter.read_timeline({"timelineId": tid_a, "progressFor": [detail["items"][0]["id"]]})
            self.assertIn("watermark", prog)
            self.assertEqual(reader.scoped_calls, [tid_a])

            # >100 diff collapses to changed(None)
            many = tuple(f"{i:016x}" for i in range(101))
            reader.rev = "r5"
            reader.next_refresh = (reader.cat, many, "r5")
            self.assertIsNone(await asyncio.wait_for(notifications.get(), 1))

            # Window expansion (earlier since) triggers one-time rebuild
            res_exp = await adapter.list_timelines({"since": BASE.isoformat(), "readWatermarks": {}, "page": {"limit": 50, "archived": False}})
            self.assertEqual({row["timelineId"]: row for row in res_exp["items"]}[tid_a]["unreadCount"], 2)
            self.assertEqual(reader.catalog_calls, [moment(1), BASE])

            # Stale concurrent refresh with narrower active_since cannot clobber expanded catalog
            narrow = reader.make_cat(moment(1), sig_b="sig-b-4", b_count=4)
            reader.rev = "r6"
            reader.next_refresh = (narrow, (tid_b,), "r6")
            await asyncio.sleep(0.02)
            self.assertEqual(adapter._catalog.active_since, BASE)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

class SelfReadAndFinderCardTests(unittest.IsolatedAsyncioTestCase):
    def test_timeline_bridge_validates_finder_card_contract(self):
        from timeline_bridge import ProtocolError

        base_entry = {
            "id": "post_01", "kind": "动态", "emojiSet": "wechat",
            "author": "林安", "isSelf": False, "createdAt": "2026-12-27T09:00:00Z", "content": "",
        }
        req = {"timelineId": "0123456789abcdef"}
        valid_video = {
            **base_entry,
            "finderCard": {
                "accountName": "山野手记", "mediaKind": "video",
                "description": "在雪线之上等一场日出。", "verified": True,
                "durationSeconds": 85, "width": 1080, "height": 1920,
                "coverRef": "fc_cover_1", "avatarRef": "fa_avatar_1",
            },
        }
        valid_image = {
            **base_entry, "id": "post_02",
            "finderCard": {
                "accountName": "山间画报", "mediaKind": "image", "mediaCount": 6,
                "width": 1080, "height": 1080, "coverRef": "fc_cover_2",
            },
        }
        result_payload("readTimeline", req, {"items": [valid_video, valid_image]})

        bad_cards = [
            {"accountName": "", "mediaKind": "video"},
            {"accountName": "A", "mediaKind": "audio"},
            {"accountName": "A", "mediaKind": "video", "width": 1080},
            {"accountName": "A", "mediaKind": "video", "width": 0, "height": 100},
            {"accountName": "A", "mediaKind": "video", "mediaCount": 3},
            {"accountName": "A", "mediaKind": "image", "durationSeconds": 10},
            {"accountName": "A", "mediaKind": "video", "durationSeconds": 0},
            {"accountName": "A", "mediaKind": "image", "mediaCount": 1000},
            {"accountName": "A", "mediaKind": "video", "verified": 1},
            {"accountName": "A", "mediaKind": "video", "description": "bad\x00text"},
            {"accountName": "A", "mediaKind": "video", "coverRef": "dup", "avatarRef": "dup"},
            {"accountName": "A", "mediaKind": "video", "extra": "nope"},
            {"accountName": "A", "mediaKind": "video", "coverRef": "prototype"},
        ]
        for bad in bad_cards:
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    result_payload("readTimeline", req, {"items": [{**base_entry, "finderCard": bad}]})

        with self.assertRaises(ProtocolError):
            result_payload("readTimeline", req, {"items": [{
                **base_entry,
                "mediaRefs": [{"ref": "same_ref", "mimeType": "image/jpeg"}],
                "finderCard": {"accountName": "A", "mediaKind": "video", "coverRef": "same_ref"},
            }]})
        with self.assertRaises(ProtocolError):
            result_payload("readTimeline", req, {"items": [{
                **base_entry,
                "linkCard": {"url": "https://example.test", "title": "T", "thumbnailRef": "same_ref"},
                "finderCard": {"accountName": "A", "mediaKind": "video", "avatarRef": "same_ref"},
            }]})

