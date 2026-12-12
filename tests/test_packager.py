import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ctf_archive_bot.packaging import build_package
from ctf_archive_bot.thread_log import render

EVENT = "10-test-event"
BASE = "10-test-event/web/Example Challenge"


def read_member(tar, name: str) -> bytes:
    stream = tar.extractfile(name)
    if stream is None:
        raise AssertionError(f"missing regular archive member {name!r}")
    with stream:
        return stream.read()


class PackagerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "archive"
        self.destination = self.root / "out" / "event.tar.gz"
        self.key = (EVENT, "Web", "Example Challenge")
        self.folder = self.archive.joinpath(*self.key)
        self.folder.mkdir(parents=True)
        (self.folder / "README.md").write_text("# Example\n\nSolve it.\n", encoding="utf-8")
        (self.folder / "handout.txt").write_bytes(b"handout-bytes")
        nested = self.folder / "files" / "sub"
        nested.mkdir(parents=True)
        (nested / "data.bin").write_bytes(b"\x00\x01\x02")
        (self.folder / "files" / "README.md").write_text("nested readme\n", encoding="utf-8")
        self.generated = "2026-01-02T03:04:05Z"

    def build(self, **overrides):
        options: dict[str, Any] = {
            "event": EVENT,
            "scope": "all",
            "entries": [(self.key, "solved")],
            "thread_logs": {},
            "include_thread_log": True,
            "generated_at": self.generated,
        }
        options.update(overrides)
        return build_package(self.archive, self.destination, **options)

    def members(self):
        with tarfile.open(self.destination, "r:gz") as tar:
            return tar.getmembers()

    def test_rebuild_is_byte_identical(self):
        first = self.build()
        first_bytes = self.destination.read_bytes()
        second = self.build()
        second_bytes = self.destination.read_bytes()

        self.assertEqual(first_bytes, second_bytes)
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(first["sha256"], hashlib.sha256(first_bytes).hexdigest())
        self.assertEqual(first["bytes"], len(first_bytes))
        self.assertEqual(first["path"], str(self.destination))
        self.assertEqual(first_bytes[4:8], b"\x00\x00\x00\x00")

    def test_tar_layout_metadata_and_attachment_paths(self):
        result = self.build(thread_logs={self.key: "# Example Thread\n\nhello\n"})
        members = self.members()
        names = [member.name for member in members]

        self.assertEqual(names, sorted(names))
        self.assertEqual(len(names), len(set(names)))
        expected_directories = {
            "10-test-event",
            "10-test-event/web",
            BASE,
            BASE + "/attachments",
            BASE + "/attachments/files",
            BASE + "/attachments/files/sub",
        }
        self.assertEqual({member.name for member in members if member.isdir()}, expected_directories)

        for member in members:
            self.assertFalse(member.issym())
            self.assertFalse(member.islnk())
            self.assertEqual(member.mtime, 0)
            self.assertEqual(member.uid, 0)
            self.assertEqual(member.gid, 0)
            self.assertEqual(member.uname, "")
            self.assertEqual(member.gname, "")
            self.assertEqual(member.linkname, "")
            self.assertEqual(member.mode, 0o755 if member.isdir() else 0o644)
            self.assertTrue(member.name == "10-test-event" or member.name.startswith("10-test-event/"))
            self.assertNotIn("\\", member.name)
            self.assertFalse(any(part in ("", ".", "..") for part in member.name.split("/")))

        self.assertIn(BASE + "/attachments/files/sub/data.bin", names)
        self.assertIn(BASE + "/attachments/files/README.md", names)
        self.assertIn(BASE + "/README.md", names)
        self.assertEqual(result["files"], 5)

    def test_manifest_hashes_match_tar_bytes_and_truncated_log_is_recorded(self):
        messages = [
            SimpleNamespace(
                created_at=datetime(2026, 1, 2, 3, 4, second, tzinfo=UTC),
                author=SimpleNamespace(display_name="Alice", id=123456789012345678),
                content=f"message {second} <@123456789012345678>",
                attachments=[],
            )
            for second in range(7)
        ]
        log = render(messages, limit=5, thread_title="Example Thread")
        result = self.build(
            entries=[(self.key, "solved"), (("other-event", "Web", "Ignored"), "solved")],
            thread_logs={self.key: log},
        )
        manifest = result["manifest"]

        self.assertEqual(manifest["schema"], "ctf-archive-bot/manifest@1")
        self.assertEqual(manifest["generated_at"], self.generated)
        self.assertEqual(manifest["event"], EVENT)
        self.assertEqual(manifest["event_slug"], "10-test-event")
        self.assertEqual(manifest["scope"], "all")
        self.assertIs(manifest["include_thread_log"], True)
        self.assertEqual(manifest["threads_captured"], 1)
        self.assertEqual(len(manifest["challenges"]), 1)

        challenge = manifest["challenges"][0]
        self.assertEqual(challenge["category"], "Web")
        self.assertEqual(challenge["name"], "Example Challenge")
        self.assertEqual(challenge["dir"], "web/Example Challenge")
        self.assertEqual(challenge["status"], "solved")
        self.assertEqual(challenge["thread"]["log"], "thread_log.md")
        self.assertEqual(challenge["thread"]["title"], "Example Thread")
        self.assertRegex(challenge["thread"]["id"], r"^[0-9a-f]{64}$")

        expected_paths = {
            "README.md",
            "thread_log.md",
            "attachments/files/README.md",
            "attachments/files/sub/data.bin",
            "attachments/handout.txt",
        }
        self.assertEqual({row["path"] for row in challenge["files"]}, expected_paths)
        self.assertEqual(result["files"], len(expected_paths))

        with tarfile.open(self.destination, "r:gz") as tar:
            stored_manifest = json.loads(read_member(tar, "10-test-event/manifest.json"))
            self.assertEqual(stored_manifest, manifest)
            thread_log = read_member(tar, "10-test-event/" + challenge["dir"] + "/thread_log.md").decode(
                "utf-8"
            )
            self.assertIn("Showing 5 of 7 messages", thread_log)
            self.assertIn("truncated: yes", thread_log)
            for row in challenge["files"]:
                member = tar.extractfile("10-test-event/" + challenge["dir"] + "/" + row["path"])
                assert member is not None
                data = member.read()
                self.assertEqual(len(data), row["bytes"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), row["sha256"])

    def test_include_thread_log_false_omits_log(self):
        result = self.build(thread_logs={self.key: "# Log\n\nbody\n"}, include_thread_log=False)
        names = [member.name for member in self.members()]

        self.assertNotIn(BASE + "/thread_log.md", names)
        self.assertEqual(result["manifest"]["threads_captured"], 0)
        self.assertIsNone(result["manifest"]["challenges"][0]["thread"]["log"])
        self.assertEqual(result["files"], 4)

    def test_missing_readme_uses_one_line_placeholder(self):
        (self.folder / "README.md").unlink()
        result = self.build()
        placeholder = b"No README.md was archived for this challenge.\n"

        with tarfile.open(self.destination, "r:gz") as tar:
            stored = read_member(tar, BASE + "/README.md")
        self.assertEqual(stored, placeholder)
        self.assertEqual(stored.count(b"\n"), 1)
        readme_row = next(
            row for row in result["manifest"]["challenges"][0]["files"] if row["path"] == "README.md"
        )
        self.assertEqual(readme_row["bytes"], len(placeholder))
        self.assertEqual(readme_row["sha256"], hashlib.sha256(placeholder).hexdigest())

    def test_traversal_names_are_sanitised_and_category_dirs_are_unique(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        archive = root / "archive"
        destination = root / "out.tar.gz"
        event = "10/event"
        keys = [
            (event, "Web", "../../etc/passwd"),
            (event, "Web", "../escape"),
            (event, "web", "Same"),
            (event, "Web/Split", "Same"),
            (event, "..", "dotdot"),
        ]
        for key in keys:
            folder = archive.joinpath(*key)
            folder.mkdir(parents=True)
            (folder / "README.md").write_text("x\n", encoding="utf-8")

        result = build_package(
            archive,
            destination,
            event=event,
            scope="all",
            entries=[(key, "solved") for key in keys],
            thread_logs={},
            include_thread_log=True,
            generated_at=self.generated,
        )
        manifest = result["manifest"]
        self.assertEqual(manifest["event_slug"], "10-event")

        challenges = manifest["challenges"]
        self.assertEqual(
            {(item["category"], item["name"]) for item in challenges},
            {(key[1], key[2]) for key in keys},
        )
        dirs = [item["dir"] for item in challenges]
        self.assertEqual(len(dirs), len(set(dirs)))

        with tarfile.open(destination, "r:gz") as tar:
            names = [member.name for member in tar.getmembers()]
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertTrue(name == "10-event" or name.startswith("10-event/"))
            self.assertNotIn("\\", name)
            self.assertFalse(any(part in ("", ".", "..") for part in name.split("/")))

        self.assertIn("10-event/web", names)
        self.assertIn("10-event/web_2", names)
        for challenge in challenges:
            self.assertIn("10-event/" + challenge["dir"], names)
            category_dir, challenge_dir = challenge["dir"].split("/")
            self.assertNotIn("/", category_dir)
            self.assertNotIn("/", challenge_dir)
            self.assertNotIn(challenge_dir, (".", ".."))

    def test_unknown_status_is_rejected_before_creating_output(self):
        with self.assertRaises(ValueError):
            self.build(entries=[(self.key, "archived")])
        self.assertFalse(self.destination.exists())

    def test_attachments_bundle_is_expanded_and_unsafe_members_skipped(self):
        bundle = self.folder / "attachments.tar.gz"
        with tarfile.open(bundle, "w:gz") as tar:
            payload = b"handout-bytes"
            member = tarfile.TarInfo("handout.bin")
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))
            evil = tarfile.TarInfo("../evil.txt")
            evil.size = 2
            tar.addfile(evil, io.BytesIO(b"no"))

        self.build(include_thread_log=False)
        names = [member.name for member in self.members()]

        self.assertIn(BASE + "/attachments/handout.bin", names)
        self.assertFalse(any("evil" in name for name in names))
        self.assertFalse(any(name.endswith("attachments/attachments.tar.gz") for name in names))
