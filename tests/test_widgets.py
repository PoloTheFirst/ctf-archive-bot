"""Every interactive View and Modal must build against the installed discord.py.

A missing attribute such as discord.ui.StringSelect raises only when a member
enters the command, so each widget is constructed here with the smallest fakes.
"""

import pathlib
import re
import unittest
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import discord

from ctf_archive_bot import alarms, downloads, picker, pull, submissions
from ctf_archive_bot.bot import Bot

KEY = ("4-bi0sCTF", "android", "Blinds")


def entry():
    return SimpleNamespace(key=KEY, identifier="id-blinds")


def interaction():
    guild = SimpleNamespace(id=8)
    channel = SimpleNamespace(id=9)
    return SimpleNamespace(
        user=SimpleNamespace(id=7), guild=guild, guild_id=guild.id, channel=channel, channel_id=channel.id
    )


def flow():
    return SimpleNamespace(bot=SimpleNamespace())


class DiscordAttributeTests(unittest.TestCase):
    def test_every_referenced_discord_attribute_exists(self):
        root = pathlib.Path(__file__).resolve().parent.parent / "ctf_archive_bot"
        missing = set()
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r"\bdiscord(?:\.ui)?\.[A-Za-z_][A-Za-z0-9_]*", text):
                target = discord
                for part in match.group(0).split(".")[1:]:
                    if not hasattr(target, part):
                        missing.add(f"{path.name}: {match.group(0)}")
                        break
                    target = getattr(target, part)
        self.assertEqual(missing, set())


class WidgetBuildTests(unittest.TestCase):
    def test_flag_modal(self):
        modal = submissions.FlagModal(flow(), entry(), SimpleNamespace(id=1))
        self.assertEqual(len(modal.to_dict()["components"]), 2)

    def test_writeup_modal(self):
        modal = submissions.WriteupModal(flow(), entry(), SimpleNamespace(id=1))
        components = modal.to_dict()["components"]
        self.assertEqual(len(components), 4)
        visibility = components[2]["component"]
        self.assertEqual(visibility["type"], discord.ComponentType.string_select.value)
        self.assertEqual([option["value"] for option in visibility["options"]], ["public", "managers"])

    def test_review_view(self):
        view = submissions.ReviewView(flow(), entry(), SimpleNamespace(id=1), "flag{test}", "")
        self.assertEqual(len(view.children), 3)

    def test_writeup_choice(self):
        records = [SimpleNamespace(id=4, author_name="Polo", visibility="public")]
        view = submissions.WriteupChoice(SimpleNamespace(), interaction(), KEY, records, "accept")
        self.assertEqual(len(view.children), 1)

    def test_download_form(self):
        bot = SimpleNamespace(publisher=SimpleNamespace(current="4-bi0sCTF"))
        view = downloads.DownloadForm(SimpleNamespace(bot=bot), interaction(), {KEY: entry()})
        self.assertEqual([type(child).__name__ for child in view.children], ["Select", "Select", "Button"])
        self.assertEqual(view.scope_value, "unfinished")

    def test_picker(self):
        view = picker.Picker(SimpleNamespace(), interaction(), {KEY: entry()})
        self.assertEqual(len(view.children), 1)

    def test_picker_after_back(self):
        view = picker.Picker(SimpleNamespace(), interaction(), {KEY: entry()}, start=("4-bi0sCTF",))
        self.assertEqual(
            [child.label for child in view.children if isinstance(child, discord.ui.Button)], ["Back"]
        )

    def test_pull_modal(self):
        modal = pull.PullModal(SimpleNamespace(), interaction(), ["crypto", "web"])
        self.assertEqual(len(modal.to_dict()["components"]), 5)

    def test_confirm_view(self):
        view = pull.ConfirmView(SimpleNamespace(), SimpleNamespace(event="4-bi0sCTF"), 7)
        self.assertTrue(view.children)

    def test_alarm_modal(self):
        modal = alarms.AlarmModal(SimpleNamespace())
        self.assertEqual(len(modal.to_dict()["components"]), 5)

    def test_alarm_end_modal(self):
        modal = alarms.EndModal(SimpleNamespace(draft={}))
        self.assertEqual(len(modal.to_dict()["components"]), 1)

    def test_alarm_confirm(self):
        draft: dict[str, object] = {
            "name": "bi0sCTF",
            "start_at": None,
            "end_at": None,
            "channel": 9,
            "mention": None,
            "reminders": [],
            "message": "",
        }
        view = alarms.AlarmConfirm(SimpleNamespace(), draft, 7)
        self.assertTrue(view.children)


class FakeResponse:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.modal = None

    async def send_message(self, content=None, **kwargs):
        self.sent.append((content, kwargs))

    async def edit_message(self, **kwargs):
        self.edited.append(kwargs)

    async def defer(self, **kwargs):
        self.edited.append({"deferred": kwargs})

    async def send_modal(self, modal):
        self.modal = modal


class FakeMessage:
    def __init__(self):
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


def click():
    guild = SimpleNamespace(id=8)
    return SimpleNamespace(
        user=SimpleNamespace(id=7),
        guild=guild,
        guild_id=guild.id,
        channel=SimpleNamespace(id=9),
        channel_id=9,
        message=FakeMessage(),
        response=FakeResponse(),
    )


class MenuHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_picker_handoff_clears_its_controls(self):
        picked = []

        async def on_pick(interaction, key):
            picked.append(key)

        view = picker.Picker(
            SimpleNamespace(), interaction(), {KEY: entry()}, on_pick=on_pick, start=("4-bi0sCTF", "android")
        )
        press = click()
        select = view.children[0]
        select._values = ["0"]
        self.assertTrue(await view.interaction_check(press))
        await select.callback(press)
        self.assertEqual(picked, [KEY])
        self.assertEqual(press.message.edits, [{"view": None}])

    async def test_picker_answers_a_foreign_click(self):
        view = picker.Picker(SimpleNamespace(), interaction(), {KEY: entry()})
        press = click()
        press.user = SimpleNamespace(id=99)
        self.assertFalse(await view.interaction_check(press))
        self.assertEqual(press.response.sent[0][1], {"ephemeral": True})

    async def test_picker_timeout_clears_its_controls(self):
        view = picker.Picker(SimpleNamespace(), interaction(), {KEY: entry()})
        press = click()
        await view.interaction_check(press)
        await view.on_timeout()
        self.assertEqual(press.message.edits, [{"view": None}])

    async def test_download_form_clears_its_controls_on_package(self):
        class FakeDownloads:
            bot = SimpleNamespace(publisher=SimpleNamespace(current="4-bi0sCTF"))

            async def enqueue(self, interaction, event, scope, challenge=None):
                return "job-1"

        form = downloads.DownloadForm(FakeDownloads(), interaction(), {KEY: entry()})
        press = click()
        self.assertTrue(await form.interaction_check(press))
        await form.proceed(press)
        self.assertEqual(press.message.edits, [{"view": None}])
        self.assertIn("Packaging 4-bi0sCTF", press.response.sent[0][0])

    async def test_writeup_choice_clears_its_controls_on_pick(self):
        class FakeBot:
            def __init__(self):
                self.reviews = []

            async def review_writeup(self, interaction, record, action):
                self.reviews.append((record.id, action))

        bot = FakeBot()
        records = [SimpleNamespace(id=4, author_name="Polo", visibility="public")]
        view = submissions.WriteupChoice(bot, interaction(), KEY, records, "accept")
        press = click()
        self.assertTrue(await view.interaction_check(press))
        select = view.children[0]
        select._values = ["0"]
        await select.callback(press)
        self.assertEqual(bot.reviews, [(4, "accept")])
        self.assertEqual(press.message.edits, [{"view": None}])

    async def test_writeup_choice_names_the_command(self):
        records = [SimpleNamespace(id=4, author_name="Polo", visibility="public")]
        view = submissions.WriteupChoice(SimpleNamespace(), interaction(), KEY, records, "accept")
        self.assertEqual(view.content(), "1 write-up(s) waiting for /ctf writeup accept.")


class ClickResponse:
    def __init__(self, done=False):
        self.done = done
        self.sent = []

    def is_done(self):
        return self.done

    async def send_message(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        self.done = True


class UnclaimedClickTests(unittest.IsolatedAsyncioTestCase):
    def click(self, kind=discord.InteractionType.component, done=False):
        return SimpleNamespace(type=kind, response=ClickResponse(done), message=SimpleNamespace(id=77))

    async def test_an_unclaimed_click_is_answered(self):
        press = self.click()
        with patch("ctf_archive_bot.bot.asyncio.sleep", new=AsyncMock()):
            await Bot.on_interaction(cast(Bot, SimpleNamespace()), press)
        self.assertEqual(
            press.response.sent[0][0], "That menu is out of date. Run the command again for a fresh one."
        )
        self.assertEqual(press.response.sent[0][1], {"ephemeral": True})

    async def test_an_answered_click_is_left_alone(self):
        press = self.click(done=True)
        with patch("ctf_archive_bot.bot.asyncio.sleep", new=AsyncMock()):
            await Bot.on_interaction(cast(Bot, SimpleNamespace()), press)
        self.assertEqual(press.response.sent, [])

    async def test_a_command_never_reaches_the_net(self):
        press = self.click(kind=discord.InteractionType.application_command)
        with patch("ctf_archive_bot.bot.asyncio.sleep", new=AsyncMock()):
            await Bot.on_interaction(cast(Bot, SimpleNamespace()), press)
        self.assertEqual(press.response.sent, [])


class AttachmentLimitTests(unittest.TestCase):
    def test_write_ups_take_two_files_of_twenty_megabytes(self):
        self.assertEqual((submissions.MAX_FILES, submissions.MAX_UPLOAD), (2, 20 * 1024 * 1024))
        modal = submissions.WriteupModal(flow(), entry(), SimpleNamespace(id=1))
        label = modal.to_dict()["components"][3]
        self.assertEqual(label["description"], "Up to 2 files, 20 MB in total.")
        self.assertEqual(label["component"]["max_values"], 2)


if __name__ == "__main__":
    unittest.main()
