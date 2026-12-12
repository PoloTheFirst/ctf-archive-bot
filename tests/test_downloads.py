import asyncio
import hashlib
import json
import os
import pathlib
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from ctf_archive_bot.downloads import DownloadForm, Downloads, sweep_packages
from ctf_archive_bot.state import Store


def read_member(tar, name: str) -> bytes:
    stream = tar.extractfile(name)
    if stream is None:
        raise AssertionError(f"missing regular archive member {name!r}")
    with stream:
        return stream.read()


class FakePulls:
    def __init__(self, key):
        self.key = key

    def resolve(self, guild, plan):
        return [{"key": list(self.key)}]

    def catalog(self):
        return {self.key: SimpleNamespace(identifier="id-1")}


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)
        self.archive = self.root / "archive"
        self.key = ("10-test-event", "Web", "Example")
        folder = self.archive.joinpath(*self.key)
        folder.mkdir(parents=True)
        (folder / "README.md").write_text("# Example\n")
        self.store = Store(self.root / "bot.sqlite3")
        self.addCleanup(self.store.db.close)
        self.bot = SimpleNamespace(
            store=self.store,
            archive=self.archive,
            settings=SimpleNamespace(runtime=self.root / "runtime", thread_log_limit=50),
            pulls=FakePulls(self.key),
            get_guild=lambda guild: object(),
            get_channel=lambda channel: None,
        )
        self.downloads = Downloads(self.bot)

    def test_execute_writes_a_package_and_marks_the_job_done(self):
        interaction = SimpleNamespace(guild_id=1, channel_id=2, user=SimpleNamespace(id=3))
        job_id = asyncio.run(self.downloads.enqueue(interaction, self.key[0], "all"))
        asyncio.run(self.downloads.execute(job_id))
        job = self.store.job(job_id)
        self.assertEqual(job.state, "done")
        self.assertEqual((job.progress, job.total), (1, 1))
        artifact = pathlib.Path(job.artifact)
        self.assertTrue(artifact.is_file())
        import tarfile

        with tarfile.open(artifact) as tar:
            manifest = json.loads(read_member(tar, f"{self.key[0]}/manifest.json"))
        self.assertEqual([(c["category"], c["name"]) for c in manifest["challenges"]], [("Web", "Example")])
        self.assertEqual(manifest["scope"], "all")
        self.assertEqual(job.artifact_sha256, hashlib.sha256(artifact.read_bytes()).hexdigest())
        self.assertEqual(job.artifact_bytes, artifact.stat().st_size)

    def test_the_console_can_request_a_package_end_to_end(self):
        from fastapi.testclient import TestClient

        from ctf_archive_bot.api import create_app

        self.store.db.close()
        self.store.db = sqlite3.connect(str(self.root / "bot.sqlite3"), timeout=30, check_same_thread=False)
        self.addCleanup(self.store.db.close)
        self.store.bind(1, self.key[0], 2)
        self.bot.guilds = [SimpleNamespace(id=1)]
        self.bot.settings.control_credential = "secret"
        self.bot.downloads = self.downloads
        client = TestClient(create_app(self.bot))
        self.addCleanup(client.close)
        auth = {"Authorization": "Bearer secret"}
        response = client.post("/api/v1/archives", json={"event": self.key[0], "scope": "all"}, headers=auth)
        self.assertEqual(response.status_code, 202)
        job_id = response.json()["job_id"]
        queued = self.store.job(job_id)
        self.assertEqual((queued.kind, queued.state, queued.channel), ("archive", "queued", 2))
        asyncio.run(self.downloads.execute(job_id))
        done = self.store.job(job_id)
        self.assertEqual(done.state, "done")
        artifact = pathlib.Path(done.artifact)
        jobs = client.get("/api/v1/archives", headers=auth).json()["jobs"]
        entry = next(job for job in jobs if job["id"] == job_id)
        self.assertEqual(entry["kind"], "archive")
        self.assertEqual(entry["artifact_sha256"], hashlib.sha256(artifact.read_bytes()).hexdigest())
        self.assertEqual(entry["artifact_bytes"], artifact.stat().st_size)

    def test_one_challenge_scope_downloads_only_that_challenge(self):
        other = ("10-test-event", "Pwn", "Other")
        self.bot.pulls = FakePulls(self.key)
        self.bot.pulls.resolve = lambda guild, plan: [{"key": list(other)}, {"key": list(self.key)}]
        interaction = SimpleNamespace(guild_id=1, channel_id=2, user=SimpleNamespace(id=3))
        job_id = asyncio.run(self.downloads.enqueue(interaction, self.key[0], "challenge", self.key))
        asyncio.run(self.downloads.execute(job_id))
        job = self.store.job(job_id)
        self.assertEqual((job.state, job.total), ("done", 1))
        import tarfile

        with tarfile.open(job.artifact) as tar:
            manifest = json.loads(read_member(tar, f"{self.key[0]}/manifest.json"))
        self.assertEqual([(c["category"], c["name"]) for c in manifest["challenges"]], [("Web", "Example")])

    def test_announce_links_a_package_that_is_too_large_to_attach(self):
        sent = {}

        class Channel:
            async def send(self, **options):
                sent.update(options)

        async def deliver(destination, size):
            return "https://example.test/package.tar.gz?signature=abc"

        self.bot.get_channel = lambda channel: Channel()
        self.enterContext(patch.object(self.downloads, "deliver", new=deliver))
        destination = self.root / "package.tar.gz"
        destination.write_bytes(b"x")
        job = SimpleNamespace(id="abc123", channel=2)
        asyncio.run(
            self.downloads.announce(job, destination, {"bytes": 900 * 1024 * 1024, "challenges": 11981})
        )
        self.assertNotIn("file", sent)
        self.assertEqual(sent["view"].children[0].url, "https://example.test/package.tar.gz?signature=abc")
        fields = {field.name: field.value for field in sent["embed"].fields}
        self.assertEqual(fields["Challenges"], "11981")
        self.assertEqual(fields["File"], "package.tar.gz")
        self.assertEqual(fields["Transcripts"], "Included")

    def test_announce_attaches_a_small_package(self):
        sent = {}

        class Channel:
            async def send(self, **options):
                sent.update(options)

        self.bot.get_channel = lambda channel: Channel()
        destination = self.root / "small.tar.gz"
        destination.write_bytes(b"x")
        job = SimpleNamespace(id="abc123", channel=2)
        asyncio.run(self.downloads.announce(job, destination, {"bytes": 1024, "challenges": 1}))
        self.assertEqual(sent["file"].filename, "small.tar.gz")
        sent["file"].fp.close()
        self.assertIsNone(sent["view"])

    def test_sweep_packages_removes_only_expired_packages(self):
        packages = self.root / "runtime" / "packages"
        packages.mkdir(parents=True)
        old = packages / "old.tar.gz"
        fresh = packages / "fresh.tar.gz"
        kept = packages / "keep.zip"
        for path in (old, fresh, kept):
            path.write_bytes(b"x")
        now = int(time.time())
        os.utime(old, (now - 200 * 3600, now - 200 * 3600))
        os.utime(fresh, (now - 2 * 3600, now - 2 * 3600))
        removed = sweep_packages(packages, ttl_hours=168, now=now)
        self.assertEqual(removed, ["old.tar.gz"])
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(kept.exists())
        self.assertEqual(sweep_packages(self.root / "missing"), [])

    def test_sweep_uses_the_configured_retention_window(self):
        packages = self.root / "runtime" / "packages"
        packages.mkdir(parents=True)
        stale = packages / "stale.tar.gz"
        stale.write_bytes(b"x")
        now = int(time.time())
        os.utime(stale, (now - 5 * 3600, now - 5 * 3600))
        self.bot.settings.package_ttl_hours = 4
        self.assertEqual(self.downloads.sweep(), ["stale.tar.gz"])
        self.assertFalse(stale.exists())


class DownloadFormTests(unittest.TestCase):
    def build(self):
        entries = {
            ("10-test", "Web", "A"): SimpleNamespace(identifier="a"),
            ("10-test", "Pwn", "B"): SimpleNamespace(identifier="b"),
            ("11-other", "Web", "C"): SimpleNamespace(identifier="c"),
        }
        bot = SimpleNamespace(
            publisher=SimpleNamespace(current="10-test"),
            report_error=AsyncMock(),
            store=SimpleNamespace(channels=lambda guild: {}),
        )
        downloads = SimpleNamespace(bot=bot, enqueue=AsyncMock(return_value="job-1"))
        interaction = SimpleNamespace(user=SimpleNamespace(id=7))
        return DownloadForm(downloads, interaction, entries), downloads

    def edit(self):
        return SimpleNamespace(
            response=SimpleNamespace(edit_message=AsyncMock()), guild=None, user=SimpleNamespace(id=7)
        )

    def test_the_form_starts_on_the_current_competition_and_unfinished_scope(self):
        form, _ = self.build()
        self.assertEqual((form.event, form.scope_value), ("10-test", "unfinished"))
        chosen = next(option for option in form.competition.options if option.default)
        self.assertEqual(chosen.value, "10-test")
        self.assertEqual([option.value for option in form.competition.options], ["11-other", "10-test"])
        self.assertEqual(form.package.label, "Package")
        self.assertEqual([type(child).__name__ for child in form.children], ["Select", "Select", "Button"])

    def test_packaging_enqueues_the_chosen_scope(self):
        form, downloads = self.build()
        form.scope_value = "all"
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        asyncio.run(form.proceed(interaction))
        downloads.enqueue.assert_awaited_once_with(interaction, "10-test", "all", None)
        self.assertIn("Job job-1", interaction.response.send_message.await_args.args[0])

    def test_the_one_challenge_scope_stays_in_the_form(self):
        form, downloads = self.build()
        interaction = self.edit()
        form.scope._values = ["challenge"]
        asyncio.run(form.pick_scope(interaction))
        self.assertIs(interaction.response.edit_message.await_args.kwargs["view"], form)
        self.assertEqual(
            [type(child).__name__ for child in form.children],
            ["Select", "Select", "Select", "Button", "Button"],
        )
        self.assertEqual([option.value for option in form.category.options], ["Pwn", "Web"])
        self.assertEqual(form.category_value, "Pwn")
        self.assertIsNone(form.challenge_value)
        self.assertTrue(form.package.disabled)
        self.assertIn("Pick a category and a challenge", form.content())
        downloads.enqueue.assert_not_awaited()

    def test_a_category_change_refilters_the_challenges(self):
        form, _ = self.build()
        form.scope_value = "challenge"
        form.render()
        form.category._values = ["Web"]
        asyncio.run(form.pick_category(self.edit()))
        self.assertEqual([option.value for option in form.challenge.options], ["A"])
        form.challenge._values = ["A"]
        asyncio.run(form.pick_challenge(self.edit()))
        self.assertEqual(form.challenge_value, "A")
        self.assertFalse(form.package.disabled)

    def test_picking_a_challenge_packages_only_that_challenge(self):
        form, downloads = self.build()
        form.scope_value = "challenge"
        form.category_value = "Pwn"
        form.challenge_value = "B"
        form.render()
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        asyncio.run(form.proceed(interaction))
        downloads.enqueue.assert_awaited_once_with(
            interaction, "10-test", "challenge", ("10-test", "Pwn", "B")
        )

    def test_the_challenge_scope_refuses_an_empty_pick(self):
        form, downloads = self.build()
        form.scope_value = "challenge"
        form.render()
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        asyncio.run(form.proceed(interaction))
        downloads.enqueue.assert_not_awaited()
        self.assertIn("Pick a category and a challenge", interaction.response.send_message.await_args.args[0])

    def test_back_returns_to_the_scope_select(self):
        form, _ = self.build()
        form.scope_value = "challenge"
        form.challenge_value = "B"
        form.render()
        asyncio.run(form.leave_challenge(self.edit()))
        self.assertEqual(form.scope_value, "all")
        self.assertIsNone(form.challenge_value)
        self.assertEqual([type(child).__name__ for child in form.children], ["Select", "Select", "Button"])


if __name__ == "__main__":
    unittest.main()
