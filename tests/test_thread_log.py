import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from ctf_archive_bot.thread_log import capture, render


def make_message(display_name, content, when, attachments=(), user_id=None):
    author = SimpleNamespace(display_name=display_name)
    if user_id is not None:
        author.id = user_id
    return SimpleNamespace(
        created_at=when,
        author=author,
        content=content,
        attachments=list(attachments),
    )


class ThreadLogRenderTests(unittest.TestCase):
    def test_300_messages_are_deterministic_and_chronological(self):
        start = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        messages = [
            make_message(
                f"user{index % 5}",
                f"message {index} <@!{100000000000000000 + index}>",
                start + timedelta(seconds=index),
                user_id=100000000000000000 + index,
            )
            for index in range(300)
        ]

        first = render(messages, limit=5000, thread_title="Big Thread")
        second = render(messages, limit=5000, thread_title="Big Thread")

        self.assertEqual(first, second)
        self.assertTrue(first.endswith("\n"))
        self.assertIn("Showing 300 of 300 messages (limit 5000; truncated: no)", first)
        headers = [line for line in first.splitlines() if line.startswith("**")]
        self.assertEqual(len(headers), 300)
        timestamps = [line.split(" · ")[1] for line in headers]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertNotIn("<@", first)
        self.assertNotRegex(first, r"<@!?\d+>")

    def test_truncation_keeps_the_oldest_messages_and_records_the_cap(self):
        base_time = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        messages = [
            make_message(f"user{index}", f"message {index}", base_time + timedelta(minutes=index))
            for index in range(5)
        ]
        shuffled = [messages[3], messages[1], messages[4], messages[0], messages[2]]

        output = render(shuffled, limit=3, thread_title="Small")
        self.assertIn("Showing 3 of 5 messages (limit 3; truncated: yes)", output)
        positions = [output.index(f"message {index}") for index in range(3)]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("message 3", output)
        self.assertNotIn("message 4", output)

        complete = render(shuffled, limit=10)
        self.assertIn("Showing 5 of 5 messages (limit 10; truncated: no)", complete)

        empty = render(shuffled, limit=0)
        self.assertIn("Showing 0 of 5 messages (limit 0; truncated: yes)", empty)
        self.assertFalse(any(line.startswith("**") for line in empty.splitlines()))

    def test_mentions_are_replaced_and_raw_ids_are_not_emitted(self):
        when = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        message = make_message(
            "Alice",
            "self <@123> and <@!123> other <@456> role <@&789> channel <#101112>",
            when,
            user_id=123,
        )
        output = render([message], limit=50, thread_title="Mentions")

        self.assertIn("self Alice and Alice other @mention role @role channel #channel", output)
        self.assertNotIn("<@", output)
        self.assertNotIn("<#", output)
        self.assertNotRegex(output, r"<@!?\d+>")
        self.assertNotIn("789", output)
        self.assertNotIn("101112", output)

        marked = make_message(
            "A*lic_e",
            f"tick {chr(96)}code{chr(96)} and **bold**",
            when,
            user_id=999,
        )
        marked_output = render([marked], limit=10)
        self.assertIn("**A\\*lic\\_e**", marked_output)
        self.assertIn("\\*\\*bold\\*\\*", marked_output)
        self.assertIn("\\" + chr(96) + "code" + "\\" + chr(96), marked_output)

    def test_attachment_names_are_sanitised(self):
        when = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        message = make_message(
            "Alice",
            "files",
            when,
            attachments=[
                SimpleNamespace(filename="../../secret?.txt", size=12),
                SimpleNamespace(filename="notes.md", size=3),
                SimpleNamespace(filename="a\\b.txt", size=0),
            ],
        )
        output = render([message], limit=10)

        self.assertIn("attachments/..／..／secret？.txt (12 bytes)", output)
        self.assertIn("attachments/notes.md (3 bytes)", output)
        self.assertIn("attachments/a＼b.txt (0 bytes)", output)
        self.assertNotIn("../", output)
        self.assertNotIn("?", output)
        self.assertNotIn("\\", output.replace("＼", ""))

    def test_timezone_normalisation_and_stable_order(self):
        earlier = make_message(
            "Eve", "earlier", datetime(2026, 1, 2, 2, 0, tzinfo=timezone.utc)
        )
        naive = make_message("Naive", "naive", datetime(2026, 1, 2, 3, 4))
        plus_two = make_message(
            "PlusTwo",
            "aware",
            datetime(2026, 1, 2, 5, 4, tzinfo=timezone(timedelta(hours=2))),
        )

        output = render([naive, plus_two, earlier], limit=10)
        self.assertIn("**Eve** · 2026-01-02 02:00 UTC", output)
        self.assertIn("**Naive** · 2026-01-02 03:04 UTC", output)
        self.assertIn("**PlusTwo** · 2026-01-02 03:04 UTC", output)
        self.assertLess(output.index("earlier"), output.index("naive"))
        self.assertLess(output.index("naive"), output.index("aware"))

    def test_title_fallback_and_mention_removal(self):
        output = render([], limit=5, thread_title="My <@123> Thread")
        self.assertTrue(output.startswith("# My @mention Thread\n\n"))
        self.assertIn("Showing 0 of 0 messages (limit 5; truncated: no)", output)
        self.assertTrue(render([], limit=5).startswith("# Thread log\n\n"))

    def test_invalid_limit_is_rejected(self):
        with self.assertRaises(ValueError):
            render([], limit=-1)
        with self.assertRaises(ValueError):
            render([], limit="5")


class ThreadLogCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_capture_reads_oldest_first_and_handles_short_history(self):
        calls = {}
        when = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        messages = [
            make_message("Alice", "one", when),
            make_message("Bob", "two", when + timedelta(minutes=1)),
        ]

        class FakeHistory:
            def __init__(self, items):
                self.items = items

            def __aiter__(self):
                async def iterate():
                    for item in self.items:
                        yield item

                return iterate()

        class FakeThread:
            name = "Captured Thread"

            def history(self, **kwargs):
                calls.update(kwargs)
                return FakeHistory(messages)

        output = await capture(FakeThread(), limit=100)

        self.assertEqual(calls, {"limit": 100, "oldest_first": True})
        self.assertTrue(output.startswith("# Captured Thread\n\n"))
        self.assertIn("Showing 2 of 2 messages (limit 100; truncated: no)", output)
        self.assertIn("**Alice**", output)
        self.assertIn("**Bob**", output)


if __name__ == "__main__":
    unittest.main()
