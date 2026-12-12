import base64
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import tarfile
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from fastapi.testclient import TestClient

from ctf_archive_bot.api import TicketBook, create_app
from ctf_archive_bot.migrations import SCHEMA_VERSION
from ctf_archive_bot.state import Store
from ctf_archive_bot.version import API_VERSION, VERSION_CODE, __version__
from ctf_archive_bot.watch import hold_state

SCHEMA = "ctf-archive-bot/challenge-bundle@1"


def signature(body, token="secret"):  # noqa: S107  # Synthetic test value used by the local HTTP fixture.
    return "sha256=" + hmac.new(token.encode(), body, hashlib.sha256).hexdigest()


def bundle(
    description="Solve the challenge",
    content=b"\x00\x01payload\xff",
    sha256=None,
    category="misc",
    name="warmup",
):
    return {
        "schema": SCHEMA,
        "event": "4-example",
        "challenges": [
            {
                "category": category,
                "name": name,
                "description": description,
                "files": [
                    {
                        "name": "handout.bin",
                        "size": len(content),
                        "sha256": sha256 or hashlib.sha256(content).hexdigest(),
                        "content_b64": base64.b64encode(content).decode(),
                    }
                ],
            }
        ],
    }


class ApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        database = self.root / "state.sqlite3"
        self.store = Store(str(database))
        self.store.bind(1, "4-example", 2)
        # TestClient serves requests on its own thread and sqlite3 connections are thread affine,
        # so the store keeps a thread-agnostic connection to the same database.
        self.store.db.close()
        self.store.db = sqlite3.connect(str(database), timeout=30, check_same_thread=False)
        self.store.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.store.db.close)
        self.guild = MagicMock(id=1)
        self.entries = [{"parent": 2, "key": ["4-example", "misc", "warmup"], "identifier": "abc"}]
        self.queue = SimpleNamespace(
            enqueue=AsyncMock(return_value="job123"), audience=AsyncMock(return_value=[SimpleNamespace(id=5)])
        )
        self.pulls = SimpleNamespace(queue=self.queue, resolve=MagicMock(return_value=list(self.entries)))
        self.settings = SimpleNamespace(
            control_credential="secret",
            runtime=self.root,
            archive=self.root / "archive",
            broadcast_channels=(),
        )
        self.bot = SimpleNamespace(
            settings=self.settings,
            store=self.store,
            guilds=[self.guild],
            pulls=self.pulls,
            publisher=SimpleNamespace(current="4-example"),
            online=True,
        )
        self.client = self.build_client()
        self.auth = {"Authorization": "Bearer secret"}

    def build_client(self):
        client = TestClient(create_app(self.bot))
        self.addCleanup(client.close)
        return client

    def add_job(self, job_id, kind="archive", artifact=None, state="done"):
        self.store.create_job(job_id, kind, 1, 2, 0, json.dumps({}))
        self.store.update_job(job_id, state=state, artifact=artifact)
        return job_id

    def post_bundle(self, payload, signature_header="auto"):
        body = json.dumps(payload).encode()
        request_headers = {"Authorization": "Bearer secret", "Content-Type": "application/json"}
        if signature_header == "auto":
            request_headers["X-CTF-Signature"] = signature(body)
        elif signature_header is not None:
            request_headers["X-CTF-Signature"] = signature_header
        return self.client.post("/api/v1/ingest/challenges", content=body, headers=request_headers)

    # --- auth and health -------------------------------------------------
    def test_health_is_open(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "status",
                "online",
                "schema",
                "thread_log",
                "queued_pulls",
                "api_version",
                "bot_version",
                "version_code",
                "threads",
                "snapshot",
                "hold",
            },
        )
        self.assertEqual((body["status"], body["online"], body["schema"]), ("ok", True, SCHEMA_VERSION))
        self.assertEqual(
            (body["api_version"], body["bot_version"], body["version_code"]),
            (API_VERSION, __version__, VERSION_CODE),
        )
        self.assertEqual(body["threads"], {"active": 0, "cap": 1000, "headroom": 1000})
        snapshot = body["snapshot"]
        self.assertEqual(
            set(snapshot),
            {
                "online",
                "updated",
                "watcher",
                "pending",
                "last_scan",
                "competition",
                "channel_url",
                "last_thread_scan",
                "unit",
                "unbound",
            },
        )
        self.assertEqual(snapshot["unit"], {"name": "ctf-archive-bot.service", "active": True})
        self.assertEqual(self.client.get("/openapi.json").status_code, 200)

    def test_health_counts_queued_pulls(self):
        self.add_job("job-q", kind="pull", state="queued")
        self.assertEqual(self.client.get("/health").json()["queued_pulls"], 1)

    def test_api_requires_bearer(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "secret"}):
            response = self.client.get("/api/v1/alarms", headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"], "unauthorized")
            self.assertIsInstance(response.json()["detail"], str)

    def test_api_refuses_to_serve_without_token(self):
        self.settings.control_credential = ""
        client = self.build_client()
        response = client.get("/api/v1/alarms", headers=self.auth)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "api_token_missing")
        self.assertEqual(client.get("/health").status_code, 200)

    def test_invalid_body_uses_the_error_envelope(self):
        response = self.client.post(
            "/api/v1/pull", json={"event": "4-example", "bogus": 1}, headers=self.auth
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"], "invalid_request")

    # --- pull ------------------------------------------------------------
    def test_pull_queues_a_job(self):
        response = self.client.post(
            "/api/v1/pull", json={"event": "4-example", "members": [5]}, headers=self.auth
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"job_id": "job123", "entries": 1})
        plan = self.queue.enqueue.await_args.args[0]
        self.assertEqual((plan.event, plan.guild, plan.channel, plan.thread), ("4-example", 1, None, None))
        self.assertEqual(
            (plan.members, plan.categories, plan.scope, plan.mode, plan.preset),
            ([5], ["*"], "unfinished", "now", ""),
        )
        self.assertEqual(plan.entries, self.entries)
        self.assertEqual(self.queue.enqueue.await_args.kwargs, {"actor": 0})
        self.pulls.resolve.assert_called_once()
        self.assertEqual(self.pulls.resolve.call_args.args[1], plan)

    def test_pull_rejects_an_empty_resolution(self):
        self.pulls.resolve.return_value = []
        response = self.client.post(
            "/api/v1/pull", json={"event": "4-example", "members": [5]}, headers=self.auth
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "no_matches")
        self.queue.enqueue.assert_not_awaited()

    def test_pull_without_a_guild_is_unavailable(self):
        self.bot.guilds = []
        self.assertEqual(self.client.get("/api/v1/alarms", headers=self.auth).json(), {"alarms": []})
        response = self.client.post("/api/v1/pull", json={"event": "4-example"}, headers=self.auth)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "guild_unavailable")

    def test_job_view_and_missing_job(self):
        self.add_job("job1", state="running")
        self.store.update_job("job1", progress=2, total=5)
        body = self.client.get("/api/v1/pull/job1", headers=self.auth).json()
        self.assertEqual((body["id"], body["kind"], body["state"]), ("job1", "archive", "running"))
        self.assertEqual((body["progress"], body["total"], body["artifact"]), (2, 5, None))
        self.assertIn("created_at", body)
        self.assertIn("finished_at", body)
        missing = self.client.get("/api/v1/pull/nope", headers=self.auth)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"], "job_not_found")

    # --- alarms ----------------------------------------------------------
    def test_alarm_create_and_list(self):
        start = int(time.time()) + 3600
        payload = {
            "name": "Example CTF 2026",
            "start_at": start,
            "end_at": start + 7200,
            "channel": 2,
            "offsets": [0, 3600],
            "ctftime_id": "1234",
            "mention": "<@&5>",
            "sync_event": True,
        }
        response = self.client.post("/api/v1/alarms", json=payload, headers=self.auth)
        self.assertEqual(response.status_code, 201)
        alarm_id = response.json()["alarm_id"]
        self.assertIsInstance(alarm_id, str)
        listed = self.client.get("/api/v1/alarms", headers=self.auth).json()
        self.assertEqual(len(listed["alarms"]), 1)
        alarm = listed["alarms"][0]
        self.assertEqual(alarm["id"], alarm_id)
        self.assertEqual((alarm["event_slug"], alarm["event_name"]), ("example-ctf-2026", "Example CTF 2026"))
        self.assertEqual(alarm["offsets"], [3600, 0])
        self.assertEqual((alarm["start_at"], alarm["channel"]), (start, 2))
        self.assertTrue(alarm["sync_event"])
        self.assertEqual(self.store.alarm(alarm_id).guild, 1)

    def test_alarm_rejects_a_past_start(self):
        response = self.client.post(
            "/api/v1/alarms",
            headers=self.auth,
            json={"name": "Late", "start_at": int(time.time()) - 60, "channel": 2},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "start_at_in_past")
        self.assertEqual(self.store.alarms(1), [])

    # --- archives and download -------------------------------------------
    def test_archives_list_recent_jobs(self):
        artifact = self.root / "artifacts" / "4-example.zip"
        self.add_job("job-a", artifact=str(artifact))
        body = self.client.get("/api/v1/archives", headers=self.auth).json()
        self.assertEqual([job["id"] for job in body["jobs"]], ["job-a"])
        self.assertEqual(body["jobs"][0]["artifact"], "4-example.zip")
        self.assertEqual(
            set(body["jobs"][0]) - {"error", "started_at"},
            {
                "id",
                "kind",
                "state",
                "progress",
                "total",
                "created_at",
                "finished_at",
                "artifact",
                "artifact_sha256",
                "artifact_bytes",
            },
        )

    def test_download_serves_an_artifact_inside_runtime(self):
        artifact = self.root / "artifacts" / "4-example.zip"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"zip-bytes")
        self.add_job("job-dl", artifact=str(artifact))
        response = self.client.get("/api/v1/archives/job-dl/download", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"zip-bytes")

    def test_download_rejects_a_path_outside_runtime(self):
        outside = self.root.parent / f"outside-{uuid.uuid4().hex}.bin"
        outside.write_bytes(b"secret")
        self.addCleanup(outside.unlink, missing_ok=True)
        self.add_job("job-escape", artifact=str(self.root / ".." / outside.name))
        response = self.client.get("/api/v1/archives/job-escape/download", headers=self.auth)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "forbidden_path")

    def test_download_reports_a_missing_job_or_artifact(self):
        self.add_job("job-gone", artifact=str(self.root / "artifacts" / "gone.zip"))
        self.assertEqual(
            self.client.get("/api/v1/archives/nope/download", headers=self.auth).json()["error"],
            "job_not_found",
        )
        response = self.client.get("/api/v1/archives/job-gone/download", headers=self.auth)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "artifact_missing")

    # --- linkage delta: alarms, meta, metadata, sync, tickets ------------
    def create_alarm(self, **overrides):
        start = int(time.time()) + 3600
        payload = {"name": "Example CTF 2026", "start_at": start, "channel": 2, "offsets": [0]}
        payload.update(overrides)
        response = self.client.post("/api/v1/alarms", json=payload, headers=self.auth)
        self.assertEqual(response.status_code, 201)
        return response.json()["alarm_id"]

    def wait_for_job(self, job_id, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.store.job(job_id)
            if job is not None and job.state in {"done", "failed"}:
                return job
            time.sleep(0.01)
        self.fail(f"job {job_id} did not settle")

    def test_alarm_partial_update(self):
        alarm_id = self.create_alarm()
        response = self.client.patch(
            f"/api/v1/alarms/{alarm_id}", json={"auto_crawl": True}, headers=self.auth
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], alarm_id)
        self.assertTrue(response.json()["auto_crawl"])
        self.assertTrue(self.store.alarm(alarm_id).auto_crawl)
        empty = self.client.patch(f"/api/v1/alarms/{alarm_id}", json={}, headers=self.auth)
        self.assertEqual((empty.status_code, empty.json()["error"]), (400, "empty_update"))
        missing = self.client.patch("/api/v1/alarms/nope", json={"auto_crawl": True}, headers=self.auth)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "alarm_not_found"))
        invalid = self.client.patch(f"/api/v1/alarms/{alarm_id}", json={"end_at": 0}, headers=self.auth)
        self.assertEqual((invalid.status_code, invalid.json()["error"]), (422, "invalid_request"))

    def test_alarm_delete_cancels_once(self):
        alarm_id = self.create_alarm()
        response = self.client.delete(f"/api/v1/alarms/{alarm_id}", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"alarm_id": alarm_id, "state": "cancelled"})
        self.assertEqual(self.store.alarm(alarm_id).state, "cancelled")
        again = self.client.delete(f"/api/v1/alarms/{alarm_id}", headers=self.auth)
        self.assertEqual((again.status_code, again.json()["error"]), (409, "alarm_not_active"))
        missing = self.client.delete("/api/v1/alarms/nope", headers=self.auth)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "alarm_not_found"))

    def test_alarm_run_starts_a_crawl_job(self):
        alarm_id = self.create_alarm()
        crawl = AsyncMock(return_value="crawl-1")
        self.bot.alarms = SimpleNamespace(scheduler=SimpleNamespace(start_crawl=crawl))
        response = self.client.post(f"/api/v1/alarms/{alarm_id}/run", headers=self.auth)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"job_id": "crawl-1"})
        assert crawl.await_args is not None
        self.assertEqual(crawl.await_args.args[0].id, alarm_id)
        self.assertEqual(crawl.await_args.kwargs, {"force": True, "raise_errors": True})
        crawl.return_value = None
        empty = self.client.post(f"/api/v1/alarms/{alarm_id}/run", headers=self.auth)
        self.assertEqual((empty.status_code, empty.json()["error"]), (409, "no_matches"))
        del self.bot.alarms
        unavailable = self.client.post(f"/api/v1/alarms/{alarm_id}/run", headers=self.auth)
        self.assertEqual(
            (unavailable.status_code, unavailable.json()["error"]), (503, "alarm_scheduler_unavailable")
        )

    def test_alarm_run_reports_a_crawl_failure(self):
        alarm_id = self.create_alarm()
        crawl = AsyncMock(side_effect=RuntimeError("discord is down"))
        self.bot.alarms = SimpleNamespace(scheduler=SimpleNamespace(start_crawl=crawl))
        response = self.client.post(f"/api/v1/alarms/{alarm_id}/run", headers=self.auth)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"error": "crawl_failed", "detail": "discord is down"})

    def test_package_request_queues_an_archive_job(self):
        enqueue = MagicMock(return_value="pkg-1")
        self.bot.downloads = SimpleNamespace(enqueue_request=enqueue)
        response = self.client.post(
            "/api/v1/archives",
            json={"event": "4-example", "scope": "all", "include_thread_log": False},
            headers=self.auth,
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"job_id": "pkg-1"})
        enqueue.assert_called_once_with("4-example", "all", 1, 2, 0, None)
        unknown = self.client.post("/api/v1/archives", json={"event": "9-unknown"}, headers=self.auth)
        self.assertEqual((unknown.status_code, unknown.json()["error"]), (409, "channel_unavailable"))
        invalid = self.client.post(
            "/api/v1/archives", json={"event": "4-example", "scope": "thread"}, headers=self.auth
        )
        self.assertEqual((invalid.status_code, invalid.json()["error"]), (422, "invalid_request"))
        del self.bot.downloads
        unavailable = self.client.post("/api/v1/archives", json={"event": "4-example"}, headers=self.auth)
        self.assertEqual((unavailable.status_code, unavailable.json()["error"]), (503, "archive_unavailable"))

    def test_alarm_end_marks_complete(self):
        alarm_id = self.create_alarm()
        before = int(time.time())
        response = self.client.post(f"/api/v1/alarms/{alarm_id}/end", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ended"])
        self.assertEqual(body["state"], "complete")
        self.assertGreaterEqual(body["end_at"], before)
        self.assertEqual(self.store.alarm(alarm_id).state, "complete")
        missing = self.client.post("/api/v1/alarms/nope/end", headers=self.auth)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "alarm_not_found"))

    def test_meta_reports_the_release_identity(self):
        response = self.client.get("/api/v1/meta", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            (body["api_version"], body["bot_version"], body["version_code"]),
            (API_VERSION, __version__, VERSION_CODE),
        )
        self.assertEqual(body["schema"], SCHEMA_VERSION)
        self.assertEqual(
            body["capabilities"],
            [
                "alarms",
                "archives",
                "channels",
                "ingest",
                "manifest",
                "messages",
                "meta",
                "metadata",
                "package",
                "pull",
                "sync",
                "thread_pulls",
                "threads",
                "tickets",
            ],
        )
        self.assertEqual(body["broadcast"], {"channels": [], "source": "none"})
        unauthorized = self.client.get("/api/v1/meta")
        self.assertEqual((unauthorized.status_code, unauthorized.json()["error"]), (401, "unauthorized"))

    def test_discord_metadata_lists_the_guild_surface(self):
        self.guild.channels = [
            SimpleNamespace(
                id=111111111111111111, name="general", type="text", parent_id=333333333333333333, position=3
            ),
            SimpleNamespace(
                id=333333333333333333, name="Events", type="category", parent_id=None, position=1
            ),
        ]
        self.guild.categories = [SimpleNamespace(id=333333333333333333, name="Events", position=1)]
        self.guild.roles = [SimpleNamespace(id=444444444444444444, name="moderator", color=16711680)]
        self.guild.members = [
            SimpleNamespace(id=555555555555555555, display_name="alice", bot=False),
            SimpleNamespace(id=666666666666666666, display_name="robot", bot=True),
        ]
        response = self.client.get("/api/v1/discord/metadata", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "guild_id",
                "channels",
                "categories",
                "roles",
                "members",
                "challenge_categories",
                "threads",
                "threads_truncated",
                "truncated",
            },
        )
        self.assertEqual(body["guild_id"], "1")
        self.assertEqual(body["challenge_categories"], {})
        self.assertEqual(body["threads"], [])
        self.assertFalse(body["threads_truncated"])
        self.assertEqual(set(body["channels"][0]), {"id", "name", "type", "parent_id", "position"})
        self.assertEqual(
            (body["channels"][0]["id"], body["channels"][0]["type"]), (111111111111111111, "text")
        )
        self.assertEqual(body["categories"], [{"id": 333333333333333333, "name": "Events", "position": 1}])
        self.assertEqual((body["roles"][0]["name"], body["roles"][0]["color"]), ("moderator", 16711680))
        self.assertEqual(set(body["members"][0]), {"id", "display_name", "bot"})
        self.assertFalse(body["truncated"])
        filtered = self.client.get(
            "/api/v1/discord/metadata", headers=self.auth, params={"query": "ali"}
        ).json()
        self.assertEqual([member["display_name"] for member in filtered["members"]], ["alice"])
        paged = self.client.get("/api/v1/discord/metadata", headers=self.auth, params={"limit": 1}).json()
        self.assertEqual(len(paged["members"]), 1)
        self.assertTrue(paged["truncated"])

    def test_discord_metadata_reports_the_catalog_challenge_categories(self):
        self.bot.pulls.catalog = lambda: {
            ("4-example", "pwn", "warmup"): {},
            ("4-example", "misc", "trivia"): {},
            ("5-other", "web", "login"): {},
        }
        body = self.client.get("/api/v1/discord/metadata", headers=self.auth).json()
        self.assertEqual(body["challenge_categories"], {"4-example": ["misc", "pwn"], "5-other": ["web"]})

    def test_discord_metadata_survives_a_broken_catalog(self):
        def explode():
            raise ValueError("Malformed catalog")

        self.bot.pulls.catalog = explode
        response = self.client.get("/api/v1/discord/metadata", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["challenge_categories"], {})

    def test_discord_metadata_lists_forum_threads_once(self):
        shared = SimpleNamespace(
            id=700000000000000001, name="Beta challenge", parent_id=700000000000000000, archived=False
        )
        active = SimpleNamespace(
            id=700000000000000002, name="alpha challenge", parent_id=700000000000000000, archived=True
        )
        self.guild.channels = [
            SimpleNamespace(id=700000000000000000, name="challenges", type="forum", threads=[shared])
        ]
        self.guild.threads = [shared, active]
        body = self.client.get("/api/v1/discord/metadata", headers=self.auth).json()
        self.assertEqual([row["id"] for row in body["threads"]], [700000000000000002, 700000000000000001])
        self.assertEqual(set(body["threads"][0]), {"id", "name", "parent_id", "archived"})
        self.assertEqual(body["threads"][0]["parent_id"], 700000000000000000)
        self.assertTrue(body["threads"][0]["archived"])
        self.assertFalse(body["threads_truncated"])

    def test_discord_metadata_uses_the_archived_threads_fallback(self):
        thread = SimpleNamespace(
            id=700000000000000003, name="archived challenge", parent_id=700000000000000000, archived=True
        )

        class Forum:
            id = 700000000000000000
            name = "challenges"
            type = "forum"
            threads = ()

            async def archived_threads(self, limit=500):
                yield thread

        self.guild.channels = [Forum()]
        self.guild.threads = []
        body = self.client.get("/api/v1/discord/metadata", headers=self.auth).json()
        self.assertEqual([row["id"] for row in body["threads"]], [700000000000000003])

    def test_discord_metadata_caps_the_thread_list(self):
        self.guild.channels = []
        self.guild.threads = [
            SimpleNamespace(
                id=800000000000000000 + index,
                name=f"thread {index:03d}",
                parent_id=700000000000000000,
                archived=False,
            )
            for index in range(501)
        ]
        body = self.client.get("/api/v1/discord/metadata", headers=self.auth).json()
        self.assertEqual(len(body["threads"]), 500)
        self.assertTrue(body["threads_truncated"])

    def test_discord_metadata_reads_challenge_categories_from_the_archive(self):
        self.bot.archive = self.root / "archive"
        populated = self.bot.archive / "4-example" / "pwn" / "warmup"
        populated.mkdir(parents=True)
        (self.bot.archive / "4-example" / "misc").mkdir()
        self.bot.pulls.catalog = lambda: {("4-example", "web", "stale"): {}, ("9-ignored", "rev", "old"): {}}
        body = self.client.get("/api/v1/discord/metadata", headers=self.auth).json()
        self.assertEqual(body["challenge_categories"], {"4-example": ["pwn"]})

    def channel(self, ident, name, kind="text", **extra):
        return SimpleNamespace(id=ident, name=name, type=kind, parent_id=None, position=0, **extra)

    def test_channels_list_reports_bound_channels_and_stale_ids(self):
        self.guild.channels = [self.channel(2, "4-example"), self.channel(111111111111111111, "general")]
        self.store.bind(1, "5-other", 222222222222222222)
        response = self.client.get("/api/v1/channels", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "channels": [
                    {"event": "4-example", "channel": 2, "name": "4-example", "type": "text", "exists": True},
                    {
                        "event": "5-other",
                        "channel": 222222222222222222,
                        "name": "",
                        "type": "",
                        "exists": False,
                    },
                ]
            },
        )

    def test_channel_bind_by_id(self):
        self.guild.channels = [self.channel(111111111111111111, "5-other")]
        response = self.client.post(
            "/api/v1/channels", json={"event": "5-other", "channel": 111111111111111111}, headers=self.auth
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json(),
            {"event": "5-other", "channel": 111111111111111111, "name": "5-other", "created": False},
        )
        self.assertEqual(self.store.channels(1)["5-other"], 111111111111111111)

    def test_channel_bind_rejects_a_category_or_voice_channel(self):
        self.guild.channels = [
            self.channel(111111111111111111, "Events", kind="category"),
            self.channel(222222222222222222, "lobby", kind="voice"),
        ]
        for ident in (111111111111111111, 222222222222222222):
            response = self.client.post(
                "/api/v1/channels", json={"event": "5-other", "channel": ident}, headers=self.auth
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"], "channel_wrong_type")
        self.assertNotIn("5-other", self.store.channels(1))

    def test_channel_bind_reports_a_missing_channel(self):
        response = self.client.post(
            "/api/v1/channels", json={"event": "5-other", "channel": 444444444444444444}, headers=self.auth
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "channel_not_found")
        self.assertNotIn("5-other", self.store.channels(1))

    def test_channel_create_makes_a_text_channel_with_the_competition_topic(self):
        anchor = self.channel(
            2,
            "4-example",
            category=SimpleNamespace(id=333333333333333333, name="Events"),
            overwrites={555555555555555555: object()},
        )
        self.guild.channels = [anchor]
        created = SimpleNamespace(id=444444444444444444, name="5-other")
        self.guild.create_text_channel = AsyncMock(return_value=created)
        self.guild.create_forum = AsyncMock(return_value=created)
        response = self.client.post(
            "/api/v1/channels", json={"event": "5 other", "create": True}, headers=self.auth
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json(),
            {"event": "5 other", "channel": 444444444444444444, "name": "5-other", "created": True},
        )
        self.guild.create_text_channel.assert_awaited_once()
        args, kwargs = self.guild.create_text_channel.await_args
        self.assertEqual(args, ("5-other",))
        self.assertEqual(kwargs["topic"], "ctf-archive/competition/" + hashlib.sha256(b"5 other").hexdigest())
        self.assertEqual(kwargs["category"], anchor.category)
        self.assertEqual(kwargs["overwrites"], anchor.overwrites)
        self.guild.create_forum.assert_not_awaited()
        self.assertEqual(self.store.channels(1)["5 other"], 444444444444444444)

    def test_channel_create_makes_a_forum_under_a_forum_anchor(self):
        anchor = self.channel(
            2,
            "4-example",
            kind="forum",
            category=SimpleNamespace(id=333333333333333333, name="Events"),
            overwrites={},
        )
        self.guild.channels = [anchor]
        created = SimpleNamespace(id=555555555555555555, name="6-forum")
        self.guild.create_forum = AsyncMock(return_value=created)
        self.guild.create_text_channel = AsyncMock(return_value=created)
        response = self.client.post(
            "/api/v1/channels", json={"event": "6-forum", "create": True}, headers=self.auth
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["created"])
        self.guild.create_forum.assert_awaited_once()
        kwargs = self.guild.create_forum.await_args.kwargs
        self.assertEqual(kwargs["topic"], "ctf-archive/competition/" + hashlib.sha256(b"6-forum").hexdigest())
        self.guild.create_text_channel.assert_not_awaited()

    def test_channel_bind_requires_a_channel_or_create(self):
        response = self.client.post("/api/v1/channels", json={"event": "5-other"}, headers=self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "channel_required")

    def test_channel_rebinding_updates_the_binding(self):
        self.guild.channels = [self.channel(111111111111111111, "4-renamed")]
        response = self.client.post(
            "/api/v1/channels", json={"event": "4-example", "channel": 111111111111111111}, headers=self.auth
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()["created"])
        self.assertEqual(self.store.channels(1)["4-example"], 111111111111111111)

    def test_channel_refuses_a_channel_bound_to_another_event(self):
        self.guild.channels = [
            self.channel(111111111111111111, "5-other"),
            self.channel(222222222222222222, "6-third"),
        ]
        self.store.bind(1, "5-other", 111111111111111111)
        response = self.client.post(
            "/api/v1/channels", json={"event": "6-third", "channel": 111111111111111111}, headers=self.auth
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "channel_already_bound")
        self.assertNotIn("6-third", self.store.channels(1))

    def test_channel_unbind_removes_the_binding_once(self):
        response = self.client.delete("/api/v1/channels/4-example", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"event": "4-example", "unbound": True})
        self.assertNotIn("4-example", self.store.channels(1))
        again = self.client.delete("/api/v1/channels/4-example", headers=self.auth)
        self.assertEqual(again.status_code, 404)
        self.assertEqual(again.json()["error"], "channel_not_bound")

    def test_sync_runs_a_reconcile_job(self):
        self.bot.sync_now = AsyncMock(return_value={"changed": 2})
        response = self.client.post("/api/v1/sync", headers=self.auth)
        self.assertEqual(response.status_code, 202)
        job = self.wait_for_job(response.json()["job_id"])
        self.assertEqual((job.kind, job.state), ("sync", "done"))
        self.assertEqual((job.progress, job.total), (1, 1))
        self.assertIsNotNone(job.started_at)
        self.assertIsNotNone(job.finished_at)
        self.assertEqual(self.bot.sync_now.await_count, 1)

    def test_sync_failure_is_recorded_on_the_job(self):
        self.bot.sync_now = AsyncMock(side_effect=RuntimeError("git exploded"))
        job_id = self.client.post("/api/v1/sync", headers=self.auth).json()["job_id"]
        job = self.wait_for_job(job_id)
        self.assertEqual((job.state, job.error), ("failed", "git exploded"))
        self.assertIsNotNone(job.finished_at)

    def test_sync_without_a_guild_or_runner_is_unavailable(self):
        response = self.client.post("/api/v1/sync", headers=self.auth)
        self.assertEqual((response.status_code, response.json()["error"]), (503, "sync_unavailable"))
        self.bot.guilds = []
        response = self.client.post("/api/v1/sync", headers=self.auth)
        self.assertEqual((response.status_code, response.json()["error"]), (503, "guild_unavailable"))

    def test_ticket_mints_once_and_is_single_use(self):
        artifact = self.root / "packages" / "4-example.tar.gz"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"package-bytes")
        self.add_job("job-t", artifact=str(artifact))
        minted = self.client.post("/api/v1/archives/job-t/ticket", headers=self.auth)
        self.assertEqual(minted.status_code, 201)
        ticket = minted.json()["ticket"]
        self.assertIsInstance(ticket, str)
        self.assertGreater(minted.json()["expires_at"], int(time.time()))
        first = self.client.get("/api/v1/archives/job-t/download", params={"ticket": ticket})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.content, b"package-bytes")
        second = self.client.get("/api/v1/archives/job-t/download", params={"ticket": ticket})
        self.assertEqual((second.status_code, second.json()["error"]), (403, "ticket_invalid"))
        bogus = self.client.get("/api/v1/archives/job-t/download", params={"ticket": "nope"})
        self.assertEqual((bogus.status_code, bogus.json()["error"]), (403, "ticket_invalid"))

    def test_ticket_is_bound_to_its_job_and_needs_an_artifact(self):
        for name in ("a", "b"):
            artifact = self.root / "packages" / f"{name}.tar.gz"
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_bytes(name.encode())
            self.add_job(f"job-{name}", artifact=str(artifact))
        ticket = self.client.post("/api/v1/archives/job-a/ticket", headers=self.auth).json()["ticket"]
        other = self.client.get("/api/v1/archives/job-b/download", params={"ticket": ticket})
        self.assertEqual((other.status_code, other.json()["error"]), (403, "ticket_invalid"))
        self.add_job("job-empty")
        empty = self.client.post("/api/v1/archives/job-empty/ticket", headers=self.auth)
        self.assertEqual((empty.status_code, empty.json()["error"]), (404, "artifact_missing"))
        missing = self.client.post("/api/v1/archives/nope/ticket", headers=self.auth)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "job_not_found"))

    def test_ticket_expiry_is_enforced(self):
        book = TicketBook(ttl=300)
        ticket, expires_at = book.mint("job-t", now=1000)
        self.assertEqual(expires_at, 1300)
        self.assertFalse(book.redeem(ticket, "job-t", now=1300))
        ticket, _ = book.mint("job-t", now=2000)
        self.assertTrue(book.redeem(ticket, "job-t", now=2299))
        self.assertFalse(book.redeem(ticket, "job-t", now=2299))

    def test_manifest_is_served_from_the_package(self):
        artifact = self.root / "packages" / "job-m.tar.gz"
        artifact.parent.mkdir(parents=True)
        manifest = {"schema": "ctf-archive-bot/manifest@1", "event": "4-example", "challenges": []}
        body = json.dumps(manifest).encode()
        info = tarfile.TarInfo("4-example/manifest.json")
        info.size = len(body)
        with tarfile.open(artifact, "w:gz") as archive:
            archive.addfile(info, io.BytesIO(body))
        self.add_job("job-m", artifact=str(artifact))
        response = self.client.get("/api/v1/archives/job-m/manifest", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), manifest)
        self.add_job("job-none")
        absent = self.client.get("/api/v1/archives/job-none/manifest", headers=self.auth)
        self.assertEqual((absent.status_code, absent.json()["error"]), (404, "artifact_missing"))
        plain = self.root / "packages" / "job-plain.tar.gz"
        with tarfile.open(plain, "w:gz"):
            pass
        self.add_job("job-plain", artifact=str(plain))
        unreadable = self.client.get("/api/v1/archives/job-plain/manifest", headers=self.auth)
        self.assertEqual((unreadable.status_code, unreadable.json()["error"]), (404, "manifest_missing"))

    def test_pull_honours_mode_and_thread(self):
        saved = self.client.post(
            "/api/v1/pull", headers=self.auth, json={"event": "4-example", "mode": "save", "preset": "weekly"}
        )
        self.assertEqual(saved.status_code, 202)
        self.assertEqual(self.queue.enqueue.await_args.args[0].mode, "save")
        self.assertIn("weekly", self.store.presets(1, "4-example"))
        no_preset = self.client.post(
            "/api/v1/pull", headers=self.auth, json={"event": "4-example", "mode": "save"}
        )
        self.assertEqual((no_preset.status_code, no_preset.json()["error"]), (400, "preset_required"))
        no_thread = self.client.post(
            "/api/v1/pull", headers=self.auth, json={"event": "4-example", "scope": "thread"}
        )
        self.assertEqual((no_thread.status_code, no_thread.json()["error"]), (400, "thread_unsupported"))
        with_thread = self.client.post(
            "/api/v1/pull", headers=self.auth, json={"event": "4-example", "scope": "thread", "thread": 22}
        )
        self.assertEqual(with_thread.status_code, 202)
        self.assertEqual(self.queue.enqueue.await_args.args[0].thread, 22)

    def test_pull_dry_run_previews_without_saving_or_queueing(self):
        response = self.client.post(
            "/api/v1/pull",
            headers=self.auth,
            json={
                "event": "4-example",
                "members": [5],
                "mode": "both",
                "preset": "weekly",
                "scope": "all",
                "dry_run": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "dry_run": True,
                "event": "4-example",
                "scope": "all",
                "mode": "both",
                "challenges": 1,
                "members": 1,
                "eta_seconds": 5,
            },
        )
        self.queue.enqueue.assert_not_awaited()
        self.assertEqual(self.store.presets(1, "4-example"), {})
        self.queue.audience.assert_awaited_once()
        self.assertIs(self.queue.audience.await_args.args[0], self.guild)

    def test_pull_dry_run_reports_an_empty_resolution(self):
        self.pulls.resolve.return_value = []
        response = self.client.post(
            "/api/v1/pull", headers=self.auth, json={"event": "4-example", "members": [5], "dry_run": True}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["challenges"], 0)
        self.queue.enqueue.assert_not_awaited()
        no_thread = self.client.post(
            "/api/v1/pull", headers=self.auth, json={"event": "4-example", "scope": "thread", "dry_run": True}
        )
        self.assertEqual((no_thread.status_code, no_thread.json()["error"]), (400, "thread_unsupported"))
        self.pulls.resolve.side_effect = ValueError("This competition channel is unavailable")
        unavailable = self.client.post(
            "/api/v1/pull", headers=self.auth, json={"event": "4-example", "dry_run": True}
        )
        self.assertEqual((unavailable.status_code, unavailable.json()["error"]), (409, "pull_unavailable"))

    def test_health_never_leaks_ids_or_paths(self):
        self.bot.watcher = SimpleNamespace(
            snapshot=lambda: {
                "online": True,
                "updated": 100,
                "watcher": "Scanning",
                "pending": 2,
                "last_scan": 90,
                "archive": "/srv/fixtures/archive",
                "competition": "4-example",
                "channel_url": "https://discord.com/channels/111111111111111111/222222222222222222",
            }
        )
        open_body = self.client.get("/health").text
        self.assertNotIn("111111111111111111", open_body)
        self.assertNotIn("222222222222222222", open_body)
        self.assertNotIn("/home/", open_body)
        self.assertNotIn("discord.com/channels", open_body)
        self.assertIsNone(re.search(r"\d{17,20}", open_body))
        body = self.client.get("/health").json()
        self.assertEqual(body["threads"], {"active": 0, "cap": 1000, "headroom": 1000})
        self.assertIsNone(body["snapshot"]["channel_url"])
        self.assertNotIn("archive", body["snapshot"])
        trusted = self.client.get("/health", headers=self.auth).json()["snapshot"]
        self.assertEqual(trusted["archive"], "/srv/fixtures/archive")
        self.assertIn("111111111111111111", trusted["channel_url"])

    # --- ingest ----------------------------------------------------------
    def test_ingest_writes_the_challenge(self):
        payload = bundle()
        body = json.dumps(payload).encode()
        response = self.client.post(
            "/api/v1/ingest/challenges",
            content=body,
            headers={
                "Authorization": "Bearer secret",
                "X-CTF-Signature": signature(body),
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"written": 1, "skipped": []})
        folder = self.root / "archive" / "4-example" / "misc" / "warmup"
        self.assertEqual((folder / "README.md").read_text(), "Solve the challenge")
        self.assertEqual((folder / "handout.bin").read_bytes(), b"\x00\x01payload\xff")

    def test_ingest_without_a_description_writes_a_heading(self):
        payload = bundle(description=None, name="fallback")
        body = json.dumps(payload).encode()
        response = self.client.post(
            "/api/v1/ingest/challenges",
            content=body,
            headers={"Authorization": "Bearer secret", "X-CTF-Signature": signature(body)},
        )
        self.assertEqual(response.status_code, 202)
        folder = self.root / "archive" / "4-example" / "misc" / "fallback"
        self.assertEqual((folder / "README.md").read_text(), "# fallback\n")

    def test_ingest_rejects_a_bad_signature(self):
        payload = bundle()
        body = json.dumps(payload).encode()
        for header in ("sha256=" + "0" * 64, "sha256=deadbeef", "bearer abc"):
            response = self.client.post(
                "/api/v1/ingest/challenges",
                content=body,
                headers={"Authorization": "Bearer secret", "X-CTF-Signature": header},
            )
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"], "bad_signature")
        unsigned = self.client.post(
            "/api/v1/ingest/challenges", content=body, headers={"Authorization": "Bearer secret"}
        )
        self.assertEqual(unsigned.status_code, 401)
        self.assertEqual(unsigned.json()["error"], "bad_signature")
        self.assertFalse((self.root / "archive").exists())

    def test_ingest_requires_the_bearer_token_too(self):
        body = json.dumps(bundle()).encode()
        response = self.client.post(
            "/api/v1/ingest/challenges", content=body, headers={"X-CTF-Signature": signature(body)}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "unauthorized")

    def test_ingest_skips_a_sha256_mismatch_without_creating_the_folder(self):
        response = self.post_bundle(bundle(sha256="0" * 64))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.json(),
            {"written": 0, "skipped": [{"category": "misc", "name": "warmup", "reason": "sha256_mismatch"}]},
        )
        self.assertFalse((self.root / "archive" / "4-example" / "misc" / "warmup").exists())
        staging = self.root / "ingest"
        self.assertFalse(staging.exists() and any(staging.iterdir()))

    def test_ingest_reports_an_existing_folder(self):
        first = self.post_bundle(bundle())
        self.assertEqual(first.json(), {"written": 1, "skipped": []})
        second = self.post_bundle(bundle())
        self.assertEqual(second.status_code, 202)
        self.assertEqual(
            second.json(),
            {"written": 0, "skipped": [{"category": "misc", "name": "warmup", "reason": "exists"}]},
        )

    def test_ingest_skips_a_path_traversal_name(self):
        response = self.post_bundle(bundle(category="../escape"))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["written"], 0)
        self.assertEqual(
            response.json()["skipped"],
            [{"category": "../escape", "name": "warmup", "reason": "invalid_name"}],
        )
        self.assertFalse((self.root / "archive").exists())

    def test_ingest_rejects_a_foreign_schema(self):
        payload = bundle()
        payload["schema"] = "ctf-archive-bot/challenge-bundle@2"
        response = self.post_bundle(payload)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"], "invalid_bundle")


class BroadcastTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        database = self.root / "state.sqlite3"
        self.store = Store(str(database))
        self.store.db.close()
        self.store.db = sqlite3.connect(str(database), timeout=30, check_same_thread=False)
        self.addCleanup(self.store.db.close)
        self.auth = {"Authorization": "Bearer secret"}

    def build(self, allowed, channel=None, channels=()):
        settings = SimpleNamespace(
            control_credential="secret",
            runtime=self.root,
            archive=self.root / "archive",
            broadcast_channels=tuple(allowed),
        )
        guild = MagicMock(id=1)
        guild.channels = list(channels)
        bot = SimpleNamespace(
            settings=settings,
            store=self.store,
            guilds=[guild],
            online=True,
            get_channel=MagicMock(return_value=channel),
        )
        client = TestClient(create_app(bot))
        self.addCleanup(client.close)
        return client

    def channel(self, name="announcements", message_id=987, error=None):
        channel = MagicMock()
        channel.name = name
        channel.send = AsyncMock(return_value=SimpleNamespace(id=message_id), side_effect=error)
        return channel

    def test_broadcast_is_disabled_without_an_allow_list(self):
        client = self.build([])
        response = client.post("/api/v1/messages", json={"channel": 7, "content": "hello"}, headers=self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "broadcast_disabled")

    def test_broadcast_refuses_a_channel_off_the_list(self):
        client = self.build([7], self.channel())
        response = client.post("/api/v1/messages", json={"channel": 8, "content": "hello"}, headers=self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "channel_not_allowed")

    def test_broadcast_requires_the_control_credential(self):
        client = self.build([7], self.channel())
        response = client.post("/api/v1/messages", json={"channel": 7, "content": "hello"})
        self.assertEqual(response.status_code, 401)

    def test_broadcast_dry_run_previews_without_sending(self):
        channel = self.channel()
        client = self.build([7], channel)
        response = client.post(
            "/api/v1/messages",
            json={"channel": 7, "content": "doors open in ten minutes", "dry_run": True},
            headers=self.auth,
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["channel_name"], "announcements")
        self.assertEqual(body["characters"], len("doors open in ten minutes"))
        self.assertEqual(body["mentions"], "none")
        self.assertNotIn("message_id", body)
        channel.send.assert_not_awaited()

    def test_broadcast_sends_with_mentions_disabled_and_audits(self):
        channel = self.channel()
        client = self.build([7], channel)
        before = int(time.time())
        response = client.post(
            "/api/v1/messages", json={"channel": 7, "content": "scores are up"}, headers=self.auth
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["message_id"], 987)
        self.assertGreaterEqual(body["sent_at"], before)
        channel.send.assert_awaited_once()
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(kwargs["content"], "scores are up")
        self.assertFalse(kwargs["allowed_mentions"].everyone)
        self.assertFalse(kwargs["allowed_mentions"].roles)
        self.assertFalse(kwargs["allowed_mentions"].users)
        rows = self.store.audit_trail("channel:7")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2], "message.send")

    def test_broadcast_refuses_a_mass_mention(self):
        channel = self.channel()
        client = self.build([7], channel)
        for text in ("@everyone doors open", "hey @here"):
            response = client.post(
                "/api/v1/messages", json={"channel": 7, "content": text}, headers=self.auth
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"], "mass_mention_refused")
        channel.send.assert_not_awaited()

    def test_broadcast_stops_at_ten_messages_a_minute(self):
        channel = self.channel()
        client = self.build([7], channel)
        for _ in range(10):
            response = client.post(
                "/api/v1/messages", json={"channel": 7, "content": "ping"}, headers=self.auth
            )
            self.assertEqual(response.status_code, 200)
        response = client.post("/api/v1/messages", json={"channel": 7, "content": "ping"}, headers=self.auth)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["error"], "rate_limited")
        self.assertEqual(channel.send.await_count, 10)

    def test_broadcast_reports_a_discord_refusal(self):
        channel = self.channel(error=discord.HTTPException(MagicMock(status=500), "boom"))
        client = self.build([7], channel)
        response = client.post("/api/v1/messages", json={"channel": 7, "content": "hello"}, headers=self.auth)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"], "send_failed")

    def test_broadcast_rejects_an_empty_body(self):
        channel = self.channel()
        client = self.build([7], channel)
        response = client.post("/api/v1/messages", json={"channel": 7, "content": "   "}, headers=self.auth)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"], "invalid_request")

    def test_meta_reports_the_allow_list_to_an_authenticated_caller(self):
        client = self.build([7, 9], self.channel())
        response = client.get("/api/v1/meta", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["broadcast"], {"channels": [7, 9], "source": "env"})
        self.assertIn("messages", response.json()["capabilities"])
        self.assertEqual(client.get("/api/v1/meta").status_code, 401)

    def target(self, ident, name, kind="text"):
        return SimpleNamespace(id=ident, name=name, type=kind)

    def test_broadcast_channels_read_from_the_environment_fallback(self):
        client = self.build([7, 9])
        response = client.get("/api/v1/broadcast/channels", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"channels": [7, 9], "source": "env"})

    def test_broadcast_channels_round_trip_through_settings(self):
        client = self.build([7], channels=[self.target(222222222222222222, "ops")])
        put = client.put(
            "/api/v1/broadcast/channels", json={"channels": [222222222222222222]}, headers=self.auth
        )
        self.assertEqual(put.status_code, 200)
        self.assertEqual(put.json(), {"channels": [222222222222222222], "source": "settings"})
        get = client.get("/api/v1/broadcast/channels", headers=self.auth)
        self.assertEqual(get.json(), {"channels": [222222222222222222], "source": "settings"})
        self.assertEqual(json.loads(self.store.setting("broadcast_channels")), [222222222222222222])

    def test_broadcast_channels_validate_membership_and_type(self):
        client = self.build(
            [], channels=[self.target(7, "announcements"), self.target(9, "lobby", kind="voice")]
        )
        missing = client.put(
            "/api/v1/broadcast/channels", json={"channels": [7, 444444444444444444]}, headers=self.auth
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"], "channel_not_found")
        wrong = client.put("/api/v1/broadcast/channels", json={"channels": [9]}, headers=self.auth)
        self.assertEqual(wrong.status_code, 409)
        self.assertEqual(wrong.json()["error"], "channel_wrong_type")
        self.assertIsNone(self.store.setting("broadcast_channels"))

    def test_broadcast_empty_allow_list_disables_sending(self):
        client = self.build([7], self.channel(), channels=[self.target(7, "announcements")])
        put = client.put("/api/v1/broadcast/channels", json={"channels": []}, headers=self.auth)
        self.assertEqual(put.status_code, 200)
        self.assertEqual(put.json(), {"channels": [], "source": "settings"})
        response = client.post("/api/v1/messages", json={"channel": 7, "content": "hello"}, headers=self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "broadcast_disabled")

    def test_broadcast_send_reads_the_settings_list_first(self):
        channel = self.channel()
        client = self.build([7], channel, channels=[self.target(8, "ops")])
        self.store.remember("broadcast_channels", json.dumps([8]))
        allowed = client.post("/api/v1/messages", json={"channel": 8, "content": "hello"}, headers=self.auth)
        self.assertEqual(allowed.status_code, 200)
        channel.send.assert_awaited_once()
        refused = client.post("/api/v1/messages", json={"channel": 7, "content": "hello"}, headers=self.auth)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.json()["error"], "channel_not_allowed")


class WatcherHoldTests(unittest.TestCase):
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
        self.settings = SimpleNamespace(
            control_credential="secret",
            runtime=self.root,
            archive=self.root / "archive",
            broadcast_channels=(),
        )
        self.queue = SimpleNamespace(
            enqueue=AsyncMock(return_value="job123"), audience=AsyncMock(return_value=[SimpleNamespace(id=5)])
        )
        self.bot = SimpleNamespace(
            settings=self.settings,
            store=self.store,
            guilds=[MagicMock(id=1)],
            pulls=SimpleNamespace(queue=self.queue, resolve=MagicMock(return_value=[])),
            publisher=SimpleNamespace(current=None),
            online=True,
        )
        self.client = TestClient(create_app(self.bot))
        self.addCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer secret"}
        self.environ = dict(os.environ)
        os.environ.pop("CTF_ARCHIVE_WATCH_HOLD", None)
        self.addCleanup(os.environ.update, self.environ)
        self.addCleanup(os.environ.clear)

    def hold(self):
        return self.client.get("/api/v1/watcher/hold", headers=self.auth)

    def test_defaults_to_unpaused(self):
        self.assertEqual(
            self.hold().json(),
            {"paused": False, "source": "none", "reason": "", "env_override": False, "updated_at": None},
        )
        self.assertEqual(self.client.get("/api/v1/watcher/hold").status_code, 401)

    def test_round_trips_and_survives_a_reopen(self):
        posted = self.client.post(
            "/api/v1/watcher/hold", headers=self.auth, json={"hold": True, "reason": "deploy window"}
        )
        self.assertEqual(posted.status_code, 200)
        body = posted.json()
        self.assertEqual(
            (body["paused"], body["source"], body["reason"], body["env_override"]),
            (True, "runtime", "deploy window", False),
        )
        self.assertIsInstance(body["updated_at"], int)
        self.assertEqual(self.hold().json(), body)
        reopened = Store(self.store.db.execute("PRAGMA database_list").fetchone()[2])
        self.addCleanup(reopened.db.close)
        self.assertEqual(hold_state(reopened), body)
        cleared = self.client.post("/api/v1/watcher/hold", headers=self.auth, json={"hold": False}).json()
        self.assertEqual((cleared["paused"], cleared["reason"], cleared["source"]), (False, "", "runtime"))

    def test_rejects_bad_payloads_without_storing_them(self):
        for payload in (
            {},
            {"reason": "x"},
            {"hold": "maybe"},
            {"hold": True, "extra": 1},
            {"hold": True, "reason": "x" * 201},
        ):
            self.assertEqual(
                self.client.post("/api/v1/watcher/hold", headers=self.auth, json=payload).status_code,
                422,
                payload,
            )
        self.assertIsNone(self.store.setting("watcher_hold"))

    def test_malformed_stored_hold_falls_back_to_unpaused(self):
        self.store.remember("watcher_hold", "{not json")
        self.assertEqual(
            self.hold().json(),
            {"paused": False, "source": "runtime", "reason": "", "env_override": False, "updated_at": None},
        )

    def test_environment_override_wins_and_still_records_the_request(self):
        with unittest.mock.patch.dict(os.environ, {"CTF_ARCHIVE_WATCH_HOLD": "1"}):
            self.assertEqual(
                self.hold().json(),
                {"paused": True, "source": "env", "reason": "", "env_override": True, "updated_at": None},
            )
            posted = self.client.post(
                "/api/v1/watcher/hold", headers=self.auth, json={"hold": False, "reason": "noted"}
            ).json()
            self.assertEqual(
                (posted["paused"], posted["source"], posted["env_override"]), (True, "env", True)
            )
            self.assertIsInstance(posted["updated_at"], int)
        after = self.hold().json()
        self.assertEqual(
            (after["paused"], after["source"], after["reason"], after["env_override"]),
            (False, "runtime", "noted", False),
        )

    def test_health_reports_the_hold_object(self):
        body = self.client.get("/health").json()
        self.assertEqual(body["hold"], self.hold().json())
        self.assertEqual(set(body["hold"]), {"paused", "source", "reason", "env_override", "updated_at"})


class RouteTests(unittest.TestCase):
    def test_routes_are_exactly_the_contract(self):
        app = create_app(SimpleNamespace(settings=SimpleNamespace(control_credential="secret")))
        routes = {(method.upper(), path) for path, item in app.openapi()["paths"].items() for method in item}
        self.assertEqual(
            routes,
            {
                ("GET", "/health"),
                ("GET", "/api/v1/meta"),
                ("GET", "/api/v1/discord/metadata"),
                ("POST", "/api/v1/pull"),
                ("GET", "/api/v1/pull/{job_id}"),
                ("GET", "/api/v1/alarms"),
                ("POST", "/api/v1/alarms"),
                ("PATCH", "/api/v1/alarms/{alarm_id}"),
                ("DELETE", "/api/v1/alarms/{alarm_id}"),
                ("POST", "/api/v1/alarms/{alarm_id}/run"),
                ("POST", "/api/v1/alarms/{alarm_id}/end"),
                ("GET", "/api/v1/archives"),
                ("POST", "/api/v1/archives"),
                ("POST", "/api/v1/archives/{job_id}/ticket"),
                ("GET", "/api/v1/archives/{job_id}/manifest"),
                ("GET", "/api/v1/archives/{job_id}/download"),
                ("GET", "/api/v1/channels"),
                ("POST", "/api/v1/channels"),
                ("DELETE", "/api/v1/channels/{event}"),
                ("GET", "/api/v1/guilds"),
                ("GET", "/api/v1/guilds/{guild_id}/channels"),
                ("GET", "/api/v1/guilds/{guild_id}/channels/{channel_id}/threads"),
                ("POST", "/api/v1/guilds/{guild_id}/channels/{channel_id}/challenge-threads"),
                ("POST", "/api/v1/guilds/{guild_id}/threads/{thread_id}/members"),
                ("GET", "/api/v1/guilds/{guild_id}/members"),
                ("GET", "/api/v1/guilds/{guild_id}/thread-pull-rules"),
                ("PUT", "/api/v1/guilds/{guild_id}/thread-pull-rules/{channel_id}"),
                ("DELETE", "/api/v1/guilds/{guild_id}/thread-pull-rules/{channel_id}"),
                ("GET", "/api/v1/guilds/{guild_id}/thread-pulls"),
                ("GET", "/api/v1/broadcast/channels"),
                ("PUT", "/api/v1/broadcast/channels"),
                ("POST", "/api/v1/messages"),
                ("POST", "/api/v1/sync"),
                ("POST", "/api/v1/ingest/challenges"),
                ("GET", "/api/v1/watcher/hold"),
                ("POST", "/api/v1/watcher/hold"),
            },
        )
        self.assertFalse(hasattr(app.state, "server"))


if __name__ == "__main__":
    unittest.main()
