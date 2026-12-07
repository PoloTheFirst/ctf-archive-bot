
import asyncio, hashlib, json, os, pathlib, sqlite3, tempfile, time, unittest
from types import SimpleNamespace

from ctf_archive_bot.downloads import Downloads, sweep_packages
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
        self.assertEqual(job.artifact_sha256, hashlib.sha256(artifact.read_bytes()).hexdigest())
        self.assertEqual(job.artifact_bytes, artifact.stat().st_size)

    def test_the_console_can_request_a_package_end_to_end(self):
        from fastapi.testclient import TestClient
        from ctf_archive_bot.api import create_app
        self.store.db.close()
        self.store.db = sqlite3.connect(str(self.root / "bot.sqlite3"), timeout=30,
                                        check_same_thread=False)
        self.addCleanup(self.store.db.close)
        self.store.bind(1, self.key[0], 2)
        self.bot.guilds = [SimpleNamespace(id=1)]
        self.bot.settings.control_credential = "secret"
        self.bot.downloads = self.downloads
        client = TestClient(create_app(self.bot))
        self.addCleanup(client.close)
        auth = {"Authorization": "Bearer secret"}
        response = client.post("/api/v1/archives",
                               json={"event": self.key[0], "scope": "all"}, headers=auth)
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


if __name__ == "__main__":
    unittest.main()

