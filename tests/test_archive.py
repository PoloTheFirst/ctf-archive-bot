import fcntl
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ctf_archive_bot.archive import competition_order, decode, encode
from ctf_archive_bot.sync import reconcile


def git(directory, *args):
    return subprocess.check_output(["git", "-C", directory, *args], text=True, stderr=subprocess.PIPE).strip()  # noqa: S603, S607  # The subprocess runs fixed Git commands with separate arguments.


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.archive = self.root / "source"
        self.folder = self.archive / "10-new" / "misc" / "Same"
        self.folder.mkdir(parents=True)
        (self.folder / "README.md").write_bytes(b"Private challenge prompt\r\n")
        (self.folder / "handout.zip").write_bytes(b"sample")
        (self.folder / "solution.py").write_text("personal notes")
        (self.folder / "linked.png").symlink_to(self.folder / "solution.py")
        (self.archive / "2-old" / "misc" / "Same").mkdir(parents=True)
        (self.archive / "2-old/misc/Same/README.md").touch()

    def test_roundtrip_changes_and_privacy(self):
        first = reconcile(self.repo, self.archive)
        self.assertEqual((first.added, first.changed), (2, 0))
        self.assertEqual(sorted(["2-old", "10-new"], key=competition_order), ["10-new", "2-old"])
        self.assertEqual(decode(encode(first.entries)), first.entries)
        raw = (self.repo / ".runtime/catalog.json").read_bytes()
        for text in (b"Private challenge prompt", b"solution.py", b"linked.png", str(self.root).encode()):
            self.assertNotIn(text, raw)
        mirror = self.repo / ".runtime/challenges/10-new/misc/Same/README.md"
        self.assertEqual(mirror.read_bytes(), (self.folder / "README.md").read_bytes())
        second = reconcile(self.repo, self.archive)
        self.assertEqual((second.added, second.changed), (0, 0))
        (self.folder / "handout.zip").write_bytes(b"update")
        self.assertEqual(reconcile(self.repo, self.archive).changed, 1)
        invalid = json.loads(raw)
        invalid["challenges"][0]["key"][1] = "../outside"
        with self.assertRaises(ValueError):
            decode(json.dumps(invalid))

    def test_manual_refresh_waits_for_finished_crawler_release(self):
        snapshot = reconcile(self.repo, self.archive)
        catalog = self.repo / ".runtime/catalog.json"
        cached = self.repo / ".runtime/challenges/10-new/misc/Same/README.md"
        old_catalog, old_prompt = catalog.read_bytes(), cached.read_bytes()
        fd = os.open(self.archive / "10-new", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            (self.folder / "README.md").write_text("Draft")
            with self.assertRaisesRegex(RuntimeError, "10-new"):
                reconcile(self.repo, self.archive)
            self.assertEqual(cached.read_bytes(), old_prompt)
            self.assertEqual(catalog.read_bytes(), old_catalog)
        finally:
            os.close(fd)
        (self.folder / "README.md").write_text("[Handouts](attachments.tar.gz)")
        (self.folder.parent / "Not ready").mkdir()
        waiting = reconcile(self.repo, self.archive)
        self.assertEqual(waiting.entries, snapshot.entries)
        self.assertEqual(cached.read_bytes(), old_prompt)
        (self.folder / "attachments.tar.gz").write_bytes(b"fixture")
        ready = reconcile(self.repo, self.archive)
        self.assertEqual((ready.changed, ready.added), (1, 0))

    def test_git_roundtrip_with_remote_only_challenge_and_unrelated_staged_file(self):
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        reconcile(self.repo, self.archive)
        (self.repo / "catalog.json").write_bytes((self.repo / ".runtime/catalog.json").read_bytes())
        git(self.repo, "add", "catalog.json")
        git(self.repo, "commit", "-m", "seed")
        remote = self.root / "origin.git"
        git(self.root, "clone", "--bare", str(self.repo), str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        (self.repo / ".runtime/catalog.json").unlink()
        (self.repo / "catalog.json").unlink()
        (self.archive / "2-old/misc/Same/README.md").unlink()
        (self.archive / "2-old/misc/Same").rmdir()
        (self.archive / "12-next/misc/New").mkdir(parents=True)
        (self.archive / "12-next/misc/New/README.md").touch()
        (self.repo / "draft.txt").write_text("unrelated work")
        git(self.repo, "add", "draft.txt")
        before = git(remote, "rev-parse", "main")
        self.assertFalse(reconcile(self.repo, self.archive, "origin").github_changed)
        self.assertEqual(git(remote, "rev-parse", "main"), before)
        first = reconcile(self.repo, self.archive, "origin", publish=True)
        self.assertEqual(
            (len(first.entries), first.device_only, first.from_remote, first.different, first.github_changed),
            (3, 1, 1, 0, True),
        )
        self.assertEqual(git(remote, "ls-tree", "--name-only", "main"), "catalog.json")
        self.assertEqual(decode(git(remote, "show", "main:catalog.json")), first.entries)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "draft.txt")
        self.assertFalse(reconcile(self.repo, self.archive, "origin").github_changed)
