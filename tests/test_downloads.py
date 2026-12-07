
import asyncio, json, pathlib, tempfile, unittest
from types import SimpleNamespace

from ctf_archive_bot.downloads import Downloads
from ctf_archive_bot.state import Store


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
        job_id = asyncio.run(self.downloads.enqueue(interaction, self.key[0], "all", False))
        asyncio.run(self.downloads.execute(job_id))
        job = self.store.job(job_id)
        self.assertEqual(job.state, "done")
        self.assertEqual((job.progress, job.total), (1, 1))
        artifact = pathlib.Path(job.artifact)
        self.assertTrue(artifact.is_file())
        import tarfile
        with tarfile.open(artifact) as tar:
            manifest = json.loads(tar.extractfile(f"{self.key[0]}/manifest.json").read())
        self.assertEqual([(c["category"], c["name"]) for c in manifest["challenges"]], [("Web", "Example")])
        self.assertEqual(manifest["scope"], "all")


if __name__ == "__main__":
    unittest.main()

