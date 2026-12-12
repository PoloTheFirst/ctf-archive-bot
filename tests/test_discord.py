import asyncio
import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from ctf_archive_bot.archive import Challenge, encode, scan
from ctf_archive_bot.bot import Bot
from ctf_archive_bot.config import load as load_settings
from ctf_archive_bot.discord_sync import (
    Publisher,
    active_auto_pull_rule,
    card_payload,
    enroll_members,
    marker,
    title,
)
from ctf_archive_bot.picker import Picker
from ctf_archive_bot.state import Store
from ctf_archive_bot.submissions import WriteupChoice


class DiscordTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state.sqlite")
        self.addCleanup(self.store.db.close)
        self.client = MagicMock(user=SimpleNamespace(id=42))
        self.client.fetch_channel = AsyncMock()
        self.p = Publisher(self.client, self.store, self.root, self.root / "archive", "4-current")
        self.entry = Challenge(("4-current", "misc", "example"), hashlib.sha256(b"").hexdigest(), ())
        self.p.archive.joinpath(*self.entry.key).mkdir(parents=True)
        self.parent = MagicMock(spec=discord.TextChannel)
        self.parent.id = 21
        self.parent.guild = MagicMock(id=22, filesize_limit=1024)
        self.thread = MagicMock(spec=discord.Thread)
        self.thread.id, self.thread.parent_id = 23, 21
        self.thread.name = title(self.entry, "unfinished")
        self.thread.archived = self.thread.locked = False
        self.msg = MagicMock(id=23)
        self.parent.send = AsyncMock(return_value=self.msg)
        self.client.fetch_channel.return_value = self.thread

    async def test_repeats_status_and_retry(self):
        self.assertEqual(await self.p.publish(self.parent, self.entry), "posted")
        self.assertEqual(await self.p.publish(self.parent, self.entry), "unchanged")
        self.parent.send.assert_awaited_once()
        self.thread.edit.side_effect = RuntimeError("simulated outage")
        with self.assertRaises(RuntimeError):
            await self.p.apply_status(self.parent, self.entry, "upsolved")
        self.thread.edit.side_effect = None
        self.assertEqual(await self.p.publish(self.parent, self.entry), "updated")
        self.assertTrue(self.thread.edit.await_args.kwargs["archived"])
        self.assertEqual(self.thread.edit.await_args.kwargs["name"], "☑️misc - example")
        self.assertEqual(self.store.card(21, self.entry.identifier).applied, "upsolved")
        self.thread.archived = True
        self.thread.name = title(self.entry, "upsolved")
        await self.p.apply_status(self.parent, self.entry, "unfinished")
        self.assertFalse(self.thread.edit.await_args.kwargs["archived"])

    async def test_text_thread_is_created_from_the_starter(self):
        missing = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "not found")
        self.client.fetch_channel.side_effect = [missing, self.thread]
        self.parent.fetch_message.return_value = self.msg
        self.msg.create_thread = AsyncMock(return_value=self.thread)
        await self.p.publish(self.parent, self.entry)
        self.msg.create_thread.assert_awaited_once_with(name="misc - example")
        self.assertEqual(self.store.card(21, self.entry.identifier).message, 23)

    async def test_explicit_publication_skips_the_channel_rule(self):
        self.store.save_thread_pull_rule(22, 21, True, True, [7])
        missing = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "not found")
        self.client.fetch_channel.side_effect = [missing, self.thread]
        self.parent.fetch_message.return_value = self.msg
        self.msg.create_thread = AsyncMock(return_value=self.thread)
        self.thread.fetch_members = AsyncMock()
        await self.p.publish(self.parent, self.entry, auto_pull=False)
        self.thread.fetch_members.assert_not_awaited()
        self.assertEqual(self.store.recent_thread_pulls(22), [])

    async def test_resume_after_ambiguous_send(self):
        self.store.reserve(21, self.entry.identifier)
        self.msg.author.id = 42
        self.msg.embeds = [discord.Embed().set_footer(text=marker(self.entry))]

        async def history(**kwargs):
            yield self.msg

        self.parent.history = history
        self.parent.get_partial_message.return_value = MagicMock(edit=AsyncMock())
        await self.p.publish(self.parent, self.entry)
        self.parent.send.assert_not_awaited()
        self.assertEqual(self.store.card(21, self.entry.identifier).message, 23)

    async def test_forum_posts_and_restores_archived_thread_on_edit_failure(self):
        forum = MagicMock(spec=discord.ForumChannel)
        forum.id, forum.guild = 21, self.parent.guild
        forum.create_thread.return_value = SimpleNamespace(thread=self.thread)
        await self.p.publish(forum, self.entry)
        forum.create_thread.assert_awaited_once()
        await self.p.apply_status(forum, self.entry, "solved")
        self.thread.archived = True
        self.thread.get_partial_message.return_value = MagicMock(edit=AsyncMock(side_effect=RuntimeError()))
        changed = Challenge(self.entry.key, "a" * 64, ())
        with self.assertRaises(RuntimeError):
            await self.p.publish(forum, changed)
        self.assertTrue(self.thread.edit.await_args.kwargs["archived"])
        self.assertEqual(self.store.card(21, self.entry.identifier).status, "solved")

    async def test_shared_create_and_apply_rule_uses_the_saved_rule(self):
        forum = MagicMock(spec=discord.ForumChannel)
        forum.id, forum.guild = 21, self.parent.guild
        forum.create_thread.return_value = SimpleNamespace(thread=self.thread)
        self.store.save_thread_pull_rule(22, 21, True, False, [7])
        self.parent.guild.get_member = MagicMock(return_value=SimpleNamespace(id=7, bot=False))
        self.thread.guild = self.parent.guild
        self.thread.fetch_members = AsyncMock(return_value=[])

        created = await self.p.create_and_apply_rule(forum, "probe", embed=discord.Embed())

        self.assertIs(created, self.thread)
        forum.create_thread.assert_awaited_once()
        self.thread.add_user.assert_awaited_once()
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, event.skipped, event.failed), (1, 0, "[]"))

    async def test_enrollment_backfills_and_preserves_archived_threads(self):
        members = [SimpleNamespace(id=i) for i in range(3)]
        self.thread.archived = True
        self.thread.fetch_members.return_value = members[:1]
        self.thread.add_user.side_effect = [
            discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "access changed"),
            None,
        ]
        self.assertEqual(await enroll_members(self.thread, members), (1, 1))
        self.assertEqual([c.args[0].id for c in self.thread.add_user.await_args_list], [1, 2])
        self.assertEqual([c.kwargs["archived"] for c in self.thread.edit.await_args_list], [False, True])
        self.thread.fetch_members.return_value = members
        self.assertEqual(await enroll_members(self.thread, members), (0, 0))
        self.assertEqual(self.thread.edit.await_count, 2)

    async def test_completion_mark_in_discord_skips_membership(self):
        for mark in ("✅", "☑️", "☑"):
            with self.subTest(mark=mark):
                self.thread.name = mark + "misc - example"
                self.thread.archived = True
                self.assertEqual(await enroll_members(self.thread, [SimpleNamespace(id=1)]), (0, 0))
        self.thread.fetch_members.assert_not_awaited()
        self.thread.edit.assert_not_awaited()
        self.thread.add_user.assert_not_awaited()

    async def test_refresh_enrolls_only_unfinished_challenges(self):
        other = Challenge(("4-current", "misc", "other"), "f" * 64, ())
        for entry, status, thread_id in [(self.entry, "solved", 23), (other, "upsolved", 24)]:
            self.store.reserve(21, entry.identifier)
            self.store.checkpoint(21, entry.identifier, message=thread_id, status=status, applied=status)
        bot = MagicMock(
            work=asyncio.Lock(), store=self.store, archive=self.p.archive, first_number=0, remote=""
        )
        bot.get_channel.return_value = self.parent
        bot.publisher.parent = AsyncMock(return_value=self.parent)
        bot.publisher.publish = AsyncMock(return_value="unchanged")
        bot.fetch_channel = AsyncMock(return_value=self.thread)
        interaction = MagicMock(guild_id=22)
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        interaction.is_expired.return_value = False
        entries = {x.key: x for x in (self.entry, other)}
        result = SimpleNamespace(entries=entries, device=entries, added=0, changed=0)

        async def roster(**kwargs):
            yield SimpleNamespace(id=1)

        self.parent.guild.fetch_members = MagicMock(side_effect=roster)
        self.thread.fetch_members.return_value = []
        with patch("ctf_archive_bot.bot.reconcile", return_value=result):
            await Bot.refresh(bot, interaction)
            self.parent.guild.fetch_members.assert_not_called()
            bot.fetch_channel.assert_not_awaited()
            await self.p.apply_status(self.parent, self.entry, "unfinished")
            await Bot.refresh(bot, interaction)
        bot.fetch_channel.assert_awaited_once_with(23)
        self.thread.add_user.assert_awaited_once()

    def refresh_harness(self):
        bot = MagicMock(
            work=asyncio.Lock(), store=self.store, archive=self.p.archive, first_number=0, remote=""
        )
        bot.get_channel.return_value = self.parent
        bot.publisher.parent = AsyncMock(return_value=self.parent)
        bot.publisher.publish = AsyncMock(return_value="unchanged")
        bot.fetch_channel = AsyncMock(return_value=self.thread)
        interaction = MagicMock(guild_id=22)
        interaction.user.id = 99
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        interaction.is_expired.return_value = False
        return bot, interaction

    def unfinished_card(self):
        self.store.reserve(21, self.entry.identifier)
        self.store.checkpoint(
            21, self.entry.identifier, message=23, status="unfinished", applied="unfinished"
        )

    async def test_refresh_uses_an_enabled_rule_instead_of_the_roster(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [7])
        self.unfinished_card()
        bot, interaction = self.refresh_harness()
        entries = {self.entry.key: self.entry}
        result = SimpleNamespace(entries=entries, device=entries, added=0, changed=0)
        self.parent.guild.fetch_members = AsyncMock()
        self.thread.guild = self.parent.guild
        self.thread.fetch_members = AsyncMock(return_value=[])
        self.parent.guild.get_member = lambda ident: SimpleNamespace(id=ident, bot=False)
        self.thread.add_user = AsyncMock()
        with patch("ctf_archive_bot.bot.reconcile", return_value=result):
            await Bot.refresh(bot, interaction)
        self.parent.guild.fetch_members.assert_not_called()
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 7)

    async def test_refresh_empty_rule_adds_only_the_invoker(self):
        self.store.save_thread_pull_rule(22, 21, True, True, [])
        self.unfinished_card()
        bot, interaction = self.refresh_harness()
        entries = {self.entry.key: self.entry}
        result = SimpleNamespace(entries=entries, device=entries, added=0, changed=0)
        self.parent.guild.fetch_members = AsyncMock()
        self.thread.guild = self.parent.guild
        self.thread.fetch_members = AsyncMock(return_value=[])
        self.parent.guild.get_member = lambda ident: SimpleNamespace(id=ident, bot=False)
        self.thread.add_user = AsyncMock()
        with patch("ctf_archive_bot.bot.reconcile", return_value=result):
            await Bot.refresh(bot, interaction)
        self.parent.guild.fetch_members.assert_not_called()
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 99)

    async def test_refresh_keeps_the_roster_when_the_rule_is_disabled(self):
        self.store.save_thread_pull_rule(22, 21, False, True, [7])
        self.unfinished_card()
        bot, interaction = self.refresh_harness()
        entries = {self.entry.key: self.entry}
        result = SimpleNamespace(entries=entries, device=entries, added=0, changed=0)

        async def roster(**kwargs):
            yield SimpleNamespace(id=1)

        self.parent.guild.fetch_members = MagicMock(side_effect=roster)
        self.parent.permissions_for.return_value = SimpleNamespace(view_channel=True)
        self.thread.fetch_members = AsyncMock(return_value=[])
        self.thread.add_user = AsyncMock()
        with patch("ctf_archive_bot.bot.reconcile", return_value=result):
            await Bot.refresh(bot, interaction)
        self.parent.guild.fetch_members.assert_called_once()
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 1)

    async def test_refresh_repaired_thread_enrolls_once_and_counts_it(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [7])
        self.unfinished_card()
        bot = MagicMock(
            work=asyncio.Lock(), store=self.store, archive=self.p.archive, first_number=0, remote=""
        )
        bot.get_channel.return_value = self.parent
        bot.publisher = self.p
        bot.fetch_channel = AsyncMock(return_value=self.thread)
        self.enterContext(patch.object(self.p, "parent", new=AsyncMock(return_value=self.parent)))
        missing = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "not found")
        self.client.fetch_channel.side_effect = [missing, self.thread]
        self.parent.fetch_message.return_value = self.msg
        self.msg.create_thread = AsyncMock(return_value=self.thread)
        self.parent.get_partial_message.return_value = MagicMock(edit=AsyncMock())
        self.thread.guild = self.parent.guild
        self.thread.fetch_members = AsyncMock(return_value=[])
        self.parent.guild.get_member = lambda ident: SimpleNamespace(id=ident, bot=False)
        self.thread.add_user = AsyncMock()
        interaction = MagicMock(guild_id=22)
        interaction.user.id = 99
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        interaction.is_expired.return_value = False
        entries = {self.entry.key: self.entry}
        result = SimpleNamespace(entries=entries, device=entries, added=0, changed=0)
        with patch("ctf_archive_bot.bot.reconcile", return_value=result):
            await Bot.refresh(bot, interaction)
        self.client.fetch_channel.assert_awaited_once_with(23)
        bot.fetch_channel.assert_awaited_once_with(23)
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 7)
        self.assertEqual(len(self.store.recent_thread_pulls(22)), 1)
        content = interaction.edit_original_response.await_args_list[-1].kwargs["content"]
        self.assertIn("Membership · 1 added, 0 failed.", content)

    async def test_per_competition_binding_and_channel_creation(self):
        self.assertEqual(await self.p.parent(self.parent, "4-current", {}), self.parent)
        guild = self.parent.guild
        other = MagicMock(spec=discord.TextChannel)
        other.id, other.guild = 99, guild
        guild.fetch_channels = AsyncMock(return_value=[])
        guild.create_text_channel = AsyncMock(return_value=other)
        await self.p.parent(self.parent, "3-old", {})
        options = guild.create_text_channel.await_args.kwargs
        self.assertEqual(options["category"], self.parent.category)
        self.assertEqual(options["overwrites"], self.parent.overwrites)
        guild.get_channel.return_value = other
        await self.p.parent(self.parent, "3-old", self.store.channels(22))
        guild.create_text_channel.assert_awaited_once()

    async def test_registered_status_shows_health_and_update_opens_picker(self):
        (self.root / ".runtime").mkdir()
        settings = replace(
            load_settings(self.root, local=True),
            channel_id=21,
            current="4-current",
            archive=self.root / "archive",
        )
        async with Bot(settings) as bot:
            with patch.object(bot, "fetch_channel", return_value=self.parent), patch.object(bot.tree, "sync"):
                await bot.setup_hook()
            group = bot.tree.get_command("ctf", guild=self.parent.guild)
            self.assertTrue(
                {"refresh", "status", "update", "submit", "writeup", "flag", "mark"}
                <= {cmd.name for cmd in group.commands}
            )
            interaction = MagicMock(guild=self.parent.guild)
            send = interaction.response.send_message = AsyncMock()
            status = group.get_command("status")
            await status.callback(status.binding, interaction)
            assert send.await_args is not None
            health = send.await_args.kwargs
            self.assertTrue(health["ephemeral"])
            self.assertIn("Online", health["embed"].title)
            self.assertIn("Archive watcher", {field.name for field in health["embed"].fields})

            entries = {self.entry.key: self.entry}
            update = group.get_command("update")
            with (
                patch.object(bot, "available", return_value={"4-current": self.parent}),
                patch("ctf_archive_bot.bot.read_catalog", return_value=entries),
            ):
                await update.callback(update.binding, interaction)
            assert send.await_args is not None
            self.assertTrue(send.await_args.kwargs["ephemeral"])
            self.assertIsInstance(send.await_args.kwargs["view"], Picker)
            self.assertIn("Choose a competition", send.await_args.args[0])

    def stub_bot(self):
        bot = object.__new__(Bot)
        bot.settings = load_settings(self.root, local=True)
        bot.archive = self.p.archive
        bot.first_number = 4
        bot.store = self.store
        bot.work = asyncio.Lock()
        self.enterContext(patch.object(bot, "manager", return_value=True))
        self.enterContext(patch.object(bot, "available", return_value={self.entry.key[0]: self.parent}))
        bot.submissions = MagicMock(open_modal=AsyncMock(), reveal=AsyncMock(), revert=AsyncMock())
        self.write_catalog({self.entry.key: self.entry})
        return bot

    async def pick(self, picker, interaction):
        for _ in range(3):
            select = picker.children[0]
            select._values = ["0"]
            await select.callback(interaction)

    def write_catalog(self, entries):
        catalog = self.root / ".runtime/catalog.json"
        catalog.parent.mkdir(exist_ok=True)
        catalog.write_bytes(encode(entries))
        return catalog

    async def test_status_picker_filters_pre_upgrade_catalog_and_channels(self):
        old = Challenge(("3-old", "misc", "earlier"), "a" * 64, ())
        entries = {entry.key: entry for entry in (old, self.entry)}
        self.write_catalog(entries)
        bot = self.stub_bot()
        bot.available = lambda interaction: {old.key[0]: self.parent, self.entry.key[0]: self.parent}
        interaction = MagicMock()
        interaction.response.send_message = AsyncMock()
        await Bot.update_challenge(bot, interaction)
        picker = interaction.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(picker, Picker)
        self.assertEqual(picker.choices(), [self.entry.key[0]])

    async def test_challenge_commands_pick_through_the_picker(self):
        bot = self.stub_bot()
        interaction = MagicMock(user=SimpleNamespace(id=3))
        interaction.message = MagicMock(edit=AsyncMock())
        interaction.response.send_message = AsyncMock()
        interaction.response.edit_message = AsyncMock()
        await Bot.submit_flag(bot, interaction)
        sent = interaction.response.send_message.await_args
        self.assertTrue(sent.kwargs["ephemeral"])
        picker = sent.kwargs["view"]
        self.assertIsInstance(picker, Picker)
        await self.pick(picker, interaction)
        bot.submissions.open_modal.assert_awaited_once_with(interaction, "4-current/misc/example")

        await Bot.show_flag(bot, interaction)
        sent = interaction.response.send_message.await_args
        self.assertIn("Choose a competition", sent.args[0])
        await self.pick(sent.kwargs["view"], interaction)
        bot.submissions.reveal.assert_awaited_once_with(interaction, "4-current/misc/example")

        bot.manager = lambda interaction: False
        await Bot.show_flag(bot, interaction)
        sent = interaction.response.send_message.await_args
        self.assertEqual(sent.args[0], "Manage Server permission is required.")
        self.assertNotIn("view", sent.kwargs)
        self.assertEqual(bot.submissions.reveal.await_count, 1)

    async def test_writeup_review_picks_a_pending_record(self):
        ident = self.store.add_writeup(
            self.parent.id, self.entry.identifier, 7, "solver", "body", "public", None
        )
        bot = self.stub_bot()
        bot.submissions.accept_writeup = MagicMock(
            return_value="archive/4-current/misc/example/writeups/writeup-1"
        )
        interaction = MagicMock(user=SimpleNamespace(id=3))
        interaction.message = MagicMock(edit=AsyncMock())
        interaction.response.send_message = AsyncMock()
        interaction.response.edit_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        await Bot.accept_writeup(bot, interaction)
        picker = interaction.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(picker, Picker)
        await self.pick(picker, interaction)

        choice = interaction.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(choice, WriteupChoice)
        select = choice.children[0]
        select._values = ["0"]
        await select.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        bot.submissions.accept_writeup.assert_called_once_with(ident, interaction.user.id)
        self.assertIn("archived under", interaction.followup.send.await_args.args[0])

        bot.manager = lambda interaction: False
        await Bot.reject_writeup(bot, interaction)
        sent = interaction.response.send_message.await_args
        self.assertEqual(sent.args[0], "Manage Server permission is required.")
        self.assertNotIn("view", sent.kwargs)

        self.enterContext(patch.object(bot, "manager", return_value=True))
        self.store.settle_writeup(ident, "accepted", None, 3)
        await Bot.reject_writeup(bot, interaction)
        await self.pick(interaction.response.send_message.await_args.kwargs["view"], interaction)
        sent = interaction.response.send_message.await_args
        self.assertEqual(sent.args[0], "No posted write-ups are waiting for example.")
        self.assertNotIn("view", sent.kwargs)

    async def test_disappearing_folder_rejects_an_open_picker_and_stale_publication(self):
        await self.p.publish(self.parent, self.entry)
        folder = self.p.archive.joinpath(*self.entry.key[:2])
        folder.rename(folder.with_name("renamed"))
        with self.assertRaisesRegex(ValueError, "Open /ctf update again"):
            await self.p.apply_status(self.parent, self.entry, "solved")
        with self.assertRaisesRegex(ValueError, "folder has moved"):
            await self.p.publish(self.parent, self.entry)
        self.assertEqual(self.store.card(self.parent.id, self.entry.identifier).status, "unfinished")
        self.thread.edit.assert_not_awaited()

    async def test_form_pagination_drill_down_and_apply(self):
        self.store.bind(22, "29-event", 21)
        bot = MagicMock(store=self.store)
        bot.work = asyncio.Lock()
        bot.available.return_value = {"29-event": self.parent}
        bot.publisher.apply_status = AsyncMock(return_value="https://discord.com/channels/22/23")
        bot.submissions.open_modal = AsyncMock()
        interaction = MagicMock(user=SimpleNamespace(id=3), guild=SimpleNamespace(id=22))
        interaction.message = MagicMock(edit=AsyncMock())
        interaction.response.edit_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        entries = {}
        for i in range(1, 30):
            key = (f"{i}-event", "category", "challenge")
            entries[key] = Challenge(key, "a" * 64, ())
        picker = Picker(bot, interaction, entries)
        select = picker.children[0]
        self.assertEqual((len(select.options), select.options[0].label), (25, "29-event"))
        await picker.children[-1].callback(interaction)
        self.assertEqual(picker.children[0].options[0].label, "4-event")
        await next(b for b in picker.children if getattr(b, "label", "") == "Previous page").callback(
            interaction
        )
        for choice in [0, 0, 0]:
            select = picker.children[0]
            select._values = [str(choice)]
            await select.callback(interaction)
        bot.submissions.open_modal.assert_awaited_once_with(interaction, "29-event/category/challenge")
        bot.publisher.apply_status.assert_not_awaited()

    def test_prompt_inventory_and_linked_media_only(self):
        folder = self.p.archive.joinpath(*self.entry.key)
        (folder / "README.md").write_text("Listen to [sample](sample.wav).")
        for name in ("sample.wav", "other.jpg", "handout.zip"):
            (folder / name).write_bytes(b"test")
        entries = scan(self.p.archive, self.root / ".runtime/challenges")
        embed, files = card_payload(entries[self.entry.key], self.root, self.p.archive, 10_000)
        self.assertIn("Listen to", embed.description)
        self.assertEqual([f.filename for f in files], ["handouts.json", "sample.wav"])
        for f in files:
            f.close()


class ThreadCreateAutoPullTests(unittest.IsolatedAsyncioTestCase):
    """A thread opened by hand must enroll its channel rule the way a bot thread does."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "state.sqlite")
        self.addCleanup(self.store.db.close)
        self.bot = SimpleNamespace(store=self.store, user=SimpleNamespace(id=42))
        self.guild = MagicMock(id=22)
        self.guild.get_member = MagicMock(side_effect=lambda mid: SimpleNamespace(id=mid, bot=False))
        self.guild.fetch_member = AsyncMock(side_effect=lambda mid: SimpleNamespace(id=mid, bot=False))
        self.thread = MagicMock(spec=discord.Thread)
        self.thread.id, self.thread.parent_id = 23, 21
        self.thread.guild = self.guild
        self.thread.name = "[TEST] hand made"
        self.thread.owner_id = 99
        self.thread.archived = False
        self.thread.fetch_members = AsyncMock(return_value=[])
        self.thread.add_user = AsyncMock()

    async def created(self):
        with patch("ctf_archive_bot.bot.asyncio.sleep", new=AsyncMock()):
            await Bot.on_thread_create(cast(Bot, self.bot), self.thread)

    def added_ids(self):
        return [call.args[0].id for call in self.thread.add_user.await_args_list]

    async def test_rule_lookup_normalises_text_ids(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [7])
        self.assertIsNotNone(active_auto_pull_rule(self.store, "22", "21"))

    async def test_thread_created_by_hand_enrolls_the_saved_rule(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [7, 8])
        await self.created()
        self.assertEqual(self.added_ids(), [7, 8])
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.channel, event.thread, event.added), (21, 23, 2))

    async def test_an_uncached_member_is_fetched_before_it_is_used(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [8])
        self.guild.get_member = MagicMock(return_value=None)
        await self.created()
        self.guild.fetch_member.assert_awaited_once_with(8)
        self.assertEqual(self.added_ids(), [8])

    async def test_the_invoker_is_added_when_the_rule_asks(self):
        self.store.save_thread_pull_rule(22, 21, True, True, [7])
        await self.created()
        self.assertEqual(self.added_ids(), [7, 99])

    async def test_a_thread_the_bot_created_is_not_enrolled_twice(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [7])
        self.thread.owner_id = 42
        await self.created()
        self.thread.fetch_members.assert_not_awaited()
        self.assertFalse(self.thread.add_user.await_args_list)
        self.assertEqual(self.store.recent_thread_pulls(22), [])

    async def test_a_marked_thread_is_left_to_its_creator(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [7])
        self.thread.name = "\u2705misc - example"
        await self.created()
        self.assertFalse(self.thread.add_user.await_args_list)
        self.assertEqual(self.store.recent_thread_pulls(22), [])

    async def test_a_disabled_or_missing_rule_leaves_the_thread_alone(self):
        self.store.save_thread_pull_rule(22, 21, False, True, [7])
        await self.created()
        self.thread.fetch_members.assert_not_awaited()
        self.store.delete_thread_pull_rule(22, 21)
        await self.created()
        self.assertEqual(self.store.recent_thread_pulls(22), [])

    async def test_an_enabled_rule_that_selects_nobody_is_still_recorded(self):
        self.store.save_thread_pull_rule(22, 21, True, False, [])
        await self.created()
        self.assertFalse(self.thread.add_user.await_args_list)
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, event.skipped, event.failed), (0, 0, "[]"))
