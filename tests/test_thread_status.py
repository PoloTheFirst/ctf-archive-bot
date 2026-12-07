import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from ctf_archive_bot.archive import Challenge, encode
from ctf_archive_bot.bot import Bot
from ctf_archive_bot.discord_sync import Publisher
from ctf_archive_bot.state import Store
from ctf_archive_bot.thread_status import ThreadStatusSync


class ThreadStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.bind(1, "4-example", 2)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name)
        (repo / ".runtime").mkdir()
        self.entries = {}
        self.identifiers = {}
        self.bot = SimpleNamespace(repo=repo, archive=repo / "archive", store=self.store,
                                   fetch_channel=AsyncMock(), first_number=4)
        self.bot.publisher = Publisher(self.bot, self.store, repo, self.bot.archive, "4-example")
        self.sync = self.bot.thread_status = ThreadStatusSync(self.bot)
        self.thread = self.track(2, 3, "example", "misc - Example")
        self.bot.fetch_channel.return_value = self.thread

    def track(self, parent, ident, key, name):
        event = next(event for event, channel in self.store.channels(1).items() if channel == parent)
        entry = Challenge((event, "misc", key), "f"*64, ())
        self.bot.archive.joinpath(*entry.key).mkdir(parents=True)
        self.entries[entry.key] = entry
        (self.bot.repo / ".runtime/catalog.json").write_bytes(encode(self.entries))
        self.identifiers[key] = entry.identifier
        self.store.reserve(parent, entry.identifier)
        self.store.checkpoint(parent, entry.identifier, message=ident, applied="unfinished")
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.parent_id, thread.name = ident, parent, name
        return thread

    async def event(self, name, parent=2, ident=3):
        payload = SimpleNamespace(guild_id=1, parent_id=parent, thread_id=ident, data={"name": name})
        await Bot.on_raw_thread_update(self.bot, payload)

    async def test_manual_rename_and_change_of_mark(self):
        for mark, expected in [("✅", "solved"), ("☑", "upsolved"), ("✅", "solved"), ("☑️", "upsolved")]:
            self.thread.name = mark + " Friends’ custom title"
            await self.event(self.thread.name)
            card = self.store.card(2, self.identifiers["example"])
            self.assertEqual((card.status, card.applied), (expected, expected))
            self.bot.fetch_channel.reset_mock()
            await self.event(self.thread.name)
            self.bot.fetch_channel.assert_not_awaited()
        self.thread.edit.assert_not_awaited()
        self.thread.add_user.assert_not_awaited()
        await self.event("Example with ✅ in the middle")
        await self.event("✅ Untracked thread", ident=88)
        await self.event("✅ Another parent", parent=99)
        self.bot.fetch_channel.assert_not_awaited()
        self.assertEqual(self.store.card(2, self.identifiers["example"]).status, "upsolved")

    async def test_rename_excludes_old_thread_from_events_and_scans_before_retirement(self):
        old = self.bot.archive / "4-example" / "misc"
        old.rename(old.with_name("dfir"))
        self.thread.name = "✅ Old title"
        await self.event(self.thread.name)
        guild = MagicMock(id=1)
        guild.active_threads = AsyncMock(return_value=[self.thread])
        await self.sync.scan(guild)
        self.bot.fetch_channel.assert_not_awaited()
        self.assertEqual(self.store.card(2, self.identifiers["example"]).status, "unfinished")

    async def test_old_bound_competitions_are_outside_live_and_polled_updates(self):
        self.store.bind(1, "3-old", 5)
        old = self.track(5, 7, "prior", "✅ Older competition")
        await self.event(old.name, parent=5, ident=7)
        guild = MagicMock(id=1)
        guild.active_threads = AsyncMock(return_value=[self.thread, old])
        await self.sync.scan(guild)
        self.assertEqual(self.store.card(5, self.identifiers["prior"]).status, "unfinished")
        guild.get_channel.assert_called_once_with(2)
        self.bot.fetch_channel.assert_not_awaited()

    async def test_old_event_cannot_undo_picker_reopen_or_pending_edit(self):
        self.store.checkpoint(2, self.identifiers["example"], status="solved", applied="solved")
        async with self.bot.publisher.status_lock:
            stale = asyncio.create_task(self.event("☑️ Previously renamed"))
            await asyncio.sleep(0)
            self.assertFalse(stale.done())
            self.store.checkpoint(2, self.identifiers["example"], status="unfinished", applied="unfinished")
            self.thread.name = "misc - Example"
        await stale
        self.assertEqual(self.store.card(2, self.identifiers["example"]).status, "unfinished")
        self.bot.fetch_channel.reset_mock()
        self.store.checkpoint(2, self.identifiers["example"], status="upsolved")
        await self.event("✅ Old title during a pending picker edit")
        self.bot.fetch_channel.assert_not_awaited()
        card = self.store.card(2, self.identifiers["example"])
        self.assertEqual((card.status, card.applied), ("upsolved", "unfinished"))

    async def test_scan_catches_active_and_archived_marks_without_archive_changes(self):
        self.thread.name = "✅ First"
        self.store.bind(1, "5-example", 4)
        archived = self.track(4, 5, "archived", "☑️ Second")
        missing = self.track(4, 6, "missing", "✅ Missing")
        unrelated = SimpleNamespace(parent_id=4, id=88, name="☑️ Untracked")
        async def archived_threads(*, limit):
            self.assertIsNone(limit)
            for thread in [unrelated, missing, archived]:
                yield thread
        guild = MagicMock(id=1)
        guild.active_threads = AsyncMock(return_value=[self.thread])
        guild.get_channel.return_value.archived_threads = archived_threads
        gone = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "gone")
        self.bot.fetch_channel.side_effect = [self.thread, gone, archived]
        await self.sync.scan(guild)
        self.assertGreater(self.sync.last_scan, 0)
        self.assertEqual(self.store.card(2, self.identifiers["example"]).status, "solved")
        self.assertEqual(self.store.card(4, self.identifiers["archived"]).status, "upsolved")
        self.assertEqual(self.store.card(4, self.identifiers["missing"]).status, "unfinished")
        self.assertEqual([call.args[0] for call in self.bot.fetch_channel.await_args_list], [3, 6, 5])
        archived.edit.assert_not_awaited()
