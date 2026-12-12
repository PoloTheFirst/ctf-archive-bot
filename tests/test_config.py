import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ctf_archive_bot import migrations
from ctf_archive_bot.config import ConfigError, ensure_database, load
from ctf_archive_bot.state import Store


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write_env(self, text):
        (self.root / ".env").write_text(text)

    def test_new_names_win_and_legacy_names_still_work(self):
        self.write_env(
            "CTF_ARCHIVE_BOT_TOKEN=new\nDISCORD_BOT_TOKEN=old\n"
            "DISCORD_COMPETITION_CHANNEL_ID=123\nCTF_ARCHIVE_BOT_CURRENT_EVENT=4-event\n"
        )
        settings = load(self.root)
        self.assertEqual(settings.bot_credential, "new")
        self.assertEqual(settings.channel_id, 123)
        self.assertEqual(settings.current, "4-event")

    def test_bad_channel_names_the_key(self):
        self.write_env("DISCORD_COMPETITION_CHANNEL_ID=abc\n")
        with self.assertRaisesRegex(ConfigError, "CHANNEL_ID"):
            load(self.root)

    def test_unknown_feature_is_rejected(self):
        self.write_env("CTF_ARCHIVE_BOT_FEATURES=submit,nope\n")
        with self.assertRaisesRegex(ConfigError, "nope"):
            load(self.root)

    def test_database_copy_leaves_the_legacy_file_alone(self):
        from dataclasses import replace

        legacy = self.root / ".runtime"
        legacy.mkdir()
        connection = sqlite3.connect(legacy / "bot.sqlite3")
        connection.execute("CREATE TABLE cards(parent INTEGER, key TEXT)")
        connection.execute("INSERT INTO cards VALUES(1, 'k')")
        connection.commit()
        connection.close()
        from ctf_archive_bot.config import ensure_database

        settings = replace(load(self.root, local=True))
        path = ensure_database(settings)
        self.assertEqual(path.name, "archive.sqlite3")
        check = sqlite3.connect(path)
        self.assertEqual(check.execute("SELECT count(*) FROM cards").fetchone()[0], 1)
        check.close()
        self.assertTrue((legacy / "bot.sqlite3").exists())


class RuntimeStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        previous = {
            key: os.environ.pop(key, None)
            for key in ("CTF_ARCHIVE_BOT_RUNTIME", "CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE")
        }
        self.addCleanup(self.restore, previous)

    @staticmethod
    def restore(previous):
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def write_env(self, text):
        (self.root / ".env").write_text(text)

    def test_runtime_override_is_honoured(self):
        shared = self.root / "shared-state"
        os.environ["CTF_ARCHIVE_BOT_RUNTIME"] = str(shared)
        settings = load(self.root, local=True)
        self.assertEqual(settings.runtime, shared.resolve())
        self.assertEqual(settings.db_path, shared.resolve() / "archive.sqlite3")

    def test_runtime_override_must_be_absolute(self):
        os.environ["CTF_ARCHIVE_BOT_RUNTIME"] = "relative/state"
        with self.assertRaisesRegex(ConfigError, "CTF_ARCHIVE_BOT_RUNTIME must be an absolute path"):
            load(self.root, local=True)

    def test_default_runtime_is_inside_the_checkout(self):
        self.assertEqual(load(self.root, local=True).runtime, self.root.resolve() / ".runtime")

    def test_guard_refuses_a_checkout_without_state(self):
        settings = load(self.root, local=True)
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream), self.assertRaises(SystemExit) as caught:
            ensure_database(settings)
        self.assertEqual(caught.exception.code, 2)
        message = stream.getvalue()
        self.assertIn(f"Refusing to start: {settings.db_path} does not exist.", message)
        self.assertIn("CTF_ARCHIVE_BOT_RUNTIME", message)
        self.assertIn("CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE=1", message)
        self.assertFalse(settings.runtime.exists())

    def test_guard_passes_when_the_database_exists(self):
        settings = load(self.root, local=True)
        settings.runtime.mkdir()
        settings.db_path.touch()
        self.assertEqual(ensure_database(settings), settings.db_path)

    def test_opt_in_creates_fresh_state(self):
        self.write_env("CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE=1\n")
        settings = load(self.root, local=True)
        self.assertTrue(settings.allow_fresh_state)
        self.assertEqual(ensure_database(settings), settings.db_path)
        self.assertTrue(settings.runtime.is_dir())

    def test_guard_fires_before_any_discord_client_is_constructed(self):
        from unittest.mock import patch

        import discord

        from ctf_archive_bot import cli

        (self.root / "pyproject.toml").write_text('[project]\nname = "fixture"\n')
        (self.root / "ctf_archive_bot").mkdir()
        self.write_env(
            "CTF_ARCHIVE_BOT_TOKEN=fixture-token\n"
            "CTF_ARCHIVE_BOT_CHANNEL_ID=123456789012345678\n"
            "CTF_ARCHIVE_BOT_CURRENT_EVENT=4-example\n"
        )
        stream = io.StringIO()
        client = patch.object(
            discord.Client, "__init__", side_effect=AssertionError("Discord client constructed")
        )
        with client, contextlib.redirect_stderr(stream), self.assertRaises(SystemExit) as caught:
            cli.main(["--repo", str(self.root), "run"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("Refusing to start", stream.getvalue())

    def test_reconcile_writes_under_the_resolved_runtime(self):
        from ctf_archive_bot.sync import reconcile

        archive = self.root / "archive"
        archive.mkdir()
        shared = self.root / "shared-state"
        reconcile(self.root, archive, runtime=shared)
        self.assertTrue((shared / "catalog.json").is_file())
        self.assertFalse((self.root / ".runtime").exists())

    def test_reconcile_resolves_the_override_without_a_runtime_argument(self):
        from ctf_archive_bot.sync import reconcile

        archive = self.root / "archive"
        archive.mkdir()
        shared = self.root / "shared-state"
        os.environ["CTF_ARCHIVE_BOT_RUNTIME"] = str(shared)
        reconcile(self.root, archive)
        self.assertTrue((shared / "catalog.json").is_file())
        self.assertFalse((self.root / ".runtime").exists())


class MigrationTests(unittest.TestCase):
    def test_fresh_database_reaches_latest_schema(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        self.assertEqual(store.schema, migrations.SCHEMA_VERSION)
        tables = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue(
            {
                "cards",
                "submissions",
                "writeups",
                "writeup_files",
                "audit",
                "pull_presets",
                "event_alarms",
                "archive_jobs",
            }
            <= tables
        )

    def test_legacy_database_keeps_rows_and_migrates(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "legacy.sqlite"
        legacy = sqlite3.connect(path)
        legacy.executescript("""
            CREATE TABLE channels (guild INTEGER, event TEXT, channel INTEGER NOT NULL,
                PRIMARY KEY(guild, event), UNIQUE(guild, channel));
            CREATE TABLE cards (parent INTEGER, key TEXT, message INTEGER, signature TEXT DEFAULT '',
                status TEXT DEFAULT 'unfinished', applied TEXT DEFAULT '', PRIMARY KEY(parent, key));
            INSERT INTO cards(parent, key, message, status, applied) VALUES(21, 'abc', 23, 'solved', 'solved');
        """)
        legacy.commit()
        legacy.close()
        store = Store(path)
        self.addCleanup(store.db.close)
        self.assertEqual(store.schema, migrations.SCHEMA_VERSION)
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], migrations.SCHEMA_VERSION)
        self.assertEqual(store.card(21, "abc").status, "solved")
        self.assertEqual(store.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_future_schema_is_refused(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "future.sqlite"
        connection = sqlite3.connect(path)
        connection.execute(f"PRAGMA user_version={migrations.SCHEMA_VERSION + 5}")
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(ValueError, "newer than this build"):
            Store(path)


if __name__ == "__main__":
    unittest.main()
