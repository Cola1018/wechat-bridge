"""Offline, synthetic example of the provider contract; no network or files."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from timeline_bridge import BridgeError

from .adapter import Attachment, Record, RecordKey, Session, SessionKey, Snapshot, WeChatAdapter, timeline_id

SESSION = Session("garden-friend", "Garden Friend")
WHEN = datetime(2026, 1, 2, tzinfo=timezone.utc)
ATTACHMENT = Attachment("sample", "text/plain")
MESSAGE = Record(
    "message", "chat", "m1", "garden-friend", "Garden Friend", WHEN, 5, "The seedlings are ready.",
    session_id="garden-friend", first_available_at=WHEN, read_position=1, attachments=(ATTACHMENT,),
)
POST = Record("post", "wall", "p1", "garden-friend", "Garden Friend", WHEN, 5, "A photo from the garden.")


class SyntheticReader:
    """Provides a static account snapshot and one explicitly scoped test attachment."""

    _account_key = "synthetic_wechat_account"
    _session_id = timeline_id(_account_key, SESSION.key)

    async def identity(self) -> str:
        return self._account_key

    async def revision(self, account_key: str) -> str:
        if account_key != await self.identity():
            raise BridgeError("denied")
        return "fixture-v1"

    async def snapshot(self, account_key: str, timeline_id: str | None = None) -> Snapshot:
        revision = await self.revision(account_key)
        if timeline_id is not None and timeline_id != self._session_id:
            raise BridgeError("not_found")
        return Snapshot(
            account_key, revision, "local-owner", (SESSION,),
            (MESSAGE, POST), {((False, "garden-friend"), "message", "chat"): 1}, inventory_complete=True,
        )

    @asynccontextmanager
    async def open_media(self, account_key: str, session: SessionKey, record: RecordKey, attachment_id: str):
        await self.revision(account_key)
        if (session, record, attachment_id) != ((False, "garden-friend"), MESSAGE.key, ATTACHMENT.id):
            raise BridgeError("not_found")

        async def chunks():
            yield b"synthetic seed list\n"

        yield chunks()


async def main() -> None:
    reader = SyntheticReader()
    adapter = WeChatAdapter(reader)
    since = "2026-01-01T00:00:00Z"
    tid = timeline_id(await reader.identity(), SESSION.key)
    page = await adapter.read_timeline({"timelineId": tid, "since": since})
    rows = await adapter.list_timelines({"since": since, "readWatermarks": {}})
    print(json.dumps({"list": rows, "page": page}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
