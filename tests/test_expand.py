"""A Markdown attachment is expanded in the thread, not only attached."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ctf_archive_bot import submissions
from ctf_archive_bot.state import Store

KEY = ("4-bi0sCTF", "android", "Blinds")


class FakeAttachment:
    def __init__(self, filename, data):
        self.filename = filename
        self.data = data

    async def read(self):
        return self.data


class FakeThread:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, files=None):
        self.sent.append((content, files or []))


def markdown(name, data):
    return submissions.markdown_text(name, data)


class MarkdownTests(unittest.TestCase):
    def test_only_markdown_files_are_expanded(self):
        self.assertEqual(markdown("notes.md", b"# Title\n\nHello"), "# Title\n\nHello")
        self.assertEqual(markdown("NOTES.MARKDOWN", b"- one"), "- one")
        self.assertIsNone(markdown("shot.txt", b"# Title"))
        self.assertIsNone(markdown("blob.md", b"\xff\xfe"))
        self.assertIsNone(markdown("empty.md", b"   "))

    def test_long_text_is_split_into_discord_sized_pieces(self):
        text = "\n".join(f"line {index} " + "x" * 100 for index in range(60))
        pieces = submissions.expand_text(text)
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(piece) <= submissions.EXPAND_CHARS for piece in pieces))
        self.assertEqual("".join(pieces), text)

    def test_a_single_long_line_is_cut_at_the_limit(self):
        pieces = submissions.expand_text("y" * 4000)
        self.assertEqual([len(piece) for piece in pieces], [1800, 1800, 400])


class StageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / ".runtime").mkdir()
        self.store = Store(self.root / ".runtime" / "archive.sqlite3")
        self.addCleanup(self.store.db.close)
        self.thread = FakeThread()

    def flow(self):
        bot = SimpleNamespace(
            store=self.store,
            repo=self.root,
            settings=SimpleNamespace(runtime=self.root / ".runtime"),
            fetch_channel=AsyncMock(return_value=self.thread),
        )
        bot.store.card = lambda parent, challenge: SimpleNamespace(message=55)
        return SimpleNamespace(bot=bot)

    async def test_a_markdown_attachment_is_posted_as_markdown(self):
        interaction = SimpleNamespace(user=SimpleNamespace(id=7, display_name="Polo", name="polo"))
        entry = SimpleNamespace(key=KEY, identifier="id-blinds")
        await submissions.Submissions.stage_writeup(
            self.flow(),
            interaction,
            entry,
            SimpleNamespace(id=21),
            "Body text",
            None,
            "public",
            [FakeAttachment("notes.md", b"# Title\n\nHello"), FakeAttachment("shot.txt", b"plain")],
        )
        self.assertEqual(len(self.thread.sent), 2)
        body, files = self.thread.sent[0]
        self.assertIn("Body text", body)
        self.assertEqual(len(files), 2)
        expanded = self.thread.sent[1][0]
        self.assertTrue(expanded.startswith("**notes.md**"))
        self.assertIn("# Title", expanded)
        self.assertNotIn("plain", expanded)

    async def test_a_write_up_without_markdown_posts_once(self):
        interaction = SimpleNamespace(user=SimpleNamespace(id=7, display_name="Polo", name="polo"))
        entry = SimpleNamespace(key=KEY, identifier="id-blinds")
        await submissions.Submissions.stage_writeup(
            self.flow(),
            interaction,
            entry,
            SimpleNamespace(id=21),
            "Body text",
            None,
            "public",
            [FakeAttachment("shot.txt", b"plain")],
        )
        self.assertEqual(len(self.thread.sent), 1)


if __name__ == "__main__":
    unittest.main()
