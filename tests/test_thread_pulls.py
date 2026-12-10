import base64
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from fastapi.testclient import TestClient

from ctf_archive_bot.api import _ChallengeBodyLimit, create_app
from ctf_archive_bot.archive import Challenge, Handout, challenge_id
from ctf_archive_bot.contracts import (MAX_CHALLENGE_BODY_BYTES, ChallengeAttachment)
from ctf_archive_bot.discord_sync import (Publisher, card_payload, create_public_thread,
                                    title)
from ctf_archive_bot.state import Store


def member(ident, name, display=None, bot=False, roles=()):
    return SimpleNamespace(id=ident, name=name, display_name=display or name, bot=bot,
                           roles=[SimpleNamespace(name=role) for role in roles],
                           display_avatar=SimpleNamespace(url=f"https://cdn.example/{ident}.png"))


def response(status, reason="error"):
    return SimpleNamespace(status=status, reason=reason)


def http_error(status, code=0, message="boom"):
    return discord.HTTPException(response(status), {"code": code, "message": message})


class ThreadPullApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        database = self.root / "state.sqlite3"
        self.store = Store(str(database))
        self.store.db.close()
        self.store.db = sqlite3.connect(str(database), timeout=30, check_same_thread=False)
        self.store.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.store.db.close)
        self.roster = [member(101, "alice", "Alice", roles=("@everyone", "moderator")),
                       member(102, "bob", "Bob"),
                       member(103, "carol", "Carol"),
                       member(104, "robot", "Robot", bot=True)]
        category = SimpleNamespace(id=3, name="Events", type="category", category_id=None,
                                   category=None, position=1)
        self.guild = SimpleNamespace(
            id=1, name="Archive", icon=None, member_count=3, categories=[category],
            channels=[SimpleNamespace(id=11, name="general", type="text", category_id=3,
                                      category=category, position=2),
                      SimpleNamespace(id=12, name="forum", type="forum", category_id=3,
                                      category=category, position=1),
                      SimpleNamespace(id=13, name="news", type="news", category_id=None,
                                      category=None, position=9),
                      SimpleNamespace(id=14, name="voice", type="voice", category_id=None,
                                      category=None, position=4),
                      category],
            fetch_members=lambda limit=None: self.stream())
        self.guild.me = fake_bot_member()
        for channel in self.guild.channels:
            if getattr(channel, "type", "") in {"text", "news", "announcement"}:
                channel.permissions_for = lambda member: bot_permissions()
        self.settings = SimpleNamespace(control_credential="secret", runtime=self.root,
                                        archive=self.root / "archive", broadcast_channels=())
        self.bot = SimpleNamespace(settings=self.settings, store=self.store, guilds=[self.guild],
                                   pulls=SimpleNamespace(), publisher=SimpleNamespace(current="4-example"),
                                   online=True)
        self.client = TestClient(create_app(self.bot))
        self.addCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer secret"}

    def stream(self):
        async def generate():
            for item in self.roster:
                yield item
        return generate()

    def url(self, suffix):
        return f"/api/v1/guilds/{suffix}"

    def test_guilds_are_listed_by_name(self):
        body = self.client.get("/api/v1/guilds", headers=self.auth).json()
        self.assertEqual(body, {"guilds": [{"id": "1", "name": "Archive", "icon_url": None}]})
        self.bot.guilds = []
        unavailable = self.client.get("/api/v1/guilds", headers=self.auth)
        self.assertEqual((unavailable.status_code, unavailable.json()["error"]),
                         (503, "guild_unavailable"))

    def test_channels_are_starter_eligible_and_ordered(self):
        body = self.client.get(self.url("1/channels"), headers=self.auth).json()
        self.assertEqual([row["id"] for row in body["channels"]], ["13", "11"])
        self.assertEqual(set(body["channels"][0]), {"id", "name", "type", "category_id",
                                                    "category_name", "parent_id", "parent_name",
                                                    "position"})
        self.assertEqual(body["channels"][0]["category_id"], None)
        self.assertEqual((body["channels"][1]["category_id"], body["channels"][1]["category_name"]),
                         ("3", "Events"))
        self.assertEqual((body["channels"][1]["parent_id"], body["channels"][1]["parent_name"]),
                         ("3", "Events"))
        self.assertEqual(body["file_limit"], 10 * 1024 * 1024)
        missing = self.client.get(self.url("9/channels"), headers=self.auth)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "guild_not_found"))

    def test_channels_require_the_bot_to_post(self):
        self.guild.channels[0].permissions_for = lambda member: bot_permissions(
            send_messages=False)
        body = self.client.get(self.url("1/channels"), headers=self.auth).json()
        self.assertEqual([row["id"] for row in body["channels"]], ["13"])

    def test_channels_fail_closed_without_a_resolvable_bot_member(self):
        self.guild.me = None
        body = self.client.get(self.url("1/channels"), headers=self.auth).json()
        self.assertEqual(body["channels"], [])
        self.guild.me = fake_bot_member()
        del self.guild.channels[0].permissions_for
        body = self.client.get(self.url("1/channels"), headers=self.auth).json()
        self.assertEqual([row["id"] for row in body["channels"]], ["13"])

    def test_members_are_complete_and_cache_until_refreshed(self):
        body = self.client.get(self.url("1/members"), headers=self.auth).json()
        self.assertEqual([row["id"] for row in body["members"]], ["101", "102", "103"])
        self.assertEqual(body["members"][0]["roles"], ["moderator"])
        self.assertEqual(set(body["members"][0]), {"id", "username", "display_name",
                                                   "avatar_url", "roles"})
        self.roster = []
        self.guild.member_count = 0
        cached = self.client.get(self.url("1/members"), headers=self.auth).json()
        self.assertEqual(len(cached["members"]), 3)
        refreshed = self.client.get(self.url("1/members?refresh=true"), headers=self.auth).json()
        self.assertEqual(refreshed["members"], [])

    def test_members_report_intent_and_completeness_errors(self):
        async def denied(limit=None):
            raise discord.Forbidden(response(403, "Forbidden"), "missing access")
            yield

        self.guild.fetch_members = denied
        forbidden = self.client.get(self.url("1/members"), headers=self.auth)
        self.assertEqual((forbidden.status_code, forbidden.json()["error"]),
                         (503, "guild_members_forbidden"))

        async def no_intent(limit=None):
            raise discord.PrivilegedIntentsRequired(0)
            yield

        self.guild.fetch_members = no_intent
        intent = self.client.get(self.url("1/members"), headers=self.auth)
        self.assertEqual((intent.status_code, intent.json()["error"]),
                         (503, "guild_members_intent_missing"))

        async def partial(limit=None):
            yield member(101, "alice")

        self.guild.fetch_members = partial
        self.guild.member_count = 2
        incomplete = self.client.get(self.url("1/members"), headers=self.auth)
        self.assertEqual((incomplete.status_code, incomplete.json()["error"]),
                         (503, "guild_members_incomplete"))

        async def broken(limit=None):
            raise discord.HTTPException(response(502, "Bad Gateway"), "boom")
            yield

        self.guild.fetch_members = broken
        self.guild.member_count = 1
        unavailable = self.client.get(self.url("1/members"), headers=self.auth)
        self.assertEqual((unavailable.status_code, unavailable.json()["error"]),
                         (503, "guild_members_unavailable"))

    def test_channel_threads_lists_active_threads_for_one_channel(self):
        self.guild.active_threads = AsyncMock(return_value=[
            SimpleNamespace(id=501, name="beta", parent_id=11, archived=False),
            SimpleNamespace(id=500, name="Alpha", parent_id=11, archived=False),
            SimpleNamespace(id=502, name="other", parent_id=12, archived=False)])
        response = self.client.get(self.url("1/channels/11/threads"), headers=self.auth)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([row["id"] for row in body["threads"]], ["500", "501"])
        self.assertEqual(body["threads"][0], {"id": "500", "name": "Alpha", "parent_id": "11",
                                              "archived": False})
        self.assertFalse(body["truncated"])

    def test_channel_threads_merges_active_and_archived_without_duplicates(self):
        shared = SimpleNamespace(id=501, name="beta", parent_id=11, archived=True)
        self.guild.active_threads = AsyncMock(return_value=[
            shared, SimpleNamespace(id=500, name="Alpha", parent_id=11, archived=False)])
        limits = []

        async def archived(limit=100):
            limits.append(limit)
            yield shared
            yield SimpleNamespace(id=502, name="gamma", parent_id=11, archived=True)

        self.guild.channels[0].archived_threads = archived
        response = self.client.get(self.url("1/channels/11/threads?archived=true"),
                                   headers=self.auth)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([row["id"] for row in body["threads"]], ["500", "501", "502"])
        self.assertEqual([row["archived"] for row in body["threads"]], [False, True, True])
        self.assertEqual(limits, [501])

    def test_channel_threads_discloses_truncation(self):
        self.guild.active_threads = AsyncMock(return_value=[
            SimpleNamespace(id=500 + index, name=f"thread {index}", parent_id=11, archived=False)
            for index in range(3)])
        with patch("ctf_archive_bot.api.THREADS_CAP", 2):
            body = self.client.get(self.url("1/channels/11/threads"), headers=self.auth).json()
        self.assertEqual(len(body["threads"]), 2)
        self.assertTrue(body["truncated"])

    def test_channel_threads_rejects_a_voice_channel(self):
        response = self.client.get(self.url("1/channels/14/threads"), headers=self.auth)
        self.assertEqual((response.status_code, response.json()["error"]),
                         (409, "channel_wrong_type"))

    def test_channel_threads_checks_view_and_history_permissions(self):
        self.guild.me = SimpleNamespace(id=99)
        channel = self.guild.channels[0]
        self.guild.active_threads = AsyncMock(return_value=[])
        channel.permissions_for = lambda me: SimpleNamespace(view_channel=False,
                                                             read_message_history=True)
        denied = self.client.get(self.url("1/channels/11/threads"), headers=self.auth)
        self.assertEqual((denied.status_code, denied.json()["error"]),
                         (403, "channel_forbidden"))
        self.guild.active_threads.assert_not_awaited()

        channel.permissions_for = lambda me: SimpleNamespace(view_channel=True,
                                                             read_message_history=False)
        hidden = self.client.get(self.url("1/channels/11/threads?archived=true"),
                                 headers=self.auth)
        self.assertEqual((hidden.status_code, hidden.json()["error"]),
                         (403, "threads_forbidden"))

    def test_channel_threads_reports_discord_permission_and_transport_errors(self):
        self.guild.me = SimpleNamespace(id=99)
        channel = self.guild.channels[0]
        channel.permissions_for = lambda me: SimpleNamespace(view_channel=True,
                                                             read_message_history=True)

        async def forbidden(limit=100):
            raise discord.Forbidden(response(403, "Forbidden"), "missing access")
            yield

        self.guild.active_threads = AsyncMock(return_value=[])
        channel.archived_threads = forbidden
        denied = self.client.get(self.url("1/channels/11/threads?archived=true"),
                                 headers=self.auth)
        self.assertEqual((denied.status_code, denied.json()["error"]),
                         (403, "threads_forbidden"))

        self.guild.active_threads = AsyncMock(side_effect=http_error(500))
        broken = self.client.get(self.url("1/channels/11/threads"), headers=self.auth)
        self.assertEqual((broken.status_code, broken.json()["error"]),
                         (502, "threads_unavailable"))

    def test_members_report_disabled_client_intent(self):
        async def no_intent(limit=None):
            raise discord.ClientException("Intents.members must be enabled to use this.")
            yield

        self.guild.fetch_members = no_intent
        denied = self.client.get(self.url("1/members?refresh=true"), headers=self.auth)
        self.assertEqual((denied.status_code, denied.json()["error"]),
                         (503, "guild_members_intent_missing"))
        self.assertIn("GUILD_MEMBERS", denied.json()["detail"])

    def test_rules_round_trip_and_delete_is_idempotent(self):
        self.assertEqual(self.client.get(self.url("1/thread-pull-rules"), headers=self.auth).json(),
                         {"rules": []})
        saved = self.client.put(self.url("1/thread-pull-rules/11"), headers=self.auth,
                                json={"enabled": True, "include_invoker": False,
                                      "member_ids": [21, 22, 21]})
        self.assertEqual(saved.status_code, 200)
        rule = saved.json()["rule"]
        self.assertEqual((rule["guild_id"], rule["channel_id"], rule["enabled"],
                          rule["include_invoker"], rule["member_ids"]),
                         ("1", "11", True, False, ["21", "22"]))
        self.assertTrue(rule["updated_at"].endswith("+00:00"))
        listed = self.client.get(self.url("1/thread-pull-rules"), headers=self.auth).json()
        self.assertEqual(listed["rules"], [rule])
        for _ in range(2):
            cleared = self.client.delete(self.url("1/thread-pull-rules/11"), headers=self.auth)
            self.assertEqual((cleared.status_code, cleared.json()), (200, {"deleted": True}))
        self.assertEqual(self.client.get(self.url("1/thread-pull-rules"), headers=self.auth).json(),
                         {"rules": []})

    def test_partial_rule_update_keeps_stored_values(self):
        self.client.put(self.url("1/thread-pull-rules/11"), headers=self.auth,
                        json={"enabled": True, "include_invoker": False, "member_ids": [21]})
        partial = self.client.put(self.url("1/thread-pull-rules/11"), headers=self.auth,
                                  json={"enabled": False}).json()["rule"]
        self.assertEqual((partial["enabled"], partial["include_invoker"], partial["member_ids"]),
                         (False, False, ["21"]))
        second = self.client.put(self.url("1/thread-pull-rules/11"), headers=self.auth,
                                 json={"member_ids": [22, 23]}).json()["rule"]
        self.assertEqual((second["enabled"], second["include_invoker"], second["member_ids"]),
                         (False, False, ["22", "23"]))

    def test_rule_validation(self):
        empty = self.client.put(self.url("1/thread-pull-rules/11"), headers=self.auth, json={})
        self.assertEqual((empty.status_code, empty.json()["error"]), (400, "empty_update"))
        for payload in ({"member_ids": [0]}, {"member_ids": ["x"]}):
            invalid = self.client.put(self.url("1/thread-pull-rules/11"), headers=self.auth,
                                      json=payload)
            self.assertEqual((invalid.status_code, invalid.json()["error"]),
                             (422, "invalid_request"))
        unknown = self.client.put(self.url("1/thread-pull-rules/99"), headers=self.auth,
                                  json={"enabled": True})
        self.assertEqual((unknown.status_code, unknown.json()["error"]), (404, "channel_not_found"))
        wrong = self.client.put(self.url("1/thread-pull-rules/14"), headers=self.auth,
                                json={"enabled": True})
        self.assertEqual((wrong.status_code, wrong.json()["error"]), (409, "channel_wrong_type"))
        missing = self.client.put(self.url("9/thread-pull-rules/11"), headers=self.auth,
                                  json={"enabled": True})
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "guild_not_found"))

    def test_rule_changes_are_audited(self):
        self.client.put(self.url("1/thread-pull-rules/11"), headers=self.auth,
                        json={"enabled": True, "member_ids": [21]})
        self.client.delete(self.url("1/thread-pull-rules/11"), headers=self.auth)
        actions = [row[2] for row in self.store.audit_trail("channel:11")]
        self.assertEqual(actions[:2], ["thread_pull.clear", "thread_pull.rule"])

    def test_pulls_are_newest_first_with_string_ids(self):
        self.store.record_thread_pull(1, 11, 9001, 2, 1, [5, 6])
        self.store.record_thread_pull(1, 12, 9002, 0, 0, [])
        body = self.client.get(self.url("1/thread-pulls?limit=20"), headers=self.auth).json()
        self.assertEqual(len(body["pulls"]), 2)
        newest = body["pulls"][0]
        self.assertEqual((newest["guild_id"], newest["channel_id"], newest["thread_id"]),
                         ("1", "12", "9002"))
        older = body["pulls"][1]
        self.assertEqual((older["added_count"], older["skipped_count"], older["failed_members"],
                          older["timestamp"].endswith("+00:00")), (2, 1, ["5", "6"], True))
        missing = self.client.get(self.url("9/thread-pulls"), headers=self.auth)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "guild_not_found"))

    def test_meta_advertises_thread_pulls(self):
        capabilities = self.client.get("/api/v1/meta", headers=self.auth).json()["capabilities"]
        self.assertIn("thread_pulls", capabilities)


def bot_permissions(**overrides):
    values = dict(view_channel=True, send_messages=True, create_public_threads=True,
                  send_messages_in_threads=True)
    values.update(overrides)
    return SimpleNamespace(**values)


def fake_bot_member(ident=42):
    return SimpleNamespace(id=ident)


class FakeStarter:
    """A text channel that records the starter post and hands back a scripted thread."""

    def __init__(self, ident=21, thread=None):
        self.id = ident
        self.name = "starters"
        self.type = "text"
        self.category_id = 3
        self.category = None
        self.position = 3
        self.thread = thread
        self.sent = []
        self.message = None
        self.archived = []

    async def send(self, content=None, **options):
        self.sent.append(options)
        discord.http.handle_message_parameters(content=content, **options)
        message = SimpleNamespace(id=900 + len(self.sent))

        async def create_thread(name):
            message.thread_name = name
            return self.thread

        message.create_thread = create_thread
        self.message = message
        return message

    def archived_threads(self, *, limit=50, before=None, after=None):
        async def rows():
            for item in self.archived:
                yield item
        return rows()


def fake_thread(guild, ident=501, parent=21, name="", archived=False, joined=()):
    thread = SimpleNamespace(id=ident, parent_id=parent, guild=guild, name=name,
                             archived=archived, locked=False, type="public_thread")
    thread.fetch_members = AsyncMock(return_value=[SimpleNamespace(id=item) for item in joined])
    thread.add_user = AsyncMock()
    thread.delivered = []

    async def send(*, file=None, allowed_mentions=None):
        thread.delivered.append({"file": file, "allowed_mentions": allowed_mentions})
        return SimpleNamespace(id=1000 + len(thread.delivered))

    thread.send = AsyncMock(side_effect=send)

    async def edit(**fields):
        thread.archived = fields.get("archived", thread.archived)

    thread.edit = AsyncMock(side_effect=edit)
    return thread


class ChallengeThreadApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        database = self.root / "state.sqlite3"
        self.store = Store(str(database))
        self.store.db.close()
        self.store.db = sqlite3.connect(str(database), timeout=30, check_same_thread=False)
        self.store.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.store.db.close)
        self.roster = [SimpleNamespace(id=101, bot=False), SimpleNamespace(id=102, bot=False),
                       SimpleNamespace(id=104, bot=True)]
        category = SimpleNamespace(id=3, name="Events", type="category", category_id=None,
                                   category=None, position=1)
        self.thread = fake_thread(None)
        self.starter = FakeStarter(thread=self.thread)
        self.guild = SimpleNamespace(
            id=1, name="Archive", icon=None, member_count=3, categories=[category],
            channels=[self.starter,
                      SimpleNamespace(id=11, name="general", type="text", category_id=None,
                                      category=None, position=2),
                      SimpleNamespace(id=12, name="forum", type="forum", category_id=3,
                                      category=category, position=1),
                      SimpleNamespace(id=14, name="voice", type="voice", category_id=None,
                                      category=None, position=4),
                      category],
            active_threads=AsyncMock(return_value=[]),
            get_member=lambda ident: next((item for item in self.roster if item.id == ident), None),
            fetch_member=AsyncMock(side_effect=self.fetch_member))
        self.guild.me = fake_bot_member()
        for channel in self.guild.channels:
            if getattr(channel, "type", "") in {"text", "news", "announcement"}:
                channel.permissions_for = lambda member: bot_permissions()
        self.thread.guild = self.guild
        self.settings = SimpleNamespace(control_credential="secret", runtime=self.root,
                                        archive=self.root / "archive", broadcast_channels=())
        self.bot = SimpleNamespace(settings=self.settings, store=self.store, guilds=[self.guild],
                                   pulls=SimpleNamespace(),
                                   publisher=SimpleNamespace(current="4-example"), online=True)
        self.client = TestClient(create_app(self.bot))
        self.addCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer secret"}

    def fetch_member(self, ident):
        found = next((item for item in self.roster if item.id == ident), None)
        if found is None:
            raise http_error(404, 10007, "Unknown Member")
        return found

    def url(self, suffix):
        return f"/api/v1/guilds/{suffix}"

    def payload(self, **overrides):
        body = {"competition": "4-example", "category": "misc", "challenge_name": "Alpha",
                "readme_markdown": "# Alpha", "attachments": [],
                "skip_if_exists": True}
        body.update(overrides)
        return body

    def uploads(self, names):
        return [{"name": name,
                 "data_b64": base64.b64encode(b"\x89PNG fake " + name.encode()).decode()}
                for name in names]

    def post_starter(self, **overrides):
        return self.client.post(self.url("1/channels/21/challenge-threads"), headers=self.auth,
                                json=self.payload(**overrides))

    def legacy_archive(self):
        key = ("4-example", "misc", "Alpha")
        readme = "# Alpha\n\n![shot](shot.png)\n[notes](notes.txt)\n".encode()
        (self.root / ".runtime" / "challenges").joinpath(*key).mkdir(parents=True)
        (self.root / ".runtime" / "challenges").joinpath(*key, "README.md").write_bytes(readme)
        archive = (self.root / "archive").joinpath(*key)
        archive.mkdir(parents=True)
        payloads = {"shot.png": b"\x89PNG fake shot", "notes.txt": b"plain notes"}
        handouts = []
        for name, data in payloads.items():
            (archive / name).write_bytes(data)
            handouts.append(Handout(name, len(data), hashlib.sha256(data).hexdigest()))
        entry = Challenge(key, hashlib.sha256(readme).hexdigest(), tuple(handouts))
        return entry, readme, payloads

    def test_create_posts_the_legacy_card_and_enrolls_members(self):
        answer = self.post_starter(
            attachments=[{"name": "handout.txt",
                          "data_b64": base64.b64encode(b"hello").decode()}],
            member_ids=["101", "102", "104"])
        self.assertEqual(answer.status_code, 201)
        body = answer.json()
        self.assertEqual((body["status"], body["thread_id"], body["added_count"],
                          body["skipped_count"], body["failed_members"], body["skipped_files"]),
                         ("created", "501", 2, 0, ["104"], []))
        self.assertEqual([call.args[0].id for call in self.thread.add_user.await_args_list],
                         [101, 102])
        self.assertEqual(self.starter.message.thread_name, "misc - Alpha")
        sent = self.starter.sent[0]
        self.assertEqual(sent["embed"].title, "Alpha")
        self.assertEqual([field.name for field in sent["embed"].fields],
                         ["Competition", "Category", "Archived handouts"])
        self.assertEqual([field.value for field in sent["embed"].fields],
                         ["4-example", "misc", "1"])
        self.assertEqual(sent["embed"].footer.text,
                         "ctf-archive/" + challenge_id(("4-example", "misc", "Alpha")))
        self.assertEqual([handle.filename for handle in sent["files"]], ["handouts.json"])
        self.assertEqual([row["file"].filename for row in self.thread.delivered],
                         ["handout.txt"])
        self.assertEqual(self.thread.delivered[0]["allowed_mentions"].to_dict(), {"parse": []})
        event = self.store.recent_thread_pulls(1)[0]
        self.assertEqual((event.channel, event.thread, event.added), (21, 501, 2))

    def test_the_upload_card_matches_the_legacy_card(self):
        entry, readme, payloads = self.legacy_archive()
        legacy_embed, legacy_files = card_payload(entry, self.root, self.root / "archive",
                                                  10 * 1024 * 1024)
        answer = self.post_starter(
            readme_markdown=readme.decode(),
            attachments=[{"name": name,
                          "data_b64": base64.b64encode(data).decode()}
                         for name, data in payloads.items()])
        self.assertEqual(answer.status_code, 201)
        sent = self.starter.sent[0]
        self.assertEqual(sent["embed"].to_dict(), legacy_embed.to_dict())
        self.assertEqual([handle.filename for handle in sent["files"]],
                         [handle.filename for handle in legacy_files])
        self.assertEqual([row["file"].filename for row in self.thread.delivered],
                         ["notes.txt"])

    def test_only_linked_media_reaches_the_starter(self):
        answer = self.post_starter(
            readme_markdown="# Alpha\n\n![shot](shot.png)\n[notes](notes.txt)\n",
            attachments=self.uploads(["shot.png", "notes.txt", "src.tar.gz"]))
        self.assertEqual(answer.status_code, 201)
        self.assertEqual([handle.filename for handle in self.starter.sent[0]["files"]],
                         ["handouts.json", "shot.png"])
        self.assertEqual([row["file"].filename for row in self.thread.delivered],
                         ["notes.txt", "src.tar.gz"])

    def test_extra_handouts_beyond_ten_go_to_the_thread(self):
        names = [f"h{index}.png" for index in range(11)]
        readme = "\n".join(f"![{name}]({name})" for name in names)
        answer = self.post_starter(readme_markdown=readme, attachments=self.uploads(names))
        self.assertEqual(answer.status_code, 201)
        self.assertEqual(len(self.starter.sent[0]["files"]), 10)
        self.assertEqual([row["file"].filename for row in self.thread.delivered],
                         ["h9.png", "h10.png"])
        self.assertEqual(answer.json()["skipped_files"], [])

    def test_one_refused_handout_does_not_stop_the_rest(self):
        async def refuse(*, file=None, allowed_mentions=None):
            if file.filename == "a.png":
                raise http_error(500, message="upload refused")
            self.thread.delivered.append({"file": file})
            return SimpleNamespace(id=1)

        self.thread.send = AsyncMock(side_effect=refuse)
        answer = self.post_starter(attachments=self.uploads(["a.png", "b.png"]))
        self.assertEqual(answer.status_code, 201)
        self.assertEqual([row["name"] for row in answer.json()["skipped_files"]], ["a.png"])
        self.assertIn("Discord refused the file", answer.json()["skipped_files"][0]["reason"])
        self.assertEqual([row["file"].filename for row in self.thread.delivered], ["b.png"])

    def test_existing_title_is_posted_again_when_the_skip_is_off(self):
        existing = fake_thread(self.guild, ident=777, parent=21, name="misc - Alpha")
        self.guild.active_threads = AsyncMock(return_value=[existing])
        answer = self.post_starter(skip_if_exists=False)
        self.assertEqual((answer.status_code, answer.json()["status"]), (201, "created"))
        self.assertEqual(len(self.starter.sent), 1)

    def test_omitted_member_ids_use_the_enabled_rule(self):
        self.store.save_thread_pull_rule(1, 21, True, False, [102])
        answer = self.post_starter()
        self.assertEqual(answer.json()["added_count"], 1)
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 102)

    def test_explicit_empty_member_ids_add_nobody(self):
        self.store.save_thread_pull_rule(1, 21, True, False, [102])
        answer = self.post_starter(member_ids=[])
        self.assertEqual((answer.status_code, answer.json()["added_count"]), (201, 0))
        self.thread.fetch_members.assert_not_awaited()

    def test_include_invoker_without_an_identity_adds_nobody(self):
        answer = self.post_starter(include_invoker=True)
        self.assertEqual((answer.status_code, answer.json()["added_count"]), (201, 0))
        self.thread.fetch_members.assert_not_awaited()

    def test_matching_title_skips_without_posting(self):
        existing = fake_thread(self.guild, ident=777, parent=21, name="misc - Alpha")
        self.guild.active_threads = AsyncMock(return_value=[existing])
        answer = self.post_starter()
        self.assertEqual(answer.status_code, 200)
        self.assertEqual((answer.json()["status"], answer.json()["thread_id"]), ("skipped", "777"))
        self.assertEqual(self.starter.sent, [])
        self.assertEqual(self.thread.delivered, [])
        self.thread.fetch_members.assert_not_awaited()

    def test_archived_match_beyond_the_ui_cap_skips(self):
        existing = fake_thread(self.guild, ident=778, parent=21, name="misc - Alpha", archived=True)
        self.starter.archived = [existing]
        answer = self.post_starter()
        self.assertEqual((answer.status_code, answer.json()["status"]), (200, "skipped"))
        self.assertEqual(self.starter.sent, [])

    def test_attachment_over_the_file_limit_is_reported_not_uploaded(self):
        self.guild.filesize_limit = 4
        answer = self.post_starter(attachments=[
            {"name": "big.bin", "data_b64": base64.b64encode(b"hello!").decode()}])
        body = answer.json()
        self.assertEqual(body["status"], "created")
        self.assertEqual(len(body["skipped_files"]), 1)
        self.assertEqual(body["skipped_files"][0]["name"], "big.bin")
        self.assertIn("upload limit", body["skipped_files"][0]["reason"])
        self.assertEqual(self.starter.sent[0]["files"], [])
        self.assertEqual(self.thread.delivered, [])

    def test_truncated_readme_falls_back_to_prompt_markdown(self):
        answer = self.post_starter(readme_markdown="x" * 4000)
        self.assertEqual(answer.status_code, 201)
        self.assertEqual([handle.filename for handle in self.starter.sent[0]["files"]],
                         ["prompt.md"])

    def test_attachment_name_traversal_is_rejected(self):
        answer = self.post_starter(attachments=[{"name": "../escape.txt", "data_b64": ""}])
        self.assertEqual(answer.status_code, 422)

    def test_duplicate_attachment_names_are_rejected(self):
        answer = self.post_starter(attachments=self.uploads(["same.png", "same.png"]))
        self.assertEqual(answer.status_code, 422)

    def test_aggregate_attachment_bytes_are_capped(self):
        with patch("ctf_archive_bot.api.MAX_ATTACHMENT_BYTES", 3):
            answer = self.post_starter(attachments=self.uploads(["a.png", "b.png"]))
        self.assertEqual((answer.status_code, answer.json()["error"]),
                         (413, "attachments_too_large"))
        self.assertEqual(self.starter.sent, [])
        self.assertEqual(self.thread.delivered, [])

    def test_attachment_sizes_are_exact_raw_bytes(self):
        self.assertEqual(ChallengeAttachment(name="a.png", data_b64="aGk=").byte_size, 2)
        self.assertEqual(ChallengeAttachment(name="a.png", data_b64="aGVsbG8=").byte_size, 5)

    def test_readme_over_the_cap_is_rejected(self):
        answer = self.post_starter(readme_markdown="a" * (1024 * 1024 + 1))
        self.assertEqual(answer.status_code, 422)

    def test_channel_without_post_permission_is_refused(self):
        self.starter.permissions_for = lambda member: bot_permissions(create_public_threads=False)
        answer = self.post_starter()
        self.assertEqual((answer.status_code, answer.json()["error"]),
                         (409, "channel_wrong_type"))
        self.assertEqual(self.starter.sent, [])

    def test_channel_without_thread_permission_is_refused(self):
        self.starter.permissions_for = lambda member: bot_permissions(
            send_messages_in_threads=False)
        answer = self.post_starter()
        self.assertEqual((answer.status_code, answer.json()["error"]),
                         (409, "channel_wrong_type"))
        self.assertEqual(self.starter.sent, [])

    def test_a_starter_with_no_uploadable_files_assembles_in_real_discord_py(self):
        self.guild.filesize_limit = 1
        answer = self.post_starter()
        self.assertEqual(answer.status_code, 201)
        options = self.starter.sent[0]
        self.assertEqual(options["files"], [])
        assembled = discord.http.handle_message_parameters(
            content=None, files=options["files"], embed=options["embed"])
        self.assertEqual(assembled.files, [])

    def test_a_missing_bot_member_fails_closed(self):
        self.guild.me = None
        answer = self.post_starter()
        self.assertEqual((answer.status_code, answer.json()["error"]),
                         (409, "channel_wrong_type"))
        self.assertEqual(self.starter.sent, [])

    def test_unknown_channel_and_wrong_type_are_refused(self):
        missing = self.client.post(self.url("1/channels/909/challenge-threads"), headers=self.auth,
                                   json=self.payload())
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "channel_not_found"))
        forum = self.client.post(self.url("1/channels/12/challenge-threads"), headers=self.auth,
                                 json=self.payload())
        self.assertEqual((forum.status_code, forum.json()["error"]), (409, "channel_wrong_type"))

    def test_pull_members_uses_only_the_explicit_ids(self):
        self.store.save_thread_pull_rule(1, 21, True, False, [102])
        self.guild.get_thread = lambda ident: self.thread if ident == 501 else None
        answer = self.client.post(self.url("1/threads/501/members"), headers=self.auth,
                                  json={"member_ids": ["101"]})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.json(), {"thread_id": "501", "added_count": 1, "skipped_count": 0,
                                         "failed_members": []})
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 101)

    def test_pull_members_reports_joined_and_unknown_members(self):
        self.guild.get_thread = lambda ident: self.thread
        self.thread.fetch_members = AsyncMock(return_value=[SimpleNamespace(id=101)])
        answer = self.client.post(self.url("1/threads/501/members"), headers=self.auth,
                                  json={"member_ids": ["101", "999"]})
        self.assertEqual((answer.json()["added_count"], answer.json()["skipped_count"],
                          answer.json()["failed_members"]), (0, 1, ["999"]))

    def test_pull_members_restores_an_archived_thread(self):
        self.guild.get_thread = lambda ident: self.thread
        self.thread.archived = True
        answer = self.client.post(self.url("1/threads/501/members"), headers=self.auth,
                                  json={"member_ids": ["101"]})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual([call.kwargs["archived"] for call in self.thread.edit.await_args_list],
                         [False, True])

    def test_pull_members_keeps_telemetry_when_the_restore_fails(self):
        self.guild.get_thread = lambda ident: self.thread
        self.thread.archived = True

        async def edit(**fields):
            if fields.get("archived") is True:
                raise http_error(500, message="cannot archive")
            self.thread.archived = False

        self.thread.edit = AsyncMock(side_effect=edit)
        answer = self.client.post(self.url("1/threads/501/members"), headers=self.auth,
                                  json={"member_ids": ["101"]})
        self.assertEqual((answer.status_code, answer.json()["added_count"]), (200, 1))
        event = self.store.recent_thread_pulls(1)[0]
        self.assertEqual((event.thread, event.added), (501, 1))

    def test_pull_members_refuses_an_unknown_thread(self):
        answer = self.client.post(self.url("1/threads/909/members"), headers=self.auth,
                                  json={"member_ids": ["101"]})
        self.assertEqual((answer.status_code, answer.json()["error"]), (404, "thread_not_found"))

    def test_pull_members_refuses_an_unparseable_thread_id(self):
        answer = self.client.post(self.url("1/threads/thread-501/members"), headers=self.auth,
                                  json={"member_ids": ["101"]})
        self.assertEqual((answer.status_code, answer.json()["error"]), (404, "thread_not_found"))

    def test_pull_members_maps_an_unreadable_thread_to_bad_gateway(self):
        self.guild.fetch_channel = AsyncMock(side_effect=discord.InvalidData("type 20"))
        answer = self.client.post(self.url("1/threads/501/members"), headers=self.auth,
                                  json={"member_ids": ["101"]})
        self.assertEqual((answer.status_code, answer.json()["error"]),
                         (502, "threads_unavailable"))

    def test_pull_members_refuses_a_thread_of_another_guild(self):
        self.guild.get_thread = lambda ident: fake_thread(SimpleNamespace(id=2), ident=ident,
                                                          parent=21)
        answer = self.client.post(self.url("1/threads/501/members"), headers=self.auth,
                                  json={"member_ids": ["101"]})
        self.assertEqual((answer.status_code, answer.json()["error"]), (404, "thread_not_found"))

    def test_pull_members_requires_positive_ids(self):
        answer = self.client.post(self.url("1/threads/501/members"), headers=self.auth,
                                  json={"member_ids": ["0"]})
        self.assertEqual(answer.status_code, 422)


class ChallengeBodyLimitTests(unittest.TestCase):
    path = "/api/v1/guilds/1/channels/21/challenge-threads"

    def run_limiter(self, headers, method="POST", path=None, chunks=()):
        import asyncio
        seen, replayed = [], []

        async def inner(scope, receive, send):
            seen.append(scope)
            replayed.append(await receive())

        async def send(message):
            seen.append(message)

        queue = list(chunks)

        async def receive():
            body = queue.pop(0) if queue else b""
            return {"type": "http.request", "body": body, "more_body": bool(queue)}

        asyncio.run(_ChallengeBodyLimit(inner)({"type": "http", "method": method,
                                                "path": path or self.path,
                                                "headers": headers}, receive, send))
        return seen, replayed

    def test_oversized_body_is_refused_before_reading(self):
        seen, replayed = self.run_limiter(
            [(b"content-length", str(MAX_CHALLENGE_BODY_BYTES + 1).encode())])
        self.assertEqual(seen[0]["status"], 413)
        self.assertEqual(len(seen), 2)
        self.assertEqual(replayed, [])

    def test_missing_length_is_refused(self):
        seen, _ = self.run_limiter([])
        self.assertEqual(seen[0]["status"], 411)

    def test_negative_length_is_refused(self):
        seen, replayed = self.run_limiter([(b"content-length", b"-5")])
        self.assertEqual(seen[0]["status"], 400)
        self.assertEqual(replayed, [])

    def test_untruthful_length_is_refused(self):
        seen, _ = self.run_limiter([(b"content-length", b"2")], chunks=[b"{}", b"extra"])
        self.assertEqual(seen[0]["status"], 400)

    def test_actual_bytes_over_the_cap_are_refused(self):
        seen, _ = self.run_limiter([(b"content-length", b"2")],
                                   chunks=[b"{", b"x" * MAX_CHALLENGE_BODY_BYTES])
        self.assertEqual(seen[0]["status"], 413)

    def test_the_alias_route_is_guarded(self):
        seen, _ = self.run_limiter([], path=self.path + "/")
        self.assertEqual(seen[0]["status"], 411)

    def test_the_app_installs_the_limiter(self):
        app = create_app(SimpleNamespace(settings=SimpleNamespace(control_credential="secret")))
        client = TestClient(app)
        self.addCleanup(client.close)
        answer = client.post(self.path, content=b"{}", headers={
            "Authorization": "Bearer secret",
            "content-length": str(MAX_CHALLENGE_BODY_BYTES + 1)})
        self.assertEqual((answer.status_code, answer.json()["error"]),
                         (413, "request_too_large"))

    def test_small_body_and_other_routes_pass_through(self):
        seen, replayed = self.run_limiter([(b"content-length", b"2")], chunks=[b"{}"])
        self.assertEqual(len(seen), 1)
        self.assertNotIn("status", seen[0])
        self.assertEqual(replayed[0]["body"], b"{}")
        other, _ = self.run_limiter([], path="/api/v1/meta")
        self.assertEqual(len(other), 1)

class PublisherAutoPullTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "state.sqlite")
        self.addCleanup(self.store.db.close)
        self.client = MagicMock(user=SimpleNamespace(id=42))
        self.client.fetch_channel = AsyncMock(return_value=None)
        self.p = Publisher(self.client, self.store, self.root, self.root / "archive", "4-current")
        self.entry = Challenge(("4-current", "misc", "example"), hashlib.sha256(b"").hexdigest(), ())
        self.p.archive.joinpath(*self.entry.key).mkdir(parents=True)
        self.guild = MagicMock(id=22, filesize_limit=1024)
        self.parent = MagicMock(spec=discord.TextChannel)
        self.parent.id, self.parent.guild = 21, self.guild
        self.thread = MagicMock(spec=discord.Thread)
        self.thread.id, self.thread.parent_id, self.thread.guild = 23, 21, self.guild
        self.thread.name = title(self.entry, "unfinished")
        self.thread.archived = self.thread.locked = False
        self.msg = MagicMock(id=23)
        self.parent.send = AsyncMock(return_value=self.msg)
        self.members = {77: SimpleNamespace(id=77, bot=False), 88: SimpleNamespace(id=88, bot=False)}

    def rule(self, member_ids, include_invoker=True, enabled=True):
        self.store.save_thread_pull_rule(22, 21, enabled, include_invoker, member_ids)

    def wire(self, joined=()):
        self.thread.fetch_members = AsyncMock(return_value=[SimpleNamespace(id=item) for item in joined])
        self.guild.get_member = lambda ident: self.members.get(ident)
        self.guild.fetch_member = AsyncMock(side_effect=lambda ident: self.members[ident])
        self.thread.add_user = AsyncMock()

    def create_via_message(self):
        self.client.fetch_channel.side_effect = [
            discord.NotFound(response(404, "Not Found"), "not found"), self.thread]
        self.parent.fetch_message.return_value = self.msg
        self.msg.create_thread = AsyncMock(return_value=self.thread)

    async def test_pull_adds_selected_members_and_invoker(self):
        self.rule([77])
        self.wire()
        self.create_via_message()
        self.assertEqual(await self.p.publish(self.parent, self.entry, invoker=88), "posted")
        self.assertEqual([call.args[0].id for call in self.thread.add_user.await_args_list], [77, 88])
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.channel, event.thread, event.added, event.skipped, event.failed),
                         (21, 23, 2, 0, "[]"))

    async def test_pull_skips_members_already_in_the_thread(self):
        self.rule([77])
        self.wire(joined=[77])
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 88)
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, event.skipped), (1, 1))

    async def test_disabled_rule_does_not_touch_the_roster(self):
        self.rule([77], enabled=False)
        self.wire()
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.thread.fetch_members.assert_not_awaited()
        self.assertEqual(self.store.recent_thread_pulls(22), [])

    async def test_member_failure_keeps_the_thread(self):
        self.rule([77, 78])
        self.wire()
        self.members[78] = SimpleNamespace(id=78, bot=False)

        async def add(member):
            if member.id == 77:
                raise discord.HTTPException(response(500, "Server Error"), "boom")

        self.thread.add_user = AsyncMock(side_effect=add)
        self.create_via_message()
        self.assertEqual(await self.p.publish(self.parent, self.entry, invoker=88), "posted")
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, json.loads(event.failed)), (2, [77]))

    async def test_forum_creation_pulls_the_configured_members(self):
        self.rule([77])
        self.wire()
        forum = MagicMock(spec=discord.ForumChannel)
        forum.id, forum.guild = 21, self.guild
        forum.create_thread.return_value = SimpleNamespace(thread=self.thread)
        self.client.fetch_channel.return_value = self.thread
        await self.p.publish(forum, self.entry, invoker=88)
        self.assertEqual([call.args[0].id for call in self.thread.add_user.await_args_list], [77, 88])

    async def test_empty_rule_pulls_only_the_invoker(self):
        self.rule([])
        self.wire()
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 88)
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, json.loads(event.failed)), (1, []))

    async def test_empty_rule_without_invoker_touches_nothing(self):
        self.rule([], include_invoker=False)
        self.wire()
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.thread.fetch_members.assert_not_awaited()
        self.assertEqual(self.store.recent_thread_pulls(22), [])

    async def test_invoker_can_be_left_out(self):
        self.rule([77], include_invoker=False)
        self.wire()
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.thread.add_user.assert_awaited_once()
        self.assertEqual(self.thread.add_user.await_args.args[0].id, 77)

    async def test_thread_roster_failure_is_recorded_and_keeps_the_thread(self):
        self.rule([77])
        self.wire()

        async def broken():
            raise http_error(500, message="roster unavailable")

        self.thread.fetch_members = AsyncMock(side_effect=broken)
        self.create_via_message()
        self.assertEqual(await self.p.publish(self.parent, self.entry, invoker=88), "posted")
        self.thread.add_user.assert_not_awaited()
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, event.skipped, json.loads(event.failed)), (0, 0, [77, 88]))

    async def test_rate_limit_stops_the_batch_without_a_spike(self):
        self.rule([77, 78, 79], include_invoker=False)
        for ident in (78, 79):
            self.members[ident] = SimpleNamespace(id=ident, bot=False)
        self.wire()

        async def limited(member):
            raise http_error(429, message="rate limited")

        self.thread.add_user = AsyncMock(side_effect=limited)
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.assertEqual(self.thread.add_user.await_count, 1)
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, json.loads(event.failed)), (0, [77, 78, 79]))

    async def test_bot_permission_denial_stops_the_batch(self):
        self.rule([77, 78, 79], include_invoker=False)
        for ident in (78, 79):
            self.members[ident] = SimpleNamespace(id=ident, bot=False)
        self.wire()

        async def denied(member):
            if member.id == 78:
                raise http_error(403, code=50013, message="Missing Permissions")

        self.thread.add_user = AsyncMock(side_effect=denied)
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.assertEqual(self.thread.add_user.await_count, 2)
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, json.loads(event.failed)), (1, [78, 79]))

    async def test_member_missing_access_is_only_that_member(self):
        self.rule([77, 78], include_invoker=False)
        self.members[78] = SimpleNamespace(id=78, bot=False)
        self.wire()

        async def denied(member):
            if member.id == 77:
                raise http_error(403, code=50001, message="Missing Access")

        self.thread.add_user = AsyncMock(side_effect=denied)
        self.create_via_message()
        await self.p.publish(self.parent, self.entry, invoker=88)
        self.assertEqual(self.thread.add_user.await_count, 2)
        event = self.store.recent_thread_pulls(22)[0]
        self.assertEqual((event.added, json.loads(event.failed)), (1, [77]))

    async def test_create_public_thread_uses_the_forum_and_text_branches(self):
        forum = MagicMock(spec=discord.ForumChannel)
        forum.create_thread.return_value = SimpleNamespace(thread=self.thread)
        embed = object()
        files = []
        self.assertIs(await create_public_thread(forum, "sample", embed=embed, files=files),
                      self.thread)
        forum.create_thread.assert_awaited_once_with(name="sample", embed=embed, files=files)

        message = MagicMock()
        message.create_thread = AsyncMock(return_value=self.thread)
        self.assertIs(await create_public_thread(self.parent, "sample", message=message),
                      self.thread)
        message.create_thread.assert_awaited_once_with(name="sample")
        with self.assertRaises(ValueError):
            await create_public_thread(self.parent, "sample")

    async def test_parent_falls_back_when_fetch_channels_meets_an_unknown_type(self):
        tag = "ctf-archive/competition/" + hashlib.sha256(b"5-other").hexdigest()
        found = MagicMock(spec=discord.TextChannel)
        found.id, found.guild, found.topic = 31, self.guild, tag
        self.guild.fetch_channels = AsyncMock(side_effect=discord.InvalidData("type 20"))
        self.guild.channels = [found]
        channel = await self.p.parent(self.parent, "5-other", {})
        self.assertIs(channel, found)
        self.guild.fetch_channels.assert_awaited_once()
        self.assertEqual(self.store.channels(22), {"5-other": 31})
