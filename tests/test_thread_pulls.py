import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from fastapi.testclient import TestClient

from ctf_archive_bot.api import create_app
from ctf_archive_bot.archive import Challenge
from ctf_archive_bot.discord_sync import Publisher, title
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

    def test_channels_are_thread_capable_and_ordered(self):
        body = self.client.get(self.url("1/channels"), headers=self.auth).json()
        self.assertEqual([row["id"] for row in body["channels"]], ["13", "12", "11"])
        self.assertEqual(set(body["channels"][0]), {"id", "name", "type", "parent_id",
                                                    "parent_name", "position"})
        self.assertEqual(body["channels"][0]["parent_id"], None)
        self.assertEqual((body["channels"][2]["parent_id"], body["channels"][2]["parent_name"]),
                         ("3", "Events"))
        missing = self.client.get(self.url("9/channels"), headers=self.auth)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "guild_not_found"))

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
        intent = self.client.get(self.url("1/members"), headers=self.auth)
        self.assertEqual((intent.status_code, intent.json()["error"]),
                         (503, "guild_members_intent_missing"))
        self.assertIn("GUILD_MEMBERS", intent.json()["detail"])

        self.roster = self.roster[:1]
        self.guild.fetch_members = lambda limit=None: self.stream()
        incomplete = self.client.get(self.url("1/members?refresh=true"), headers=self.auth)
        self.assertEqual((incomplete.status_code, incomplete.json()["error"]),
                         (503, "guild_members_incomplete"))

        async def broken(limit=None):
            raise discord.HTTPException(response(502, "Bad Gateway"), "boom")
            yield

        self.guild.member_count = 0
        self.guild.fetch_members = broken
        unavailable = self.client.get(self.url("1/members?refresh=true"), headers=self.auth)
        self.assertEqual((unavailable.status_code, unavailable.json()["error"]),
                         (503, "guild_members_unavailable"))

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
