import asyncio
import fcntl
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from ctf_archive_bot.archive import Handout, challenge_id, read_catalog
from ctf_archive_bot.config import load
from ctf_archive_bot.discord_sync import Publisher
from ctf_archive_bot.state import Store
from ctf_archive_bot.sync import reconcile
from ctf_archive_bot.watch import PACKAGE, ArchiveWatcher, releases, send_package


class WatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        (self.repo / ".runtime").mkdir(parents=True)
        self.archive = self.root / "archive"
        self.folder = self.archive / "4-event" / "misc" / "New"
        self.folder.mkdir(parents=True)
        self.db = self.repo / ".runtime/bot.sqlite3"
        self.store = Store(self.db)
        self.addCleanup(lambda: self.store.db.close())
        self.members = [SimpleNamespace(id=7), SimpleNamespace(id=8)]
        self.roster: list[SimpleNamespace] = []
        self.messages: list[SimpleNamespace] = []
        self.uploads: list[tuple[str, bytes]] = []
        self.bot = MagicMock(
            archive=self.archive,
            repo=self.repo,
            first_number=4,
            anchor_id=22,
            store=self.store,
            settings=load(self.repo, local=True),
            user=SimpleNamespace(id=7),
            work=asyncio.Lock(),
        )
        self.bot.publisher.current = "4-event"
        self.parent = self.bot.get_channel.return_value
        self.parent.id = 22
        self.parent.guild.id = 1
        self.parent.permissions_for.return_value = SimpleNamespace(view_channel=True)

        async def members(**kwargs):
            for member in self.members:
                yield member

        self.parent.guild.fetch_members = members
        self.thread = MagicMock(id=23, archived=False, guild=SimpleNamespace(filesize_limit=1000))
        self.thread.name = "misc - New"
        self.bot.publisher.thread = AsyncMock(return_value=self.thread)

        async def publish(parent, entry, **kwargs):
            self.store.reserve(parent.id, entry.identifier)
            self.store.checkpoint(parent.id, entry.identifier, message=23, signature="posted")

        self.bot.publisher.publish = AsyncMock(side_effect=publish)

        async def history(**kwargs):
            for message in self.messages:
                yield message

        self.thread.history = history

        async def send(embed, file):
            self.uploads.append((file.filename, file.fp.read()))
            self.messages.append(SimpleNamespace(author=self.bot.user, embeds=[embed], attachments=[True]))

        self.thread.send = AsyncMock(side_effect=send)
        self.thread.fetch_members = AsyncMock(side_effect=lambda: list(self.roster))
        self.thread.add_user = AsyncMock(side_effect=self.roster.append)
        self.w = ArchiveWatcher(self.bot)

    async def test_operator_hold_counts_without_delivering(self):
        (self.folder / "README.md").write_text("Sample task")
        with unittest.mock.patch.dict(os.environ, CTF_ARCHIVE_WATCH_HOLD="1"):
            await self.w.scan()
            await self.w.scan()
        self.assertEqual((self.w.state, self.w.pending), ("Paused by operator", 1))
        self.bot.publisher.publish.assert_not_awaited()
        self.assertEqual(self.store.delivered(22), {})

    async def test_runtime_hold_pauses_without_a_restart(self):
        (self.folder / "README.md").write_text("Sample task")
        self.store.remember(
            "watcher_hold", json.dumps({"hold": True, "reason": "deploy window", "updated_at": 1})
        )
        await self.w.scan()
        await self.w.scan()
        self.assertEqual((self.w.state, self.w.pending), ("Paused by operator", 1))
        self.bot.publisher.publish.assert_not_awaited()
        self.store.remember("watcher_hold", json.dumps({"hold": False, "reason": "", "updated_at": 2}))
        await self.w.scan()
        self.assertEqual((self.w.pending, self.bot.publisher.publish.await_count), (0, 1))

    async def test_renamed_competition_folder_keeps_its_channel_and_delivery(self):
        key = ("4-event", "misc", "New")
        (self.folder / "README.md").write_text("Sample task")
        await self.w.scan()
        await self.w.scan()
        self.assertEqual((self.w.pending, self.bot.publisher.publish.await_count), (0, 1))
        (self.archive / "4-event").rename(self.archive / "4-event26")
        await self.w.scan()
        self.assertEqual((self.w.state, self.w.pending), ("Watching", 0))
        self.assertEqual(self.bot.publisher.publish.await_count, 1)
        self.assertEqual(self.bot.publisher.publish.await_args.args[0].id, 22)
        self.assertEqual(self.store.competition_alias(1, "4-event26"), "4-event")
        self.assertEqual(set(self.store.delivered(22)), {challenge_id(key)})
        self.assertEqual(self.w.snapshot()["unbound"], [])

    async def test_unbound_competition_folder_opens_no_channel_and_is_reported(self):
        for name in ("4-event", "4-unbound"):
            folder = self.archive / name / "misc" / "Same"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "README.md").write_text("Sample task")
        self.bot.publisher.parent = AsyncMock()
        await self.w.scan()
        await self.w.scan()
        self.bot.publisher.parent.assert_not_awaited()
        self.assertEqual([call.args[0].id for call in self.bot.publisher.publish.await_args_list], [22])
        self.assertEqual(self.w.snapshot()["unbound"], ["4-unbound"])
        self.assertEqual(self.w.state, "Watching · 1 unbound folder(s)")

    async def test_unrenamed_scan_records_no_aliases(self):
        (self.folder / "README.md").write_text("Sample task")
        await self.w.scan()
        await self.w.scan()
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM competition_alias").fetchone()[0], 0)
        self.assertEqual(set(self.store.delivered(22)), {challenge_id(("4-event", "misc", "New"))})

    async def test_future_event_discovery_uses_its_own_channel(self):
        for event in ("3-old", "4-event", "5-later"):
            folder = self.archive / event / "misc" / "Same"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "README.md").write_text("Sample task")
        future = MagicMock(id=24, guild=self.parent.guild)

        async def parent(anchor, event, known):
            self.store.bind(anchor.guild.id, event, future.id)
            return future

        self.bot.publisher.parent = AsyncMock(side_effect=parent)
        await self.w.scan()
        self.bot.publisher.publish.assert_not_awaited()
        await self.w.scan()
        await self.w.scan()
        destinations = [(p.id, entry.key[0]) for (p, entry), _ in self.bot.publisher.publish.await_args_list]
        self.assertEqual(sorted(destinations), [(22, "4-event"), (24, "5-later")])

    async def test_watch_enabled_rule_governs_existing_thread_without_the_roster(self):
        key = ("4-event", "misc", "New")
        self.store.reserve(22, challenge_id(key))
        self.store.checkpoint(22, challenge_id(key), message=23, signature="posted")
        self.store.save_thread_pull_rule(1, 22, True, True, [8])
        (self.folder / "README.md").write_text("Sample task")
        self.thread.guild, self.thread.parent_id = self.parent.guild, 22
        self.thread.fetch_members = AsyncMock(return_value=[self.members[0]])
        self.parent.guild.get_member = lambda ident: next(m for m in self.members if m.id == ident)
        roster = []

        async def members(**kwargs):
            roster.append(True)
            for member in self.members:
                yield member

        self.parent.guild.fetch_members = members
        await self.w.scan()
        await self.w.scan()
        self.assertEqual(roster, [])
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 8)

    async def test_watch_enabled_rule_does_not_repeat_creation_enrollment(self):
        self.store.save_thread_pull_rule(1, 22, True, True, [8])
        (self.folder / "README.md").write_text("Sample task")
        self.thread.guild, self.thread.parent_id = self.parent.guild, 22
        self.parent.guild.fetch_members = AsyncMock()

        async def publish(parent, entry, enrollment=None):
            self.store.reserve(parent.id, entry.identifier)
            self.store.checkpoint(parent.id, entry.identifier, message=23, signature="posted")
            enrollment.append((1, 0, []))

        self.bot.publisher.publish = AsyncMock(side_effect=publish)
        await self.w.scan()
        await self.w.scan()
        self.thread.add_user.assert_not_awaited()
        self.parent.guild.fetch_members.assert_not_called()

    async def test_crawler_release_uploads_and_retries_without_duplicate_files(self):
        # Pack, then README is the crawler's actual commit order.
        data = b"official unopened package"
        (self.folder / PACKAGE).write_bytes(data)
        (self.folder / "private.txt").write_text("working note")
        await self.w.scan()
        self.bot.publisher.publish.assert_not_awaited()
        (self.folder / "README.md").write_text("[Handouts](attachments.tar.gz)")
        await self.w.scan()
        self.bot.publisher.publish.assert_not_awaited()
        self.thread.add_user.side_effect = [
            None,
            discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "retry"),
        ]
        await self.w.scan()
        self.assertEqual(self.w.pending, 1)
        self.assertEqual(self.uploads, [(PACKAGE, data)])
        self.assertEqual(len(read_catalog(self.repo / ".runtime/catalog.json")), 1)
        self.store.db.close()
        self.store = Store(self.db)
        self.bot.store = self.store
        self.w = ArchiveWatcher(self.bot)
        self.thread.add_user.side_effect = self.roster.append
        await self.w.scan()
        await self.w.scan()
        self.assertEqual(self.w.pending, 0)
        self.assertEqual(self.roster, self.members)
        self.assertEqual(self.uploads, [(PACKAGE, data)])
        calls = self.bot.publisher.publish.await_count
        await self.w.scan()
        self.assertEqual(self.bot.publisher.publish.await_count, calls)

    async def test_manual_and_automatic_inventories_match_across_updates(self):
        (self.folder / "README.md").write_text("[image](diagram.png)")
        (self.folder / PACKAGE).write_bytes(b"bundle")
        (self.folder / "a.zip").write_bytes(b"inventory only")
        image = self.folder / "diagram.png"
        image.write_bytes(b"first image")
        old = self.archive / "3-old/misc/Legacy"
        old.mkdir(parents=True)
        (old / "README.md").touch()
        original = reconcile(self.repo, self.archive)
        self.assertEqual(len(original.entries), 2)
        await self.w.scan()
        await self.w.scan()
        key = ("4-event", "misc", "New")
        catalog = self.repo / ".runtime/catalog.json"
        self.assertEqual(read_catalog(catalog), {key: original.entries[key]})
        self.assertEqual(self.uploads, [(PACKAGE, b"bundle")])
        self.store.checkpoint(22, challenge_id(key), status="solved", applied="solved")
        self.thread.add_user.reset_mock()
        image.rename(self.folder / "renamed.png")
        await self.w.scan()
        await self.w.scan()
        updated = read_catalog(catalog)
        self.assertEqual([h.name for h in updated[key].handouts], ["a.zip", PACKAGE, "renamed.png"])
        self.assertEqual(reconcile(self.repo, self.archive, first_number=4).changed, 0)
        self.assertEqual(read_catalog(catalog), updated)
        self.assertEqual(self.uploads, [(PACKAGE, b"bundle")])
        self.assertEqual(self.store.card(22, challenge_id(key)).status, "solved")
        self.thread.add_user.assert_not_awaited()
        await self.w.scan()
        self.assertEqual(self.bot.publisher.publish.await_count, 2)

    async def test_updated_done_release_delivers_without_enrollment(self):
        ident = challenge_id(("4-event", "misc", "New"))
        self.store.reserve(22, ident)
        self.parent.guild.fetch_members = MagicMock(side_effect=AssertionError("Unexpected roster lookup"))
        (self.folder / "README.md").write_text("[Handouts](attachments.tar.gz)")
        for status in ("solved", "upsolved"):
            with self.subTest(status=status):
                self.store.checkpoint(22, ident, message=23, status=status, applied=status)
                (self.folder / PACKAGE).write_bytes(status.encode())
                await self.w.scan()
                await self.w.scan()
                self.assertEqual(self.w.pending, 0)
                self.assertEqual(self.uploads[-1], (PACKAGE, status.encode()))
        self.thread.fetch_members.assert_not_awaited()
        self.thread.add_user.assert_not_awaited()

    async def test_release_uses_the_normal_discord_thread_creator(self):
        self.parent = MagicMock(spec=discord.TextChannel)
        self.parent.id = 22
        self.parent.guild.id = 1
        self.parent.guild = MagicMock(id=1, filesize_limit=1000)
        self.parent.permissions_for.return_value = SimpleNamespace(view_channel=True)

        async def members(**kwargs):
            for m in self.members:
                yield m

        self.parent.guild.fetch_members = members
        self.bot.get_channel.return_value = self.parent
        self.thread = MagicMock(spec=discord.Thread)
        self.thread.parent_id, self.thread.id = 22, 23
        self.thread.archived = self.thread.locked = False
        self.thread.name = "misc - New"
        self.thread.guild = self.parent.guild

        async def empty(**kwargs):
            return
            yield

        self.thread.history = empty
        self.thread.fetch_members.return_value = []
        starter = MagicMock(id=23)
        starter.create_thread = AsyncMock(return_value=self.thread)
        self.parent.send.return_value = starter
        self.parent.fetch_message.return_value = starter
        absent = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "new starter")
        self.bot.fetch_channel = AsyncMock(side_effect=[absent, self.thread, self.thread])
        self.bot.publisher = Publisher(self.bot, self.store, self.repo, self.archive, "4-event")
        self.w = ArchiveWatcher(self.bot)
        (self.folder / PACKAGE).write_bytes(b"handout")
        (self.folder / "README.md").write_text("A new challenge")
        await self.w.scan()
        await self.w.scan()
        await self.w.scan()
        self.parent.send.assert_awaited_once()
        starter.create_thread.assert_awaited_once_with(name="misc - New")
        self.assertEqual(self.thread.send.await_args.kwargs["file"].filename, PACKAGE)
        self.assertEqual([call.args[0] for call in self.thread.add_user.await_args_list], self.members)
        self.assertEqual(self.w.pending, 0)

    async def test_category_rename_after_restart_creates_fresh_thread(self):
        forum = MagicMock(spec=discord.ForumChannel)
        forum.id, forum.guild = self.parent.id, self.parent.guild
        forum.guild.filesize_limit = 1024
        forum.permissions_for.return_value = SimpleNamespace(view_channel=True)
        self.store.bind(forum.guild.id, "4-event", forum.id)
        self.bot.get_channel.return_value = forum
        self.bot.publisher = Publisher(self.bot, self.store, self.repo, self.archive, "4-event")
        threads: dict[int, MagicMock] = {}

        async def create_thread(name, **kwargs):
            thread = MagicMock(spec=discord.Thread)
            thread.id = 101 + len(threads)
            thread.parent_id, thread.name = forum.id, name
            thread.archived = thread.locked = False
            thread.fetch_members.return_value = []
            threads[thread.id] = thread
            return SimpleNamespace(thread=thread)

        forum.create_thread.side_effect = create_thread
        self.bot.fetch_channel = AsyncMock(side_effect=threads.__getitem__)
        (self.folder / "README.md").write_text("Original category: misc")
        await self.w.scan()
        await self.w.scan()
        old_key = ("4-event", "misc", "New")
        self.store.checkpoint(forum.id, challenge_id(old_key), status="solved", applied="solved")
        self.folder.parent.rename(self.folder.parent.with_name("renamed"))
        restarted = ArchiveWatcher(self.bot)
        await restarted.scan()
        await restarted.scan()
        await restarted.scan()
        self.assertEqual([t.name for t in threads.values()], ["misc - New", "renamed - New"])
        self.assertIsNone(self.store.card(forum.id, challenge_id(old_key)))
        self.assertNotIn(challenge_id(old_key), self.store.delivered(forum.id))
        new = self.store.card(forum.id, challenge_id(("4-event", "renamed", "New")))
        self.assertEqual((new.message, new.status), (102, "unfinished"))
        self.assertTrue(self.store.was_retired(forum.id, 101))
        threads[101].edit.assert_not_awaited()
        threads[101].delete.assert_not_awaited()
        refreshed = reconcile(self.repo, self.archive)
        self.assertIn(old_key, refreshed.entries)
        self.assertNotIn(old_key, refreshed.device)

    async def test_waits_for_missing_handout_and_crawler_lock(self):
        doc = self.folder / "README.md"
        doc.write_text("[Handouts](attachments.tar.gz)")
        await self.w.scan()
        await self.w.scan()
        self.bot.publisher.publish.assert_not_awaited()
        fd = os.open(self.archive / "4-event", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                releases(self.archive / "4-event")
        finally:
            os.close(fd)
        (self.folder / PACKAGE).write_bytes(b"file")
        await self.w.scan()
        await self.w.scan()
        self.assertEqual(self.uploads, [(PACKAGE, b"file")])

    async def test_baseline_and_offline_arrivals(self):
        from ctf_archive_bot.archive import Challenge

        ident = Challenge(("4-event", "misc", "New"), "", ()).identifier
        self.store.reserve(22, ident)
        self.store.checkpoint(22, ident, message=33, signature="existing")
        self.store.db.execute("DROP TABLE watch_delivery")
        self.store.db.commit()
        self.store.db.close()
        self.store = Store(self.db)
        self.bot.store = self.store
        (self.folder / "README.md").write_text("already posted")
        after = self.folder.parent / "Arrived_While_Offline"
        after.mkdir()
        (after / "README.md").write_text("new prompt")
        await self.w.scan()
        await self.w.scan()
        self.bot.publisher.publish.assert_awaited_once()
        self.assertEqual(self.bot.publisher.publish.await_args.args[1].key[-1], after.name)
        self.assertEqual(self.w.pending, 0)

    async def test_multipart_resume_preserves_archive(self):
        self.thread.archived = True
        self.thread.edit = AsyncMock()
        self.thread.guild.filesize_limit = 3
        handout = Handout(PACKAGE, 7, "f" * 64)
        stream = io.BytesIO(b"abcdefg")
        send = self.thread.send.side_effect

        async def interrupt(embed, file):
            await send(embed, file)
            raise ConnectionError("simulated lost acknowledgment")

        self.thread.send.side_effect = interrupt
        with self.assertRaises(ConnectionError):
            await send_package(self.thread, 7, handout, stream)
        self.thread.send.side_effect = send
        await send_package(self.thread, 7, handout, stream)
        self.assertEqual([x[1] for x in self.uploads], [b"abc", b"def", b"g"])
        self.assertEqual(
            [x.kwargs["archived"] for x in self.thread.edit.await_args_list], [False, True, False, True]
        )
