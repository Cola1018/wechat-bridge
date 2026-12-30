"""Contact timelines over an explicitly authorized, normalized record reader."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import OrderedDict
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping, Protocol

from timeline_bridge import (
    SAFE_MEDIA, BridgeError, Manifest, Media, Stopped, display_text, http_link, https_url, label, list_window, png_icon, scoped_speaker_key, text,
)

_ICON_PATH = Path(__file__).with_name("icon.png")
ICON = png_icon(_ICON_PATH) if _ICON_PATH.is_file() else None
SAFE_MAX = (1 << 53) - 1
PAGE_SIZE = 50
PAGE_BYTE_BUDGET = (2 << 20) - 8192
NO_ACTIVITY = datetime(1970, 1, 1, tzinfo=timezone.utc)
ACCOUNT_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
UNSAFE_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
UNSAFE_MEDIA_NAME = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]')
RecordKey = tuple[str, str, str]  # kind, upstream stream, stable upstream ID
SessionKey = tuple[bool, str]  # is_group, upstream ID
ProgressKey = tuple[SessionKey, str, str]  # session, kind, upstream stream


@dataclass(frozen=True)
class Session:
    id: str
    title: str
    is_group: bool = False
    muted: bool = False
    avatar_url: str | None = None
    preview: str | None = None  # authorized list summary, never inferred from a timeline body

    @property
    def key(self) -> SessionKey:
        return self.is_group, self.id


@dataclass(frozen=True)
class Attachment:
    id: str  # immutable within its record
    mime_type: str
    name: str | None = None
    poster_id: str | None = None  # separately readable image of this video, within the same record
    poster_mime_type: str | None = None  # defaults to image/jpeg when a poster is present


@dataclass(frozen=True)
class LinkCard:
    url: str
    title: str
    source_name: str | None = None
    description: str | None = None
    thumbnail_id: str | None = None
    thumbnail_mime_type: str | None = None


@dataclass(frozen=True)
class FinderCard:
    account_name: str
    media_kind: str  # "video" or "image"
    description: str | None = None
    verified: bool = False
    duration_seconds: int | None = None
    media_count: int | None = None
    width: int | None = None
    height: int | None = None
    cover_id: str | None = None
    cover_mime_type: str | None = None
    avatar_id: str | None = None
    avatar_mime_type: str | None = None


@dataclass(frozen=True)
class Record:
    kind: str  # message, post, interaction
    stream: str  # stable namespace within kind; not a display label
    id: str  # stable, unique within (kind, stream), independent of sort/time
    actor_id: str  # stable upstream identity, never a display name or avatar
    author: str
    created_at: datetime
    order: int  # upstream tie breaker; may be large or duplicate
    content: str
    session_id: str | None = None  # message only
    is_group: bool = False  # group messages only
    recipient_id: str | None = None  # interaction only
    first_available_at: datetime | None = None  # stable eligibility time, not the event time
    read_position: int | None = None  # fixed upstream progress, not derived from order
    reply_to: str | None = None
    attachments: tuple[Attachment, ...] = ()
    link_card: LinkCard | None = None
    author_avatar_url: str | None = None
    like_target: str | None = None  # explicit like on a stable upstream feed ID; interaction only
    liked: bool | None = None
    like_locatable: bool = False
    is_system: bool = False  # message wire presentation only
    finder_card: FinderCard | None = None

    @property
    def key(self) -> RecordKey:
        return self.kind, self.stream, self.id


@dataclass(frozen=True)
class Snapshot:
    account_key: str
    revision: str  # changes for any observable record/session/progress change
    owner_id: str
    sessions: tuple[Session, ...]
    records: Iterable[Record]  # a fresh, consistent iterable for this snapshot
    # A key exists only if all eligible records at or below its inclusive position
    # are present and no record can arrive later within that prefix.
    complete_through: Mapping[ProgressKey, int] = field(default_factory=dict)
    inventory_complete: bool = False  # includes all currently available eligible records
    max_self_seq: int | None = None
    max_self_ts: datetime | None = None


@dataclass(frozen=True, slots=True)
class SessionState:
    session: Session
    timeline_id: str
    latest: datetime | None  # max created_at across non-post records
    # Map (kind, stream) -> (stream_key, tuple of (available_at_or_None, safe_read_position_or_None))
    # Retains only non-self, non-post records with available is None or available >= active_since.
    tails: Mapping[tuple[str, str], tuple[str, tuple[tuple[datetime | None, int | None], ...]]]
    sig: str = ""
    max_self_seq: int | None = None
    max_self_ts: datetime | None = None


@dataclass(frozen=True, slots=True)
class CatalogState:
    account_key: str
    revision: str
    owner_id: str
    active_since: datetime
    inventory_complete: bool
    sessions: Mapping[str, SessionState]  # timeline_id -> SessionState


class AuthorizedReader(Protocol):
    """Account-scoped application reader; methods do not alter the upstream source."""

    async def identity(self) -> str: ...

    async def revision(self, account_key: str) -> str: ...

    async def snapshot(self, account_key: str, timeline_id: str | None = None) -> Snapshot: ...

    def open_media(
        self, account_key: str, session: SessionKey, record: RecordKey, attachment_id: str
    ) -> AbstractAsyncContextManager[AsyncIterator[bytes]]:
        """Recheck account, timeline and attachment or poster membership; release on cancellation."""
        ...


def _hash(label: str, *values: object) -> str:
    data = json.dumps((label, *values), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def timeline_id(account_key: str, session: SessionKey) -> str:
    """Derive the wire ID for an immutable account-local session key."""
    return _hash("wechat-timeline-v2", account_key, session)[:16]


def _safe_position(value: object) -> bool:
    return type(value) is int and 0 <= value <= SAFE_MAX


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("missing timestamp offset")
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def _wire_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and text(value, limit) and not UNSAFE_TEXT.search(value)


def _media_mime(value: object) -> str:
    if isinstance(value, str) and len(value) <= 127:
        mime = value.lower()
        if mime in SAFE_MEDIA:
            return mime
    return "application/octet-stream"


def _media_name(value: object) -> str | None:
    if (isinstance(value, str) and text(value, 255, 1) and value == value.strip()
        and value not in {".", ".."} and not UNSAFE_MEDIA_NAME.search(value)):
        return value
    return None


def _entry_media(entry_id: str, attachments: tuple[Attachment, ...]) -> tuple[list[dict], dict[str, tuple[str, str]]]:
    refs = []
    resources: dict[str, tuple[str, str]] = {}

    def register(source_id: str, mime: str) -> str:
        if not _text(source_id, 512):
            raise ValueError("invalid media identity")
        ref = "m_" + _hash("wechat-media-v1", entry_id, source_id)
        media_id = hashlib.sha256(ref.encode("utf-8")).hexdigest()[:24]
        if media_id in resources:
            raise ValueError("duplicate media identity")
        resources[media_id] = source_id, mime
        return ref

    for attachment in attachments:
        mime = _media_mime(attachment.mime_type)
        ref = dict(ref=register(attachment.id, mime), mimeType=mime)
        name = _media_name(attachment.name)
        if name is not None:
            ref["name"] = name
        if attachment.poster_id is not None:
            poster_mime = ("image/jpeg" if attachment.poster_mime_type is None
                           else _media_mime(attachment.poster_mime_type))
            if not mime.startswith("video/") or not poster_mime.startswith("image/"):
                raise ValueError("invalid poster media type")
            ref["posterRef"] = register(attachment.poster_id, poster_mime)
        refs.append(ref)
    return refs, resources


def _entry_link_card(entry_id: str, card: LinkCard | None, resources: dict[str, tuple[str, str]]) -> dict | None:
    if card is None:
        return None
    if not http_link(card.url) or not display_text(card.title, 512) or not card.title.strip():
        raise ValueError("invalid link card")
    wire: dict = {"url": card.url, "title": card.title}
    if card.source_name is not None:
        if not display_text(card.source_name, 128) or not card.source_name.strip():
            raise ValueError("invalid link card sourceName")
        wire["sourceName"] = card.source_name
    if card.description is not None:
        if not display_text(card.description, 512) or not card.description.strip():
            raise ValueError("invalid link card description")
        wire["description"] = card.description
    if card.thumbnail_id is not None:
        if not _text(card.thumbnail_id, 512):
            raise ValueError("invalid link card thumbnail identity")
        mime = ("image/jpeg" if card.thumbnail_mime_type is None else _media_mime(card.thumbnail_mime_type))
        if not mime.startswith("image/"):
            raise ValueError("invalid link card thumbnail mime type")
        ref = "lc_" + _hash("wechat-link-thumb-v1", entry_id, card.thumbnail_id)
        media_id = hashlib.sha256(ref.encode("utf-8")).hexdigest()[:24]
        if media_id in resources:
            raise ValueError("duplicate media identity")
        resources[media_id] = card.thumbnail_id, mime
        wire["thumbnailRef"] = ref
    return wire


def _entry_finder_card(entry_id: str, card: FinderCard | None, resources: dict[str, tuple[str, str]]) -> dict | None:
    if card is None:
        return None
    if not display_text(card.account_name, 128) or not card.account_name.strip():
        raise ValueError("invalid finder card accountName")
    if card.media_kind not in ("video", "image"):
        raise ValueError("invalid finder card mediaKind")
    wire: dict = {"accountName": card.account_name, "mediaKind": card.media_kind}
    if card.description is not None:
        if not display_text(card.description, 512) or not card.description.strip():
            raise ValueError("invalid finder card description")
        wire["description"] = card.description
    if card.verified is True:
        wire["verified"] = True
    if (card.width is not None) != (card.height is not None):
        raise ValueError("invalid finder card dimensions")
    if card.width is not None and card.height is not None:
        if (type(card.width) is not int or not 1 <= card.width <= 65535
                or type(card.height) is not int or not 1 <= card.height <= 65535):
            raise ValueError("invalid finder card dimensions")
        wire["width"] = card.width
        wire["height"] = card.height
    if card.duration_seconds is not None:
        if card.media_kind != "video" or type(card.duration_seconds) is not int or not 1 <= card.duration_seconds <= 86400:
            raise ValueError("invalid finder card durationSeconds")
        wire["durationSeconds"] = card.duration_seconds
    if card.media_count is not None:
        if card.media_kind != "image" or type(card.media_count) is not int or not 1 <= card.media_count <= 999:
            raise ValueError("invalid finder card mediaCount")
        wire["mediaCount"] = card.media_count

    def register(prefix: str, label_name: str, source_id: str, raw_mime: str | None) -> str:
        if not _text(source_id, 512):
            raise ValueError("invalid finder card media identity")
        mime = "image/jpeg" if raw_mime is None else _media_mime(raw_mime)
        if not mime.startswith("image/"):
            raise ValueError("invalid finder card media mime type")
        ref = prefix + _hash(label_name, entry_id, source_id)
        media_id = hashlib.sha256(ref.encode("utf-8")).hexdigest()[:24]
        if media_id in resources:
            raise ValueError("duplicate media identity")
        resources[media_id] = source_id, mime
        return ref

    if card.cover_id is not None:
        wire["coverRef"] = register("fc_", "wechat-finder-cover-v1", card.cover_id, card.cover_mime_type)
    if card.avatar_id is not None:
        wire["avatarRef"] = register("fa_", "wechat-finder-avatar-v1", card.avatar_id, card.avatar_mime_type)
    return wire


@dataclass(frozen=True)
class _Entry:
    record: Record
    id: str
    timestamp: datetime
    progress_key: str | None
    media_refs: list[dict]
    media: Mapping[str, tuple[str, str]]
    is_self: bool
    like_target: str | None
    link_card: dict | None = None
    finder_card: dict | None = None

    @property
    def sort_key(self) -> tuple[datetime, int, str]:
        return self.timestamp, self.record.order, self.id

    def wire(self, tid: str, *, actions: list[dict] | None = None) -> dict:
        record = self.record
        is_system = record.kind == "message" and record.is_system
        result = dict(
            id=self.id, kind="系统消息" if is_system else {"message": "", "post": "动态", "interaction": "互动"}[record.kind],
            author="系统消息" if is_system else record.author, isSelf=self.is_self and not is_system,
            createdAt=_iso(self.timestamp), content=record.content, emojiSet="wechat",
        )
        if is_system:
            return result
        if not self.is_self and record.actor_id.strip():
            result["speakerKey"] = scoped_speaker_key(tid, "wechat", record.actor_id)
        if self.like_target is not None:
            result["kind"] = "点赞"
            result["likeTarget"] = self.like_target
        if https_url(record.author_avatar_url):
            result["authorAvatarUrl"] = record.author_avatar_url
        if record.reply_to is not None:
            result["replyTo"] = record.reply_to
        if self.media_refs:
            result["mediaRefs"] = self.media_refs
        if self.link_card is not None:
            result["linkCard"] = self.link_card
        if self.finder_card is not None:
            result["finderCard"] = self.finder_card
        if actions:
            result["actions"] = actions
        return result


@dataclass
class _Line:
    session: Session
    id: str
    entries: list[_Entry] = field(default_factory=list)
    frontiers: dict[str, int] = field(default_factory=dict)

    def finish(self) -> None:
        self.entries.sort(key=lambda entry: entry.sort_key)
        stream_keys = set(self.frontiers)
        unsafe_positions = set()
        for entry in self.entries:
            key = entry.progress_key
            if key is None:
                continue
            stream_keys.add(key)
            if not _safe_position(entry.record.read_position):
                unsafe_positions.add(key)
        for key in unsafe_positions:
            self.frontiers.pop(key, None)
        if len(stream_keys) > 16:
            self.frontiers.clear()

    def watermark_through(self, anchors: set[str]) -> dict[str, int]:
        if not self.frontiers:
            return {}
        # The newest validated anchor bounds every stream, even when the
        # anchor itself is a post or an outgoing message. The least position
        # after it excludes both split ties and out-of-order backfills.
        marks: dict[str, int] = {}
        next_positions: dict[str, int] = {}
        for entry in reversed(self.entries):
            if entry.id in anchors:
                latest_id = entry.id
                break
            key, pos = entry.progress_key, entry.record.read_position
            if key in self.frontiers and pos is not None:
                next_positions[key] = min(next_positions.get(key, pos), pos)
        else:
            return {}
        for entry in self.entries:
            key, pos = entry.progress_key, entry.record.read_position
            if (key in self.frontiers and pos is not None and pos <= self.frontiers[key]
                    and (key not in next_positions or pos < next_positions[key])):
                marks[key] = max(marks.get(key, pos), pos)
            if entry.id == latest_id:
                break
        return marks

def _session_key(record: Record, owner: str) -> SessionKey | None:
    if record.kind == "message":
        if not _text(record.session_id, 512):
            raise ValueError("missing session")
        assert record.session_id is not None
        return record.is_group, record.session_id
    if record.kind == "post":
        return (False, record.actor_id) if record.actor_id != owner else None
    if record.kind == "interaction" and _text(record.recipient_id, 512):
        if record.actor_id == owner:
            assert record.recipient_id is not None
            return (False, record.recipient_id) if record.recipient_id != owner else None
        if record.recipient_id == owner:
            return False, record.actor_id
        return None
    raise ValueError("invalid record kind or interaction recipient")


def _stream_key(timeline_id: str, kind: str, stream: str) -> str:
    return "k" + _hash("progress-v1", timeline_id, kind, stream)[:39]


def _validate_snapshot(snapshot: Snapshot) -> None:
    if not _text(snapshot.owner_id, 512) or not _text(snapshot.revision, 512):
        raise ValueError("invalid snapshot identity")
    if type(snapshot.inventory_complete) is not bool:
        raise ValueError("invalid inventory status")


def _sessions(snapshot: Snapshot) -> dict[SessionKey, tuple[Session, str]]:
    result = {}
    for session in snapshot.sessions:
        if session.key in result or not _text(session.id, 512) or not label(session.title):
            raise ValueError("invalid or duplicate session")
        if type(session.is_group) is not bool or type(session.muted) is not bool:
            raise ValueError("invalid session metadata")
        if session.avatar_url is not None and not https_url(session.avatar_url):
            raise ValueError("invalid session avatar")
        result[session.key] = session, timeline_id(snapshot.account_key, session.key)
    return result


def _records(snapshot: Snapshot, sessions: Mapping[SessionKey, object], *, scoped: bool = False) -> Iterator[tuple[Record, SessionKey]]:
    keys: set[RecordKey] = set()
    owner = snapshot.owner_id
    for record in snapshot.records:
        key = record.key
        if key in keys:
            raise ValueError("duplicate source record identity")
        keys.add(key)
        if not all(_text(value, 512) for value in (record.id, record.stream, record.actor_id)):
            raise ValueError("invalid record identity")
        if type(record.is_group) is not bool:
            raise ValueError("invalid record group flag")
        scope = _session_key(record, owner)
        if scope is None:
            if scoped:
                raise ValueError("record outside requested session")
            continue
        if scope not in sessions:
            raise ValueError("missing session metadata")
        if record.kind == "message" and not scope[0] and record.actor_id not in (scope[1], owner):
            raise ValueError("direct message author outside session")
        yield record, scope


def compute_row(state: SessionState, since: datetime, saved: Mapping[str, int]) -> dict:
    unread = 0
    uncertain = False
    self_seq = state.max_self_seq if _safe_position(state.max_self_seq) else None
    self_ts = _utc(state.max_self_ts) if state.max_self_ts is not None else None
    for (kind, _stream), (key, entries) in state.tails.items():
        saved_mark = saved.get(key) if saved else None
        if kind == "message" and self_seq is not None:
            mark = self_seq if saved_mark is None else max(saved_mark, self_seq)
        else:
            mark = saved_mark
        for available, position in entries:
            if available is not None and available < since:
                continue
            if kind == "interaction" and self_ts is not None and available is not None and available < self_ts:
                continue
            if mark is not None:
                if position is not None:
                    if position > mark:
                        unread += 1
                else:
                    uncertain = True
            elif available is None:
                uncertain = True
            else:
                unread += 1
    if uncertain and not unread:
        raise BridgeError("unavailable")
    dot = unread > 0 and uncertain
    row = dict(
        timelineId=state.timeline_id, title=state.session.title, isGroup=state.session.is_group,
        muted=state.session.muted, lastActivityAt=_iso(state.latest or NO_ACTIVITY),
        unreadCount=0 if dot else unread, dotOnly=dot,
    )
    if state.session.avatar_url:
        row["avatarUrl"] = state.session.avatar_url
    if state.session.preview:
        # Match the Gateway's UTF-16 bound without splitting an emoji.
        line = " ".join(UNSAFE_TEXT.sub(" ", state.session.preview).split())
        preview = line.encode("utf-16-le", "replace")[:1000].decode("utf-16-le", "ignore").strip()
        if preview:
            row["preview"] = preview
    return row


class _SessionAccumulator:
    __slots__ = ("session", "id", "latest", "tails", "keys")

    def __init__(self, session: Session, tid: str) -> None:
        self.session = session
        self.id = tid
        self.latest: datetime | None = None
        self.tails: dict[tuple[str, str], list[tuple[datetime | None, int | None]]] = {}
        self.keys: dict[tuple[str, str], str] = {}

    def add(self, record: Record, owner: str, active_since: datetime) -> None:
        if record.kind == "post":
            return
        timestamp = _utc(record.created_at)
        if self.latest is None or timestamp > self.latest:
            self.latest = timestamp
        if record.actor_id == owner:
            return
        available = _utc(record.first_available_at) if record.first_available_at is not None else None
        if available is not None and available < active_since:
            return
        pos = record.read_position if _safe_position(record.read_position) else None
        stream = (record.kind, record.stream)
        bucket = self.tails.get(stream)
        if bucket is None:
            self.tails[stream] = [(available, pos)]
            self.keys[stream] = _stream_key(self.id, *stream)
        else:
            bucket.append((available, pos))

    def freeze(
        self, sig: str = "", *, max_self_seq: int | None = None, max_self_ts: datetime | None = None,
    ) -> SessionState:
        tails = {stream: (self.keys[stream], tuple(entries)) for stream, entries in self.tails.items()}
        return SessionState(self.session, self.id, self.latest, tails, sig, max_self_seq=max_self_seq, max_self_ts=max_self_ts)


def _fold_session_state(
    session: Session,
    tid: str,
    records: Iterable[Record],
    owner: str,
    active_since: datetime,
    sig: str = "",
    *,
    max_self_seq: int | None = None,
    max_self_ts: datetime | None = None,
) -> SessionState:
    acc = _SessionAccumulator(session, tid)
    for record in records:
        acc.add(record, owner, active_since)
    return acc.freeze(sig, max_self_seq=max_self_seq, max_self_ts=max_self_ts)


def _fold_snapshot_catalog(
    snapshot: Snapshot, sessions: Mapping[SessionKey, tuple[Session, str]], active_since: datetime,
) -> CatalogState:
    if not snapshot.inventory_complete:
        raise BridgeError("unavailable")
    accs = {scope: _SessionAccumulator(session, tid) for scope, (session, tid) in sessions.items()}
    for record, scope in _records(snapshot, accs):
        accs[scope].add(record, snapshot.owner_id, active_since)
    frozen = {acc.id: acc.freeze() for acc in accs.values()}
    return CatalogState(
        account_key=snapshot.account_key,
        revision=snapshot.revision,
        owner_id=snapshot.owner_id,
        active_since=active_since,
        inventory_complete=True,
        sessions=frozen,
    )


class _Projection:
    def __init__(self, snapshot: Snapshot, sessions: Mapping[SessionKey, tuple[Session, str]], *, since: datetime | None,
                 saved: Mapping[str, int], metadata_only: bool) -> None:
        account = snapshot.account_key
        self.complete = snapshot.inventory_complete
        if not sessions:
            # Validate even an empty answer: no records or progress may be mixed in.
            for _ in _records(snapshot, sessions, scoped=True):
                raise ValueError("record outside requested session")
            if snapshot.complete_through:
                raise ValueError("progress outside requested session")
            raise BridgeError("not_found" if self.complete else "unavailable")
        scope, (session, tid) = next(iter(sessions.items()))
        target = _Line(session, tid)
        acc = _SessionAccumulator(session, tid) if since is not None else None
        if acc is not None and not self.complete:
            raise BridgeError("unavailable")
        for (session_key, kind, stream), frontier in snapshot.complete_through.items():
            if session_key != scope or kind not in {"message", "interaction"} or not _text(stream, 512):
                raise ValueError("unknown progress scope")
            if not _safe_position(frontier):
                raise ValueError("invalid progress frontier")
            if not metadata_only:
                target.frontiers[_stream_key(tid, kind, stream)] = frontier
        for record, _ in _records(snapshot, sessions, scoped=True):
            if acc is not None:
                acc.add(record, snapshot.owner_id, since)
            if metadata_only:
                continue
            if (not _wire_text(record.author, 128) or not _wire_text(record.content, 16384)
                or (record.reply_to is not None and not _wire_text(record.reply_to, 1024))
                or type(record.order) is not int
                or len(record.attachments) > 20):
                raise ValueError("invalid record content or ordering metadata")
            line = target
            entry_id = "e_" + _hash("wechat-entry-v1", account, scope, record.key)
            media_refs, media = _entry_media(entry_id, record.attachments)
            link_card = _entry_link_card(entry_id, record.link_card, media)
            finder_card = _entry_finder_card(entry_id, record.finder_card, media)
            like_target = None
            feed_id = record.like_target
            if record.kind == "interaction" and isinstance(feed_id, str) and 0 < len(feed_id) <= 512 and feed_id.strip():
                like_target = "l_" + _hash("wechat-like-v1", account, scope, feed_id)
            is_self = record.actor_id == snapshot.owner_id
            progress_key = None
            if not is_self and record.kind != "post":
                progress_key = _stream_key(line.id, record.kind, record.stream)
            line.entries.append(_Entry(
                record, entry_id, _utc(record.created_at), progress_key, media_refs, media, is_self, like_target, link_card, finder_card,
            ))
        target.finish()
        self.line = target
        self.row = (
            compute_row(acc.freeze(max_self_seq=snapshot.max_self_seq, max_self_ts=snapshot.max_self_ts), since, saved)
            if acc is not None and since is not None
            else None
        )


class WeChatAdapter:
    """Async timeline_bridge adapter; one adapter instance serves one paired account."""

    def __init__(
        self,
        reader: AuthorizedReader,
        *,
        title: str = "微信",
        icon: str | None = ICON,
        poll_interval: float = 2.0,
        enable_actions: bool = False,
        action_actor_id: str | None = None,
        action_runner: Callable[[str, dict], Awaitable[dict]] | None = None,
    ) -> None:
        if not label(title) or not 0 < poll_interval < float("inf"):
            raise ValueError("invalid adapter options")
        if icon is not None and not isinstance(icon, str):
            raise ValueError("invalid adapter icon")
        if action_actor_id is not None and (not isinstance(action_actor_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", action_actor_id)):
            raise ValueError("invalid action_actor_id")
        self._reader = reader
        self._title = title
        self._icon = icon
        self._poll_interval = poll_interval
        self._enable_actions = bool(enable_actions)
        self._action_actor_id = action_actor_id
        self._action_runner = action_runner
        self._account: str | None = None
        self._timeline_keys: dict[str, SessionKey] = {}
        self._collision = False
        self._rows_lock = asyncio.Lock()
        self._catalog: CatalogState | None = None
        self._scoped_cache: OrderedDict[tuple[str, str, str], dict] = OrderedDict()
        self._action_lock = asyncio.Lock()
        self._action_states: dict[str, str] = {}
        self._action_notes: dict[str, str] = {}
        self._action_idem: OrderedDict[str, dict] = OrderedDict()
        self._action_tasks: set[asyncio.Task] = set()
        self._changed_cb: Callable[[list[str] | None], Awaitable[None]] | None = None

    async def _current_account(self) -> str:
        try:
            account = await self._reader.identity()
            if not isinstance(account, str) or not ACCOUNT_KEY.fullmatch(account):
                raise ValueError("invalid account identity")
            if self._account is None:
                self._account = account
            return account
        except BridgeError:
            raise
        except Exception:
            raise BridgeError("unavailable") from None

    async def manifest(self) -> Manifest:
        if self._collision:
            raise Stopped("Duplicate WeChat timeline ID")
        return Manifest(await self._current_account(), self._title, self._icon)

    async def _bound_account(self) -> str:
        account = await self._current_account()
        # Manifest exposes a changed identity so the SDK stops the old binding.
        if account != self._account:
            raise BridgeError("denied")
        if self._collision:
            raise BridgeError("unavailable")
        return account

    async def _snapshot(self, account: str, tid: str | None = None):
        snapshot = await self._reader.snapshot(account, tid)
        if snapshot.account_key != account or await self._bound_account() != account:
            raise BridgeError("denied")
        _validate_snapshot(snapshot)
        if tid is not None and len(snapshot.sessions) > 1:
            raise BridgeError("unavailable")
        sessions = _sessions(snapshot)
        keys = {}
        for key, (_, local_id) in sessions.items():
            if local_id in keys or self._timeline_keys.get(local_id, key) != key:
                self._collision = True
                raise BridgeError("unavailable")
            keys[local_id] = key
        if tid is not None and keys and tid not in keys:
            raise BridgeError("unavailable")
        self._timeline_keys.update(keys)
        return snapshot, sessions

    async def _view(self, timeline_id: str, *, since: datetime | None = None,
                    saved: Mapping[str, int] | None = None, metadata_only: bool = False) -> _Projection:
        account = await self._bound_account()
        try:
            snapshot, sessions = await self._snapshot(account, timeline_id)
            return _Projection(snapshot, sessions, since=since, saved=saved or {}, metadata_only=metadata_only)
        except BridgeError:
            raise
        except Exception:
            raise BridgeError("unavailable") from None

    def _has_catalog_state(self) -> bool:
        return callable(getattr(self._reader, "catalog_state", None)) and callable(
            getattr(self._reader, "refresh_catalog", None)
        )

    def _has_scoped_index(self) -> bool:
        return callable(getattr(self._reader, "scoped_index", None)) and callable(
            getattr(self._reader, "hydrate_records", None)
        )

    def _register_catalog_keys(self, catalog: CatalogState) -> None:
        if not catalog.inventory_complete:
            raise BridgeError("unavailable")
        keys: dict[str, SessionKey] = {}
        for tid, st in catalog.sessions.items():
            key = st.session.key
            if tid in keys or self._timeline_keys.get(tid, key) != key:
                self._collision = True
                raise BridgeError("unavailable")
            keys[tid] = key
        self._timeline_keys.update(keys)

    async def _ensure_catalog(self, account: str, since: datetime) -> CatalogState:
        if self._has_catalog_state():
            cur = self._catalog
            if cur is not None and cur.account_key == account and since >= cur.active_since:
                return cur
            async with self._rows_lock:
                account = await self._bound_account()
                cur = self._catalog
                if cur is not None and cur.account_key == account and since >= cur.active_since:
                    return cur
                try:
                    new_cat = await self._reader.catalog_state(account, since)  # type: ignore[attr-defined]
                    if new_cat.account_key != account or await self._bound_account() != account:
                        raise BridgeError("denied")
                    self._register_catalog_keys(new_cat)
                    self._catalog = new_cat
                    return new_cat
                except BridgeError:
                    raise
                except Exception:
                    raise BridgeError("unavailable") from None
        async with self._rows_lock:
            account = await self._bound_account()
            try:
                revision = await self._reader.revision(account)
                if not _text(revision, 512):
                    raise ValueError("invalid revision")
                cur = self._catalog
                if cur is not None and cur.account_key == account and cur.revision == revision and since >= cur.active_since:
                    await self._bound_account()
                    return cur
                self._catalog = None
                snapshot, sessions = await self._snapshot(account)
                new_cat = _fold_snapshot_catalog(snapshot, sessions, since)
                self._catalog = new_cat
                return new_cat
            except BridgeError:
                raise
            except Exception:
                raise BridgeError("unavailable") from None

    async def _list_rows(self, since: datetime, saved: dict) -> tuple[dict, ...]:
        account = await self._bound_account()
        if self._has_catalog_state():
            catalog = self._catalog
            if catalog is None or catalog.account_key != account or since < catalog.active_since:
                catalog = await self._ensure_catalog(account, since)
            return tuple(compute_row(st, since, saved.get(tid, {})) for tid, st in catalog.sessions.items())
        catalog = await self._ensure_catalog(account, since)
        return tuple(compute_row(st, since, saved.get(tid, {})) for tid, st in catalog.sessions.items())

    async def list_timelines(self, params: dict) -> dict:
        since = _utc(datetime.fromisoformat(params["since"].replace("Z", "+00:00")))
        rows = await self._list_rows(since, params["readWatermarks"])
        return list_window(rows, params)

    def _has_fast_scoped(self) -> bool:
        return self._has_scoped_index() or (
            callable(getattr(self._reader, "scoped_meta", None))
            and callable(getattr(self._reader, "hydrate_records", None))
        )

    def _safe_note(self, raw: object, fallback: str = "点赞失败") -> str:
        s = re.sub(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]+", " ", str(raw or "")).strip() or fallback
        if len(s) > 120:
            s = s[:120]
        while len(s.encode("utf-16-le", errors="surrogatepass")) > 240:
            s = s[:-1]
        return s.strip() or fallback

    def _post_actions(self, entry: _Entry) -> list[dict] | None:
        if not self._enable_actions or entry.is_self or entry.record.kind != "post":
            return None
        liked = entry.record.liked
        if liked is None:
            return None
        state = self._action_states.get(entry.id)
        if liked is True or state == "done":
            if liked is True and state == "done":
                self._action_states.pop(entry.id, None)
            self._action_notes.pop(entry.id, None)
            return [{"id": "like", "label": "已赞", "kind": "button", "style": "secondary",
                     "version": "like:1", "state": "done", "disabled": True}]
        if state == "running":
            return [{"id": "like", "label": "点赞中", "kind": "button", "style": "secondary",
                     "version": "like:0", "state": "running", "disabled": True}]
        if not entry.record.like_locatable:
            return None
        action = {"id": "like", "label": "赞", "kind": "button", "style": "primary",
                  "version": "like:0", "state": "idle"}
        note = self._action_notes.get(entry.id)
        if note:
            action["note"] = note
        return [action]

    def _wire_entry(self, tid: str, entry: _Entry) -> dict:
        return entry.wire(tid, actions=self._post_actions(entry))

    def _record_action_idem(self, key: str, result: dict) -> None:
        self._action_idem[key] = result
        self._action_idem.move_to_end(key)
        while len(self._action_idem) > 256:
            self._action_idem.popitem(last=False)

    async def _resolve_like_entry(self, account: str, tid: str, eid: str) -> tuple[SessionKey, _Entry]:
        if self._has_fast_scoped():
            for _attempt in range(2):
                state = await self._fast_state(account, tid)
                entry = state["entries"].get(eid)
                if entry is None:
                    idx = self._fast_find_entry(account, state, eid)
                    if idx is None:
                        raise BridgeError("not_found" if state["complete"] else "unavailable")
                    entries, ok = await self._fast_hydrate(account, tid, state, [idx])
                    if not ok:
                        continue
                    entry = entries.get(eid)
                    if entry is None:
                        raise BridgeError("not_found" if state["complete"] else "unavailable")
                return state["scope"], entry
            raise BridgeError("unavailable")
        view = await self._view(tid)
        for entry in view.line.entries:
            if entry.id == eid:
                return view.line.session.key, entry
        raise BridgeError("not_found" if view.complete else "unavailable")

    async def _run_like_job(
        self,
        tid: str,
        eid: str,
        idem: str,
        actor_id: str,
        expected_account: str,
        scope: SessionKey,
        record_key: RecordKey,
        expected_version: str,
        expected_target: dict,
    ) -> None:
        try:
            async with self._action_lock:
                # Recheck account, target identity, version, and like state after acquiring the lock.
                try:
                    current_account = await self._bound_account()
                except BridgeError:
                    current_account = ""
                if current_account != expected_account:
                    note = self._safe_note("微信账号已切换，已拒绝")
                    self._action_states.pop(eid, None)
                    self._action_notes[eid] = note
                    self._record_action_idem(idem, {
                        "status": "rejected",
                        "message": note,
                        "version": expected_version,
                        "actions": [{"id": "like", "label": "赞", "kind": "button", "style": "primary",
                                     "version": expected_version, "state": "idle", "note": note}],
                    })
                    return

                fresh_target = dict(expected_target)
                lookup = getattr(self._reader, "sns_like_target", None)
                if callable(lookup):
                    try:
                        fresh_target = await lookup(current_account, scope, record_key)
                    except BridgeError:
                        note = self._safe_note("原动态已不可用，已拒绝")
                        self._action_states.pop(eid, None)
                        self._action_notes[eid] = note
                        self._record_action_idem(idem, {
                            "status": "rejected",
                            "message": note,
                            "version": expected_version,
                            "actions": [{"id": "like", "label": "赞", "kind": "button", "style": "primary",
                                         "version": expected_version, "state": "idle", "note": note}],
                        })
                        return
                    fresh_liked = fresh_target.get("liked")
                    if fresh_liked is True:
                        self._action_states[eid] = "done"
                        self._action_notes.pop(eid, None)
                        self._record_action_idem(idem, {
                            "status": "already_done",
                            "message": "之前已赞过",
                            "version": "like:1",
                            "actions": [{"id": "like", "label": "已赞", "kind": "button", "style": "secondary",
                                         "version": "like:1", "state": "done", "disabled": True}],
                        })
                        return
                    if fresh_liked is None:
                        note = self._safe_note("未读取到当前点赞状态")
                        self._action_states.pop(eid, None)
                        self._action_notes[eid] = note
                        self._record_action_idem(idem, {
                            "status": "unavailable",
                            "message": note,
                            "version": expected_version,
                            "actions": [{"id": "like", "label": "赞", "kind": "button", "style": "primary",
                                         "version": expected_version, "state": "idle", "note": note}],
                        })
                        return
                    if f"like:{int(bool(fresh_liked))}" != expected_version:
                        note = self._safe_note("动态状态已变化，请刷新")
                        self._action_states.pop(eid, None)
                        self._action_notes[eid] = note
                        self._record_action_idem(idem, {
                            "status": "rejected",
                            "message": note,
                            "version": f"like:{int(bool(fresh_liked))}",
                            "actions": [{"id": "like", "label": "赞", "kind": "button", "style": "primary",
                                         "version": f"like:{int(bool(fresh_liked))}", "state": "idle", "note": note}],
                        })
                        return
                    if not fresh_target.get("locatable"):
                        note = self._safe_note("该动态暂不支持定位点赞")
                        self._action_states.pop(eid, None)
                        self._action_notes[eid] = note
                        self._record_action_idem(idem, {
                            "status": "unavailable",
                            "message": note,
                            "version": expected_version,
                        })
                        return
                    if any(
                        fresh_target.get(k) != expected_target.get(k)
                        for k in ("chatId", "feedTid", "displayName", "feedSummary")
                    ):
                        note = self._safe_note("动态目标已变化，已拒绝")
                        self._action_states.pop(eid, None)
                        self._action_notes[eid] = note
                        self._record_action_idem(idem, {
                            "status": "rejected",
                            "message": note,
                            "version": expected_version,
                            "actions": [{"id": "like", "label": "赞", "kind": "button", "style": "primary",
                                         "version": expected_version, "state": "idle", "note": note}],
                        })
                        return

                run_target = {
                    **fresh_target,
                    "accountKey": current_account,
                    "version": expected_version,
                    "idempotencyKey": idem,
                }
                res = await self._action_runner(actor_id, run_target)  # type: ignore[misc]
            ok = isinstance(res, dict) and res.get("ok") is True
            if ok:
                self._action_states[eid] = "done"
                self._action_notes.pop(eid, None)
                msg = "之前已赞过" if res.get("already") else "已点赞"
                self._record_action_idem(idem, {
                    "status": "already_done" if res.get("already") else "done",
                    "message": msg,
                    "version": "like:1",
                    "actions": [{"id": "like", "label": "已赞", "kind": "button", "style": "secondary",
                                 "version": "like:1", "state": "done", "disabled": True}],
                })
            else:
                self._action_states.pop(eid, None)
                err = self._safe_note(res.get("error") if isinstance(res, dict) else "", "点赞失败")
                code = str(res.get("code") if isinstance(res, dict) else "")
                status = "rejected" if code in {"account_changed", "state_changed", "state_unknown", "forbidden"} else "unavailable"
                self._action_notes[eid] = err
                self._record_action_idem(idem, {
                    "status": status,
                    "message": err,
                    "version": expected_version,
                    "actions": [{"id": "like", "label": "赞", "kind": "button", "style": "primary",
                                 "version": expected_version, "state": "idle", "note": err}],
                })
        except asyncio.CancelledError:
            self._action_states.pop(eid, None)
            raise
        except Exception:
            note = self._safe_note("执行点赞时发生异常")
            self._action_states.pop(eid, None)
            self._action_notes[eid] = note
            self._record_action_idem(idem, {
                "status": "unavailable",
                "message": note,
                "version": expected_version,
                "actions": [{"id": "like", "label": "赞", "kind": "button", "style": "primary",
                             "version": expected_version, "state": "idle", "note": note}],
            })
        finally:
            cb = self._changed_cb
            if cb is not None:
                try:
                    await cb([tid])
                except Exception:
                    pass

    async def invoke_action(self, params: dict) -> dict:
        if not self._enable_actions:
            raise BridgeError("denied")
        if self._action_actor_id is None or params["actorId"] != self._action_actor_id:
            raise BridgeError("denied")
        if params["actionId"] != "like":
            raise BridgeError("denied")
        idem = params["idempotencyKey"]
        cached = self._action_idem.get(idem)
        if cached is not None:
            return cached
        account = await self._bound_account()
        tid, eid = params["timelineId"], params["entryId"]
        scope, entry = await self._resolve_like_entry(account, tid, eid)
        if entry.is_self or entry.record.kind != "post":
            raise BridgeError("denied")
        if self._action_states.get(eid) == "running":
            return {"status": "running", "message": "正在点赞中，请稍候", "version": "like:0",
                    "actions": [{"id": "like", "label": "点赞中", "kind": "button", "style": "secondary",
                                 "version": "like:0", "state": "running", "disabled": True}]}
        lookup = getattr(self._reader, "sns_like_target", None)
        if callable(lookup):
            target = await lookup(account, scope, entry.record.key)
            liked = target.get("liked")
            locatable = bool(target.get("locatable"))
        else:
            liked = entry.record.liked
            locatable = entry.record.like_locatable
            target = {"chatId": scope[1], "displayName": entry.record.author, "feedTid": entry.record.id,
                      "feedSummary": entry.record.content[:40], "liked": liked, "locatable": locatable}
        if liked is True or self._action_states.get(eid) == "done":
            res = {"status": "already_done", "message": "之前已赞过", "version": "like:1",
                   "actions": [{"id": "like", "label": "已赞", "kind": "button", "style": "secondary",
                                "version": "like:1", "state": "done", "disabled": True}]}
            self._record_action_idem(idem, res)
            return res
        if liked is None:
            res = {"status": "unavailable", "message": "未读取到当前点赞状态"}
            self._record_action_idem(idem, res)
            return res
        cur_ver = f"like:{int(bool(liked))}"
        if params["version"] != cur_ver:
            res = {"status": "rejected", "message": "动态状态已变化，请刷新",
                   "version": cur_ver, "actions": self._post_actions(entry)}
            self._record_action_idem(idem, res)
            return res
        if not locatable:
            res = {"status": "unavailable", "message": "纯图或无标题动态暂不支持定位点赞"}
            self._record_action_idem(idem, res)
            return res
        if self._action_runner is None:
            res = {"status": "unavailable", "message": "尚未接入本机朋友圈执行器",
                   "version": cur_ver, "actions": self._post_actions(entry)}
            self._record_action_idem(idem, res)
            return res
        self._action_states[eid] = "running"
        self._action_notes.pop(eid, None)
        running_res = {"status": "running", "message": "已提交，等待锁屏微信执行", "version": cur_ver,
                       "actions": [{"id": "like", "label": "点赞中", "kind": "button", "style": "secondary",
                                    "version": cur_ver, "state": "running", "disabled": True}]}
        self._record_action_idem(idem, running_res)
        task = asyncio.create_task(
            self._run_like_job(
                tid, eid, idem, params["actorId"], account, scope, entry.record.key, cur_ver, dict(target)
            )
        )
        self._action_tasks.add(task)
        task.add_done_callback(self._action_tasks.discard)
        return running_res

    def _entry_from_record(self, account: str, scope: SessionKey, tid: str, owner: str, record: Record) -> _Entry:
        if (not _wire_text(record.author, 128) or not _wire_text(record.content, 16384)
            or (record.reply_to is not None and not _wire_text(record.reply_to, 1024))
            or type(record.order) is not int
            or len(record.attachments) > 20):
            raise ValueError("invalid record content or ordering metadata")
        eid = "e_" + _hash("wechat-entry-v1", account, scope, record.key)
        media_refs, media = _entry_media(eid, record.attachments)
        link_card = _entry_link_card(eid, record.link_card, media)
        finder_card = _entry_finder_card(eid, record.finder_card, media)
        like_target = None
        feed_id = record.like_target
        if record.kind == "interaction" and isinstance(feed_id, str) and 0 < len(feed_id) <= 512 and feed_id.strip():
            like_target = "l_" + _hash("wechat-like-v1", account, scope, feed_id)
        is_self = record.actor_id == owner
        progress_key = None if (is_self or record.kind == "post") else _stream_key(tid, record.kind, record.stream)
        return _Entry(record, eid, _utc(record.created_at), progress_key, media_refs, media, is_self, like_target, link_card, finder_card)

    def _validate_scoped(self, account: str, tid: str, snapshot: Snapshot) -> tuple[SessionKey, Session]:
        if snapshot.account_key != account:
            raise BridgeError("denied")
        _validate_snapshot(snapshot)
        if len(snapshot.sessions) > 1:
            raise BridgeError("unavailable")
        sessions = _sessions(snapshot)
        keys = {}
        for key, (_, local_id) in sessions.items():
            if local_id in keys or self._timeline_keys.get(local_id, key) != key:
                self._collision = True
                raise BridgeError("unavailable")
            keys[local_id] = key
        if keys and tid not in keys:
            raise BridgeError("unavailable")
        self._timeline_keys.update(keys)
        if not sessions:
            for _ in _records(snapshot, sessions, scoped=True):
                raise ValueError("record outside requested session")
            if snapshot.complete_through:
                raise ValueError("progress outside requested session")
            raise BridgeError("not_found" if snapshot.inventory_complete else "unavailable")
        scope, (session, _) = next(iter(sessions.items()))
        return scope, session

    async def _fast_state(self, account: str, tid: str) -> dict:
        cur = self._catalog
        if cur is not None and cur.account_key == account:
            st = cur.sessions.get(tid)
            if st is not None and st.sig:
                cached = self._scoped_cache.get((account, tid, st.sig))
                if cached is not None:
                    self._scoped_cache.move_to_end((account, tid, st.sig))
                    return cached
        msg_loc: Mapping[str, tuple[str, int]] | None = None
        if self._has_scoped_index():
            meta_snap, sess_sig, msg_loc = await self._reader.scoped_index(account, tid)  # type: ignore[attr-defined]
        else:
            meta_snap = await self._reader.scoped_meta(account, tid)  # type: ignore[attr-defined]
            sess_sig = meta_snap.revision
        if await self._bound_account() != account:
            raise BridgeError("denied")
        scope, session = self._validate_scoped(account, tid, meta_snap)
        ck = (account, tid, sess_sig)
        cached = self._scoped_cache.get(ck)
        if cached is not None:
            self._scoped_cache.move_to_end(ck)
            return cached
        sessions = {scope: (session, tid)}
        frontiers: dict[str, int] = {}
        for (session_key, kind, stream), frontier in meta_snap.complete_through.items():
            if session_key != scope or kind not in {"message", "interaction"} or not _text(stream, 512):
                raise ValueError("unknown progress scope")
            if not _safe_position(frontier):
                raise ValueError("invalid progress frontier")
            frontiers[_stream_key(tid, kind, stream)] = frontier
        items = []
        stream_keys = set(frontiers)
        unsafe_positions = set()
        for record, _ in _records(meta_snap, sessions, scoped=True):
            if type(record.order) is not int:
                raise ValueError("invalid record content or ordering metadata")
            ts = _utc(record.created_at)
            is_self = record.actor_id == meta_snap.owner_id
            pkey = None if (is_self or record.kind == "post") else _stream_key(tid, record.kind, record.stream)
            if pkey is not None:
                stream_keys.add(pkey)
                if not _safe_position(record.read_position):
                    unsafe_positions.add(pkey)
            items.append((ts, record.order, pkey, record))
        for key in unsafe_positions:
            frontiers.pop(key, None)
        if len(stream_keys) > 16:
            frontiers.clear()
        items.sort(key=lambda x: (x[0], x[1]))
        state = dict(
            revision=meta_snap.revision,
            sig=sess_sig,
            msg_loc=msg_loc,
            owner=meta_snap.owner_id,
            complete=meta_snap.inventory_complete,
            scope=scope,
            session=session,
            frontiers=frontiers,
            items=items,  # list of (ts, order, pkey, meta_record)
            entries={},   # dict[entry_id, _Entry]
            ids={},       # dict[entry_id, index] (populated lazily on lookup)
            max_self_seq=meta_snap.max_self_seq,
            max_self_ts=meta_snap.max_self_ts,
        )
        self._scoped_cache[ck] = state
        self._scoped_cache.move_to_end(ck)
        while len(self._scoped_cache) > 6:
            self._scoped_cache.popitem(last=False)
        return state

    def _fast_entry_id(self, account: str, state: dict, idx: int) -> str:
        ids = state["ids"]
        rk = state["items"][idx][3].key
        eid = "e_" + _hash("wechat-entry-v1", account, state["scope"], rk)
        ids[eid] = idx
        return eid

    def _fast_sort_window(self, account: str, state: dict, lo: int, hi: int) -> list[tuple[int, str]]:
        """Sort index slice [lo, hi) expanded across equal (ts, order) boundaries."""
        items = state["items"]
        n = len(items)
        if lo >= hi or n == 0:
            return []
        lo = max(0, lo)
        hi = min(n, hi)
        left_key = (items[lo][0], items[lo][1])
        while lo > 0 and (items[lo - 1][0], items[lo - 1][1]) == left_key:
            lo -= 1
        right_key = (items[hi - 1][0], items[hi - 1][1])
        while hi < n and (items[hi][0], items[hi][1]) == right_key:
            hi += 1
        out = [(i, self._fast_entry_id(account, state, i)) for i in range(lo, hi)]
        out.sort(key=lambda pair: (items[pair[0]][0], items[pair[0]][1], pair[1]))
        return out

    async def _fast_hydrate(self, account: str, tid: str, state: dict, idxs: list[int]) -> tuple[dict[str, _Entry], bool]:
        entries = state["entries"]
        items = state["items"]
        needed: set[RecordKey] = set()
        result_ids: list[str] = []
        for idx in idxs:
            eid = self._fast_entry_id(account, state, idx)
            result_ids.append(eid)
            if eid not in entries:
                needed.add(items[idx][3].key)
        if needed:
            if self._has_scoped_index():
                hyd = await self._reader.hydrate_records(  # type: ignore[attr-defined]
                    account, tid, needed, msg_loc=state["msg_loc"], expected_sig=state["sig"],
                )
            else:
                hyd = await self._reader.hydrate_records(account, tid, needed)  # type: ignore[attr-defined]
            if await self._bound_account() != account:
                raise BridgeError("denied")
            if hyd.revision != state["revision"]:
                return {}, False
            scope, _ = self._validate_scoped(account, tid, hyd)
            if scope != state["scope"]:
                raise BridgeError("unavailable")
            for record, _ in _records(hyd, {scope: (state["session"], tid)}, scoped=True):
                entry = self._entry_from_record(account, scope, tid, hyd.owner_id, record)
                entries[entry.id] = entry
            if len(entries) > 512:
                # Keep newest hydrated batch bounded
                keep = set(result_ids)
                for k in list(entries.keys()):
                    if k not in keep and len(entries) > 256:
                        del entries[k]
        return entries, True

    def _compute_detail_row(self, account: str, tid: str, state: dict, since: datetime, saved: Mapping[str, int]) -> dict:
        cur = self._catalog
        if cur is not None and cur.account_key == account and since >= cur.active_since:
            st = cur.sessions.get(tid)
            if st is not None and st.sig == state["sig"]:
                return compute_row(st, since, saved)
        if not state["complete"]:
            raise BridgeError("unavailable")
        folded = _fold_session_state(
            state["session"],
            tid,
            (rec for _ts, _ord, _pkey, rec in state["items"]),
            state["owner"],
            since,
            state["sig"],
            max_self_seq=state["max_self_seq"],
            max_self_ts=state["max_self_ts"],
        )
        return compute_row(folded, since, saved)

    def _fast_find_entry(self, account: str, state: dict, eid: str) -> int | None:
        cached = state["ids"].get(eid)
        if cached is not None:
            return cached
        items = state["items"]
        for idx in range(len(items) - 1, -1, -1):
            if self._fast_entry_id(account, state, idx) == eid:
                return idx
        return None

    async def _fast_read_timeline(self, params: dict, since: datetime | None, metadata_only: bool) -> dict:
        account = await self._bound_account()
        tid = params["timelineId"]
        saved = params.get("readWatermark", {})
        if metadata_only and since is not None and self._has_catalog_state():
            catalog = self._catalog
            if catalog is None or catalog.account_key != account or since < catalog.active_since:
                catalog = await self._ensure_catalog(account, since)
            st = catalog.sessions.get(tid)
            if st is None:
                raise BridgeError("not_found" if catalog.inventory_complete else "unavailable")
            return {"items": [], "row": compute_row(st, since, saved)}
        for _attempt in range(2):
            state = await self._fast_state(account, tid)
            row = self._compute_detail_row(account, tid, state, since, saved) if since is not None else None
            if metadata_only:
                return {"items": [], "row": row}
            items = state["items"]
            if "progressFor" in params:
                ids = params["progressFor"]
                if not 1 <= len(ids) <= 20:
                    raise BridgeError("invalid_cursor")
                frontiers = state["frontiers"]
                if not frontiers or not items:
                    return {}
                wanted = set(ids)
                candidates = []
                for eid in wanted:
                    idx = self._fast_find_entry(account, state, eid)
                    if idx is not None:
                        candidates.append((items[idx][0], items[idx][1], idx, eid))
                if not candidates:
                    return {}
                max_key = max((ts, ord_) for ts, ord_, _idx, _eid in candidates)
                top = [(idx, eid) for ts, ord_, idx, eid in candidates if (ts, ord_) == max_key]
                sample_idx = top[0][0]
                has_tie = (
                    (sample_idx > 0 and (items[sample_idx - 1][0], items[sample_idx - 1][1]) == max_key)
                    or (sample_idx + 1 < len(items) and (items[sample_idx + 1][0], items[sample_idx + 1][1]) == max_key)
                )
                if has_tie:
                    group = self._fast_sort_window(account, state, sample_idx, sample_idx + 1)
                    group_start = min(gi for gi, _geid in group)
                    group_end = max(gi for gi, _geid in group) + 1
                    latest_pos = max(p for p, (_gi, geid) in enumerate(group) if geid in wanted)
                    upto_group = group[:latest_pos + 1]
                    after_group = group[latest_pos + 1:]
                else:
                    group_start = sample_idx
                    group_end = sample_idx + 1
                    upto_group = [top[0]]
                    after_group = []
                next_positions: dict[str, int] = {}
                for gi, _geid in after_group:
                    _ts, _ord, key, rec = items[gi]
                    pos = rec.read_position
                    if key in frontiers and pos is not None:
                        next_positions[key] = min(next_positions.get(key, pos), pos)
                for idx in range(group_end, len(items)):
                    _ts, _ord, key, rec = items[idx]
                    pos = rec.read_position
                    if key in frontiers and pos is not None:
                        next_positions[key] = min(next_positions.get(key, pos), pos)
                marks: dict[str, int] = {}
                for idx in range(group_start):
                    _ts, _ord, key, rec = items[idx]
                    pos = rec.read_position
                    if (key in frontiers and pos is not None and pos <= frontiers[key]
                            and (key not in next_positions or pos < next_positions[key])):
                        marks[key] = max(marks.get(key, pos), pos)
                for gi, _geid in upto_group:
                    _ts, _ord, key, rec = items[gi]
                    pos = rec.read_position
                    if (key in frontiers and pos is not None and pos <= frontiers[key]
                            and (key not in next_positions or pos < next_positions[key])):
                        marks[key] = max(marks.get(key, pos), pos)
                return {"watermark": marks} if marks else {}
            if "range" in params:
                ids = params["range"]["entryIds"]
                if params.get("before") is not None or not 1 <= len(ids) <= 20 or len(set(ids)) != len(ids):
                    raise BridgeError("invalid_cursor")
                idxs = []
                for eid in ids:
                    idx = self._fast_find_entry(account, state, eid)
                    if idx is None:
                        raise BridgeError("not_found" if state["complete"] else "unavailable")
                    idxs.append(idx)
                entries, ok = await self._fast_hydrate(account, tid, state, idxs)
                if not ok:
                    continue
                if any(eid not in entries for eid in ids):
                    raise BridgeError("not_found" if state["complete"] else "unavailable")
                return {"items": [self._wire_entry(tid, entries[eid]) for eid in ids]}
            end = len(items)
            before = params.get("before")
            if before is not None:
                found_idx = self._fast_find_entry(account, state, before)
                if found_idx is None:
                    raise BridgeError("invalid_cursor")
                # Resolve exact position within any equal (ts, order) tie group.
                group = self._fast_sort_window(account, state, found_idx, found_idx + 1)
                pos_in_group = next(p for p, (_, eid) in enumerate(group) if eid == before)
                base_start = group[0][0]
                window_pairs = group[:pos_in_group]
                earliest_idx = base_start
                if len(window_pairs) < PAGE_SIZE and base_start > 0:
                    need = PAGE_SIZE - len(window_pairs)
                    prev_pairs = self._fast_sort_window(account, state, max(0, base_start - need), base_start)
                    if prev_pairs:
                        earliest_idx = prev_pairs[0][0]
                    window_pairs = prev_pairs + window_pairs
                selected = window_pairs[-PAGE_SIZE:]
                prefix_has_more = (len(window_pairs) > PAGE_SIZE) or (earliest_idx > 0)
            else:
                window_pairs = self._fast_sort_window(account, state, max(0, end - PAGE_SIZE), end)
                selected = window_pairs[-PAGE_SIZE:]
                prefix_has_more = (window_pairs[0][0] > 0 if window_pairs else False) or len(window_pairs) > PAGE_SIZE
            idxs = [i for i, _ in selected]
            entries, ok = await self._fast_hydrate(account, tid, state, idxs)
            if not ok:
                continue
            out_items = []
            budget = PAGE_BYTE_BUDGET
            taken = 0
            for _, eid in reversed(selected):
                entry = entries.get(eid)
                if entry is None:
                    continue
                item = self._wire_entry(tid, entry)
                size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
                if size > budget:
                    break
                out_items.append(item)
                budget -= size
                taken += 1
            result = {"items": out_items[::-1]}
            if row is not None:
                result["row"] = row
            if prefix_has_more or taken < len(selected):
                result["hasMore"] = True
            return result
        raise BridgeError("unavailable")

    async def read_timeline(self, params: dict) -> dict:
        since = _utc(datetime.fromisoformat(params["since"].replace("Z", "+00:00"))) if "since" in params else None
        metadata_only = params.get("metadataOnly", False)
        if self._has_fast_scoped():
            try:
                return await self._fast_read_timeline(params, since, metadata_only)
            except BridgeError:
                raise
            except Exception:
                raise BridgeError("unavailable") from None
        view = await self._view(params["timelineId"], since=since, saved=params.get("readWatermark", {}),
                                metadata_only=metadata_only)
        if metadata_only:
            return {"items": [], "row": view.row}
        line = view.line
        if "progressFor" in params:
            ids = params["progressFor"]
            if not 1 <= len(ids) <= 20:
                raise BridgeError("invalid_cursor")
            watermark = line.watermark_through(set(ids))
            return {"watermark": watermark} if watermark else {}
        before = params.get("before")
        if "range" in params:
            ids = params["range"]["entryIds"]
            if before is not None or not 1 <= len(ids) <= 20 or len(set(ids)) != len(ids):
                raise BridgeError("invalid_cursor")
            entries = {entry.id: entry for entry in line.entries}
            if any(entry_id not in entries for entry_id in ids):
                raise BridgeError("not_found" if view.complete else "unavailable")
            return {"items": [self._wire_entry(line.id, entries[entry_id]) for entry_id in ids]}
        end = len(line.entries)
        if before is not None:
            for index, entry in enumerate(line.entries):
                if entry.id == before:
                    end = index
                    break
            else:
                raise BridgeError("invalid_cursor")
        # Keep newest entries, shortening a page when UTF-8 or JSON escaping
        # would exceed the frame budget. The first returned ID anchors the actual edge.
        items = []
        begin, budget = end, PAGE_BYTE_BUDGET
        for entry in reversed(line.entries[max(0, end - PAGE_SIZE):end]):
            item = self._wire_entry(line.id, entry)
            size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
            if size > budget:
                break
            items.append(item)
            budget -= size
            begin -= 1
        result = {"items": items[::-1]}
        if view.row is not None:
            result["row"] = view.row
        if begin:
            result["hasMore"] = True
        return result

    async def read_media(self, params: dict) -> Media:
        if self._has_fast_scoped():
            account = await self._bound_account()
            tid = params["timelineId"]
            eid = params["entryId"]
            mid = params["mediaId"]
            try:
                for _attempt in range(2):
                    state = await self._fast_state(account, tid)
                    entry = state["entries"].get(eid)
                    if entry is None:
                        idx = self._fast_find_entry(account, state, eid)
                        if idx is None:
                            raise BridgeError("not_found" if state["complete"] else "unavailable")
                        entries, ok = await self._fast_hydrate(account, tid, state, [idx])
                        if not ok:
                            continue
                        entry = entries.get(eid)
                        if entry is None:
                            raise BridgeError("not_found" if state["complete"] else "unavailable")
                    resource = entry.media.get(mid)
                    if resource is not None:
                        source_id, mime = resource
                        if await self._bound_account() != account:
                            raise BridgeError("denied")
                        return Media(mime, self._media_chunks(account, state["scope"], entry.record.key, source_id))
                    raise BridgeError("not_found" if state["complete"] else "unavailable")
                raise BridgeError("unavailable")
            except BridgeError:
                raise
            except Exception:
                raise BridgeError("unavailable") from None
        view = await self._view(params["timelineId"])
        line = view.line
        for entry in line.entries:
            if entry.id != params["entryId"]:
                continue
            resource = entry.media.get(params["mediaId"])
            if resource is not None:
                source_id, mime = resource
                account = await self._bound_account()
                return Media(mime, self._media_chunks(account, line.session.key, entry.record.key, source_id))
            break
        raise BridgeError("not_found" if view.complete else "unavailable")

    async def _media_chunks(
        self, account: str, session: SessionKey, key: RecordKey, attachment_id: str,
    ) -> AsyncIterator[bytes]:
        try:
            if await self._bound_account() != account:
                raise BridgeError("denied")
            async with self._reader.open_media(account, session, key, attachment_id) as chunks:
                async for chunk in chunks:
                    if await self._bound_account() != account or not isinstance(chunk, bytes):
                        raise BridgeError("unavailable")
                    yield chunk
        except BridgeError:
            raise
        except Exception:
            raise BridgeError("unavailable") from None

    async def watch(self, changed: Callable[[list[str] | None], Awaitable[None]]) -> None:
        account = await self._bound_account()
        self._changed_cb = changed
        last = None
        use_incremental = self._has_catalog_state()
        try:
            while True:
                try:
                    if await self._bound_account() != account:
                        raise BridgeError("denied")
                    if use_incremental:
                        cur = self._catalog
                        active_since = cur.active_since if (cur is not None and cur.account_key == account) else None
                        new_cat, diff, revision = await self._reader.refresh_catalog(account, active_since)  # type: ignore[attr-defined]
                        if not _text(revision, 512):
                            raise ValueError("invalid revision")
                        if new_cat is not None:
                            if new_cat.account_key != account or await self._bound_account() != account:
                                raise BridgeError("denied")
                            self._register_catalog_keys(new_cat)
                            cur_now = self._catalog
                            if cur_now is None or cur_now.account_key != account or new_cat.active_since <= cur_now.active_since:
                                self._catalog = new_cat
                                replaced = True
                            else:
                                replaced = False
                    else:
                        new_cat, diff, replaced = None, None, False
                        revision = await self._reader.revision(account)
                        if not _text(revision, 512):
                            raise ValueError("invalid revision")
                except BridgeError:
                    raise
                except Exception:
                    raise BridgeError("unavailable") from None
                if new_cat is not None:
                    if replaced:
                        if last is None or diff is None:
                            await changed(None)
                        elif diff:
                            await changed(None if len(diff) > 100 else sorted(diff))
                        last = revision
                elif revision != last:
                    await changed(None)
                    last = revision
                await asyncio.sleep(self._poll_interval)
        finally:
            self._changed_cb = None
            tasks = tuple(self._action_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
