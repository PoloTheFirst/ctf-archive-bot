"""The solve message shows the submitted flag."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ctf_archive_bot import submissions

KEY = ("4-bi0sCTF", "android", "Blinds")
DIGEST = "ce99ea638b0efd9c4d1f"


class FakeThread:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, files=None):
        self.sent.append(content)


class AnnounceTests(unittest.TestCase):
    def flow(self):
        thread = FakeThread()
        card = SimpleNamespace(message=55)
        bot = SimpleNamespace(
            store=SimpleNamespace(card=lambda parent, ident: card),
            fetch_channel=AsyncMock(return_value=thread),
        )
        flow = object.__new__(submissions.Submissions)
        flow.bot = bot
        return flow, thread

    def announce(self, *args):
        flow, thread = self.flow()
        interaction = SimpleNamespace(user=SimpleNamespace(display_name="JPolo", name="jpolo"))
        entry = SimpleNamespace(key=KEY, identifier="ident")
        parent = SimpleNamespace(id=1)
        asyncio.run(flow.announce(interaction, entry, parent, "solved", DIGEST, "", *args))
        return thread.sent[0]

    def test_the_flag_is_printed_with_the_solve(self):
        message = self.announce("flag{blinds_are_open}")
        self.assertIn("Flag · flag{blinds_are_open}", message)
        self.assertNotIn("Flag sha256", message)
        self.assertIn("**Blinds** solved by JPolo", message)

    def test_a_missing_flag_falls_back_to_the_digest(self):
        message = self.announce()
        self.assertIn("Flag sha256 · ce99ea638b0efd9c…", message)


if __name__ == "__main__":
    unittest.main()
