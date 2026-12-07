import base64
import hashlib
import hmac
import json
import shutil
import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from ctf_archive_bot.api import create_app
from ctf_archive_bot.migrations import SCHEMA_VERSION
from ctf_archive_bot.state import Store

SCHEMA = "ctf-archive-bot/challenge-bundle@1"


def signature(body, token="secret"):
    return "sha256=" + hmac.new(token.encode(), body, hashlib.sha256).hexdigest()


def bundle(description="Solve the challenge", content=b"\x00\x01payload\xff",
           sha256=None, category="misc", name="warmup"):
    return {
        "schema": SCHEMA,
        "event": "4-example",
        "challenges": [{
            "category": category,
            "name": name,
            "description": description,
            "files": [{"name": "handout.bin", "size": len(content),
                       "sha256": sha256 or hashlib.sha256(content).hexdigest(),
                       "content_b64": base64.b64encode(content).decode()}],
        }],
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
        self.queue = SimpleNamespace(enqueue=AsyncMock(return_value="job123"))
        self.pulls = SimpleNamespace(queue=self.queue, resolve=MagicMock(return_value=list(self.entries)))
        self.settings = SimpleNamespace(api_token="secret", runtime=self.root,
                                        archive=self.root / "archive")
        self.bot = SimpleNamespace(settings=self.settings, store=self.store, guilds=[self.guild],
                                   pulls=self.pulls, publisher=SimpleNamespace(current="4-example"),
                                   online=True)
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
        self.assertEqual(response.json(), {"status": "ok", "online": True, "schema": SCHEMA_VERSION,
                                           "thread_log": False, "queued_pulls": 0})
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
        self.settings.api_token = ""
        client = self.build_client()
        response = client.get("/api/v1/alarms", headers=self.auth)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "api_token_missing")
        self.assertEqual(client.get("/health").status_code, 200)

    def test_invalid_body_uses_the_error_envelope(self):
        response = self.client.post("/api/v1/pull", json={"event": "4-example", "bogus": 1},
                                    headers=self.auth)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"], "invalid_request")

    # --- pull ------------------------------------------------------------
    def test_pull_queues_a_job(self):
        response = self.client.post("/api/v1/pull", json={"event": "4-example", "members": [5]},
                                    headers=self.auth)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"job_id": "job123", "entries": 1})
        plan = self.queue.enqueue.await_args.args[0]
        self.assertEqual((plan.event, plan.guild, plan.channel, plan.thread), ("4-example", 1, None, None))
        self.assertEqual((plan.members, plan.categories, plan.scope, plan.mode, plan.preset),
                         ([5], ["*"], "unfinished", "now", ""))
        self.assertEqual(plan.entries, self.entries)
        self.assertEqual(self.queue.enqueue.await_args.kwargs, {"actor": 0})
        self.pulls.resolve.assert_called_once()
        self.assertEqual(self.pulls.resolve.call_args.args[1], plan)

    def test_pull_rejects_an_empty_resolution(self):
        self.pulls.resolve.return_value = []
        response = self.client.post("/api/v1/pull", json={"event": "4-example", "members": [5]},
                                    headers=self.auth)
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
        payload = {"name": "Example CTF 2026", "start_at": start, "end_at": start + 7200,
                   "channel": 2, "offsets": [0, 3600], "ctftime_id": "1234",
                   "mention": "<@&5>", "sync_event": True}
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
        response = self.client.post("/api/v1/alarms", headers=self.auth,
                                    json={"name": "Late", "start_at": int(time.time()) - 60, "channel": 2})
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
        self.assertEqual(set(body["jobs"][0]) - {"error", "started_at"},
                         {"id", "kind", "state", "progress", "total", "created_at",
                          "finished_at", "artifact"})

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
        self.assertEqual(self.client.get("/api/v1/archives/nope/download",
                                         headers=self.auth).json()["error"], "job_not_found")
        response = self.client.get("/api/v1/archives/job-gone/download", headers=self.auth)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "artifact_missing")

    # --- ingest ----------------------------------------------------------
    def test_ingest_writes_the_challenge(self):
        payload = bundle()
        body = json.dumps(payload).encode()
        response = self.client.post("/api/v1/ingest/challenges", content=body,
                                    headers={"Authorization": "Bearer secret",
                                             "X-CTF-Signature": signature(body),
                                             "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"written": 1, "skipped": []})
        folder = self.root / "archive" / "4-example" / "misc" / "warmup"
        self.assertEqual((folder / "README.md").read_text(), "Solve the challenge")
        self.assertEqual((folder / "handout.bin").read_bytes(), b"\x00\x01payload\xff")

    def test_ingest_without_a_description_writes_a_heading(self):
        payload = bundle(description=None, name="fallback")
        body = json.dumps(payload).encode()
        response = self.client.post("/api/v1/ingest/challenges", content=body,
                                    headers={"Authorization": "Bearer secret",
                                             "X-CTF-Signature": signature(body)})
        self.assertEqual(response.status_code, 202)
        folder = self.root / "archive" / "4-example" / "misc" / "fallback"
        self.assertEqual((folder / "README.md").read_text(), "# fallback\n")

    def test_ingest_rejects_a_bad_signature(self):
        payload = bundle()
        body = json.dumps(payload).encode()
        for header in ("sha256=" + "0" * 64, "sha256=deadbeef", "bearer abc"):
            response = self.client.post("/api/v1/ingest/challenges", content=body,
                                        headers={"Authorization": "Bearer secret",
                                                 "X-CTF-Signature": header})
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"], "bad_signature")
        unsigned = self.client.post("/api/v1/ingest/challenges", content=body,
                                    headers={"Authorization": "Bearer secret"})
        self.assertEqual(unsigned.status_code, 401)
        self.assertEqual(unsigned.json()["error"], "bad_signature")
        self.assertFalse((self.root / "archive").exists())

    def test_ingest_requires_the_bearer_token_too(self):
        body = json.dumps(bundle()).encode()
        response = self.client.post("/api/v1/ingest/challenges", content=body,
                                    headers={"X-CTF-Signature": signature(body)})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "unauthorized")

    def test_ingest_skips_a_sha256_mismatch_without_creating_the_folder(self):
        response = self.post_bundle(bundle(sha256="0" * 64))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {"written": 0, "skipped": [
            {"category": "misc", "name": "warmup", "reason": "sha256_mismatch"}]})
        self.assertFalse((self.root / "archive" / "4-example" / "misc" / "warmup").exists())
        staging = self.root / "ingest"
        self.assertFalse(staging.exists() and any(staging.iterdir()))

    def test_ingest_reports_an_existing_folder(self):
        first = self.post_bundle(bundle())
        self.assertEqual(first.json(), {"written": 1, "skipped": []})
        second = self.post_bundle(bundle())
        self.assertEqual(second.status_code, 202)
        self.assertEqual(second.json(), {"written": 0, "skipped": [
            {"category": "misc", "name": "warmup", "reason": "exists"}]})

    def test_ingest_skips_a_path_traversal_name(self):
        response = self.post_bundle(bundle(category="../escape"))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["written"], 0)
        self.assertEqual(response.json()["skipped"], [
            {"category": "../escape", "name": "warmup", "reason": "invalid_name"}])
        self.assertFalse((self.root / "archive").exists())

    def test_ingest_rejects_a_foreign_schema(self):
        payload = bundle()
        payload["schema"] = "ctf-archive-bot/challenge-bundle@2"
        response = self.post_bundle(payload)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"], "invalid_bundle")


class RouteTests(unittest.TestCase):
    def test_routes_are_exactly_the_contract(self):
        app = create_app(SimpleNamespace(settings=SimpleNamespace(api_token="secret")))
        routes = {(method.upper(), path) for path, item in app.openapi()["paths"].items()
                  for method in item}
        self.assertEqual(routes, {
            ("GET", "/health"),
            ("POST", "/api/v1/pull"), ("GET", "/api/v1/pull/{job_id}"),
            ("GET", "/api/v1/alarms"), ("POST", "/api/v1/alarms"),
            ("GET", "/api/v1/archives"),
            ("GET", "/api/v1/archives/{job_id}/download"),
            ("POST", "/api/v1/ingest/challenges"),
        })
        self.assertFalse(hasattr(app.state, "server"))


if __name__ == "__main__":
    unittest.main()
