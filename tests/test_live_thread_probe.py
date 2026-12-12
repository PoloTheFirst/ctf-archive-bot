import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from ctf_archive_bot.state import Store
from tools import live_thread_probe as probe


class LiveThreadProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "state.sqlite")
        self.addCleanup(self.store.db.close)
        self.store.save_thread_pull_rule(1, 11, True, False, [7])

        self.bot_member = SimpleNamespace(id=99, bot=True)
        self.thread = MagicMock(spec=discord.Thread)
        self.thread.id, self.thread.parent_id = 500, 11
        self.thread.name, self.thread.archived = "probe", False
        self.thread.guild = SimpleNamespace(id=1)
        self.thread.jump_url = "https://discord.example/thread/500"
        self.thread.fetch_members = AsyncMock(return_value=[SimpleNamespace(id=7)])
        self.guild = MagicMock(id=1)
        self.guild.get_member.return_value = None
        self.guild.fetch_member = AsyncMock(return_value=self.bot_member)
        self.guild.active_threads = AsyncMock(return_value=[self.thread])
        self.guild.fetch_channel = AsyncMock(return_value=self.channel())

    def channel(self):
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 11
        channel.send = AsyncMock(return_value=SimpleNamespace(id=900))
        channel.permissions_for = lambda member: SimpleNamespace(
            view_channel=True, create_public_threads=True, send_messages=True, manage_threads=True
        )
        return channel

    def args(self, **overrides):
        values = {"channel": 11, "name": "probe"}
        values.update(overrides)
        return SimpleNamespace(**values)

    async def test_run_probe_uses_the_saved_rule_and_reports_telemetry(self):
        channel = self.guild.fetch_channel.return_value
        client = SimpleNamespace(
            user=SimpleNamespace(id=99),
            fetch_channel=AsyncMock(return_value=SimpleNamespace(guild=SimpleNamespace(id=1))),
            fetch_guild=AsyncMock(return_value=self.guild),
        )
        settings = SimpleNamespace(repo=self.root, archive=self.root / "archive", current="4-current")
        with patch(
            "ctf_archive_bot.discord_sync.create_public_thread", new=AsyncMock(return_value=self.thread)
        ) as create:
            result = await probe.run_probe(client, self.store, settings, self.args())

        create.assert_awaited_once()
        assert create.await_args is not None
        self.assertIs(create.await_args.args[0], channel)
        self.assertEqual(create.await_args.args[1], "probe")
        self.guild.get_member.assert_called_once_with(99)
        self.guild.fetch_member.assert_awaited_once_with(99)
        self.thread.add_user.assert_not_awaited()
        self.assertTrue(result["verified"])
        self.assertEqual(
            (result["thread_id"], result["parent_id"], result["mentions"]), ("500", "11", "disabled")
        )
        self.assertEqual(result["telemetry"]["skipped"], 1)
        self.assertEqual(result["telemetry"]["failed"], [])
        self.assertEqual(result["active_threads"], 1)
        self.assertEqual(self.store.recent_thread_pulls(1)[0].thread, 500)

    async def test_saved_rule_requires_an_enabled_rule_with_explicit_targets(self):
        with self.assertRaisesRegex(probe.ProbeError, "no enabled saved"):
            probe.saved_rule(self.store, 1, 12)
        self.store.save_thread_pull_rule(1, 13, True, False, [])
        with self.assertRaisesRegex(probe.ProbeError, "no explicit member"):
            probe.saved_rule(self.store, 1, 13)

    def test_dry_run_is_offline_and_rejects_mentions(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(probe.main(["--channel", "123"]), 0)
        body = json.loads(out.getvalue())
        self.assertFalse(body["confirmed"])
        self.assertEqual(
            (body["channel_id"], body["mentions"], body["left_active"]), ("123", "disabled", True)
        )

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(probe.main(["--channel", "123", "--name", "hi @here"]), 2)
        self.assertIn("must not contain @", err.getvalue())


if __name__ == "__main__":
    unittest.main()
