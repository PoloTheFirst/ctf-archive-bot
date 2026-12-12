import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from ctf_archive_bot.archive import Challenge, encode
from ctf_archive_bot.config import load
from ctf_archive_bot.pull import PullPlan, PullQueue, Pulls, eta_seconds
from ctf_archive_bot.state import Store


class PullTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.bind(1, "4-example", 2)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        (self.repo / ".runtime").mkdir()
        self.archive = self.repo / "archive"
        self.entries = {}
        for name in ("a", "b"):
            entry = Challenge(("4-example", "misc", name), "f" * 64, ())
            self.entries[entry.key] = entry
        third = Challenge(("4-example", "crypto", "c"), "e" * 64, ())
        self.entries[third.key] = third
        (self.repo / ".runtime/catalog.json").write_bytes(encode(self.entries))
        for key in self.entries:
            self.archive.joinpath(*key).mkdir(parents=True)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id = 2
        self.channel.permissions_for.return_value = SimpleNamespace(view_channel=True)
        self.channel.send = AsyncMock()
        self.guild = MagicMock(id=1)
        self.guild.get_channel.return_value = self.channel
        self.guild.active_threads = AsyncMock(return_value=[])
        self.bot = SimpleNamespace(
            repo=self.repo,
            archive=self.archive,
            first_number=4,
            settings=load(self.repo, local=True),
            store=self.store,
            publisher=SimpleNamespace(current="4-example"),
            get_guild=lambda gid: self.guild,
            get_channel=lambda ident: self.channel,
            get_user=lambda ident: None,
            fetch_channel=AsyncMock(),
        )
        self.pulls = Pulls(self.bot)

    def plan(self, **fields):
        values: dict[str, Any] = dict(
            event="4-example",
            guild=1,
            channel=2,
            thread=None,
            members=[7],
            categories=["*"],
            scope="unfinished",
            mode="now",
            preset="",
        )
        values.update(fields)
        return PullPlan(**values)

    def test_plan_round_trip_and_eta(self):
        plan = self.plan(entries=[{"parent": 2, "key": ["4-example", "misc", "a"], "identifier": "x"}])
        self.assertEqual(PullPlan.from_json(plan.to_json()).entries[0]["parent"], 2)
        with self.assertRaises(ValueError):
            PullPlan.from_json("{}")
        self.assertGreater(eta_seconds(10, 5), eta_seconds(1, 5))

    def solve(self, name):
        ident = self.entries[("4-example", "misc", name)].identifier
        self.store.reserve(2, ident)
        self.store.checkpoint(2, ident, status="solved", applied="solved")

    def test_unfinished_filter_skips_recorded_status(self):
        self.solve("b")
        entries = self.pulls.resolve(self.guild, self.plan())
        self.assertEqual(sorted(entry["key"][2] for entry in entries), ["a", "c"])

    def test_all_filter_and_category_selection(self):
        self.solve("b")
        entries = self.pulls.resolve(self.guild, self.plan(scope="all", categories=["misc"]))
        self.assertEqual(sorted(entry["key"][2] for entry in entries), ["a", "b"])

    def test_missing_archive_folder_is_not_pulled(self):
        folder = self.archive.joinpath("4-example", "crypto", "c")
        folder.rmdir()
        entries = self.pulls.resolve(self.guild, self.plan(categories=["crypto"]))
        self.assertEqual(entries, [])

    async def test_enqueue_writes_a_resumable_job(self):
        queue = PullQueue(self.bot)
        plan = self.plan(entries=[{"parent": 2, "key": ["4-example", "misc", "a"], "identifier": "f" * 64}])
        job_id = await queue.enqueue(plan, 7)
        job = self.store.job(job_id)
        self.assertEqual((job.kind, job.state, job.total), ("pull", "queued", 1))
        self.assertEqual(PullPlan.from_json(job.config).entries[0]["key"][2], "a")

    async def test_worker_enrolls_once_and_records_progress(self):
        queue = PullQueue(self.bot)
        member = SimpleNamespace(id=7, bot=False)
        self.guild.get_member.return_value = member
        self.guild.get_role.return_value = None
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.parent_id, thread.archived = 99, 2, False
        thread.add_user = AsyncMock()
        thread.fetch_members = AsyncMock(return_value=[])
        self.bot.fetch_channel = AsyncMock(return_value=thread)
        entry = self.entries[("4-example", "misc", "a")]

        seen = {}

        async def publish(parent, challenge, **kwargs):
            seen.update(kwargs)
            self.store.reserve(parent.id, challenge.identifier)
            self.store.checkpoint(parent.id, challenge.identifier, message=99)
            return "posted"

        self.bot.publisher = SimpleNamespace(current="4-example", publish=publish)
        self.store.save_thread_pull_rule(1, 2, True, True, [7])
        plan = self.plan(entries=[{"parent": 2, "key": list(entry.key), "identifier": entry.identifier}])
        job_id = await queue.enqueue(plan, 7)
        with patch("ctf_archive_bot.pull.enroll_members", AsyncMock(return_value=(1, 0))) as enroll:
            await queue.execute(job_id, plan)
        job = self.store.job(job_id)
        self.assertEqual((job.state, job.progress, job.total), ("done", 1, 1))
        enroll.assert_awaited_once()
        self.assertIs(seen["auto_pull"], False)
        self.assertIn("1 added", self.channel.send.await_args.args[0])
