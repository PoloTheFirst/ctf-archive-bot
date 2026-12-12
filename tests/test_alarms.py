import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from ctf_archive_bot.alarms import OFFSETS, AlarmModal, AlarmScheduler, parse_time, slugify
from ctf_archive_bot.state import Store

UTC = 1767355200  # 2026-01-02 12:00 UTC


class TimeTests(unittest.TestCase):
    def test_utc_and_offsets(self):
        self.assertEqual(parse_time("2026-01-02 12:00 UTC"), UTC)
        self.assertEqual(parse_time("2026-01-02T12:00Z"), UTC)
        self.assertEqual(parse_time("2026-01-02 12:00 +08:00"), UTC - 8 * 3600)
        self.assertEqual(parse_time("2026-01-02 12:00 -05:00"), UTC + 5 * 3600)

    def test_epoch_and_errors(self):
        self.assertEqual(parse_time("1767355200"), UTC)
        for bad in ("", "tomorrow", "2026-13-01 12:00 UTC", "123"):
            with self.assertRaises(ValueError):
                parse_time(bad)

    def test_slugify(self):
        self.assertEqual(slugify("bi0sCTF 2026: Finals!"), "bi0sctf-2026-finals")
        self.assertEqual(slugify(""), "event")


class AlarmSchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "bot.sqlite3")
        self.store.bind(1, "4-example", 2)
        self.channel = SimpleNamespace(send=AsyncMock())
        self.queue = SimpleNamespace(enqueue=AsyncMock(return_value="job1"))
        self.bot = SimpleNamespace(
            store=self.store,
            get_channel=lambda _id: self.channel,
            get_guild=lambda _id: MagicMock(),
            pulls=SimpleNamespace(
                queue=self.queue, resolve=MagicMock(return_value=[{"key": ("4-example", "misc", "a")}])
            ),
            settings=SimpleNamespace(feature=lambda name: name == "pull"),
        )
        self.alarms = SimpleNamespace(bot=self.bot)
        self.scheduler = AlarmScheduler(self.bot, interval=1)
        self.now = int(time.time())

    def alarm(self, offsets=(0,), auto_crawl=0, start_at=None):
        self.store.add_alarm(
            "alarm1",
            1,
            2,
            "4-example",
            "Example 2026",
            start_at or self.now + 5,
            None,
            None,
            json.dumps(list(offsets)),
            None,
            0,
            auto_crawl,
            7,
        )

    async def test_fires_each_reminder_once(self):
        self.alarm(offsets=(300, 0))
        await self.scheduler.tick(now=self.now + 10)
        self.assertEqual(self.channel.send.await_count, 1)
        await self.scheduler.tick(now=self.now + 20)
        self.assertEqual(self.channel.send.await_count, 1)
        fired = json.loads(self.store.alarm("alarm1").fired)
        self.assertEqual(fired, [0])

    async def test_skips_reminders_before_creation(self):
        self.alarm(offsets=(3600, 0), start_at=self.now + 30)
        await self.scheduler.tick(now=self.now + 60)
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_auto_crawl_off_by_default(self):
        self.alarm(offsets=(0,))
        await self.scheduler.tick(now=self.now + 10)
        self.queue.enqueue.assert_not_awaited()

    async def test_auto_crawl_enqueues_at_t0(self):
        self.alarm(offsets=(0,), auto_crawl=1)
        await self.scheduler.tick(now=self.now + 10)
        self.queue.enqueue.assert_awaited_once()

    async def test_mention_is_allowed_explicitly(self):
        self.alarm(offsets=(0,))
        self.store.set_alarm("alarm1", fired="[]")
        await self.scheduler.tick(now=self.now + 10)
        kwargs = self.channel.send.await_args.kwargs
        self.assertIsNone(kwargs["content"])

    def test_modal_has_five_labels(self):
        modal = AlarmModal(self.alarms, "Example")
        self.assertEqual(len(modal.children), 5)
        self.assertEqual(modal.title, "Set an event alarm")
        self.assertEqual(len(OFFSETS), 6)


if __name__ == "__main__":
    unittest.main()
