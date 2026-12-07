"""Authenticated local Control API, created around the live bot without starting Discord work.

Routes that touch the store are async on purpose: sqlite3 connections are thread affine,
and the bot creates them on its event-loop thread.
"""
import base64
import binascii
import hashlib
import hmac
import json
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .archive import atomic_write, component
from .contracts import AlarmConfig, Payload, PullConfig
from .migrations import SCHEMA_VERSION
from .pull import PullPlan

DEFAULT_CODES = {400: "bad_request", 403: "forbidden", 404: "not_found", 405: "method_not_allowed",
                 409: "conflict", 422: "invalid_request", 500: "internal_error", 503: "unavailable"}


class BundleFile(Payload):
    name: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    size: int = Field(ge=0)
    content_b64: str | None = None


class BundleChallenge(Payload):
    category: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    files: list[BundleFile] = Field(default_factory=list, max_length=200)


class ChallengeBundle(Payload):
    schema_version: Literal["ctf-archive-bot/challenge-bundle@1"] = Field(alias="schema")
    event: str = Field(min_length=1, max_length=200)
    challenges: list[BundleChallenge] = Field(default_factory=list, max_length=200)


class Skipped(Exception):
    """A challenge cannot be written; the reason is reported back to the caller."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _fail(status, code, detail=""):
    return HTTPException(status_code=status, detail={"error": code, "detail": detail})


def _envelope(status, detail, headers=None):
    if isinstance(detail, dict) and "error" in detail:
        body = {"error": str(detail["error"]), "detail": str(detail.get("detail", ""))}
    else:
        body = {"error": DEFAULT_CODES.get(status, "error"), "detail": str(detail)}
    return JSONResponse(status_code=status, content=body, headers=headers)


def _validation_detail(exc):
    parts = []
    for error in exc.errors()[:3]:
        where = ".".join(str(item) for item in error.get("loc", ()) if item != "body")
        message = str(error.get("msg", "invalid value"))
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts) or "Invalid request"


def _json_list(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "event"


def _artifact_name(value):
    if not value:
        return None
    return Path(str(value)).name or None


def _job_view(job):
    return {"id": job.id, "kind": job.kind, "state": job.state, "progress": job.progress,
            "total": job.total, "error": job.error, "created_at": job.created_at,
            "started_at": job.started_at, "finished_at": job.finished_at,
            "artifact": _artifact_name(job.artifact)}


def _alarm_view(alarm):
    return {"id": alarm.id, "channel": alarm.channel, "event_slug": alarm.event_slug,
            "event_name": alarm.event_name, "start_at": alarm.start_at, "end_at": alarm.end_at,
            "ctftime_id": alarm.ctftime_id, "offsets": _json_list(alarm.offsets),
            "mention": alarm.mention, "sync_event": bool(alarm.sync_event),
            "auto_crawl": bool(alarm.auto_crawl), "state": alarm.state,
            "created_at": alarm.created_at}


def _token(request):
    settings = getattr(request.app.state.bot, "settings", None)
    token = str(getattr(settings, "api_token", "") or "").strip()
    if not token:
        raise _fail(503, "api_token_missing", "set CTF_ARCHIVE_BOT_API_TOKEN to serve the control API")
    return token


async def _require_token(request: Request):
    token = _token(request)
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied = supplied.strip()
    if scheme.lower() != "bearer" or not supplied or not hmac.compare_digest(
            supplied.encode("utf-8"), token.encode("utf-8")):
        raise _fail(401, "unauthorized", "a Bearer token is required")


async def _require_signature(request: Request):
    token = _token(request)
    body = await request.body()
    scheme, _, supplied = request.headers.get("x-ctf-signature", "").partition("=")
    expected = hmac.new(token.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if scheme.lower() != "sha256" or not supplied.strip() or not hmac.compare_digest(
            supplied.strip().lower().encode("utf-8"), expected.encode("utf-8")):
        raise _fail(401, "bad_signature", "X-CTF-Signature must be sha256=<hex> over the raw body")
    return body


def _stage(challenge, folder, name):
    folder.mkdir(parents=True, exist_ok=False)
    text = challenge.description or f"# {name}\n"
    atomic_write(folder / "README.md", text.encode("utf-8"))
    seen = set()
    for item in challenge.files:
        try:
            filename = component(item.name)
        except ValueError:
            raise Skipped("invalid_name") from None
        if filename == "README.md" or filename in seen:
            raise Skipped("invalid_name")
        seen.add(filename)
        if item.content_b64 is None:
            raise Skipped("missing_content")
        try:
            data = base64.b64decode(item.content_b64, validate=True)
        except (binascii.Error, ValueError):
            raise Skipped("bad_content") from None
        if hashlib.sha256(data).hexdigest() != item.sha256.lower():
            raise Skipped("sha256_mismatch")
        atomic_write(folder / filename, data)


def _ingest(settings, bundle):
    archive, runtime = Path(settings.archive), Path(settings.runtime)
    try:
        event = component(bundle.event)
    except ValueError as exc:
        raise _fail(422, "invalid_bundle", str(exc)) from None
    written, skipped = 0, []
    for challenge in bundle.challenges:
        try:
            category, name = component(challenge.category), component(challenge.name)
        except ValueError:
            skipped.append({"category": challenge.category, "name": challenge.name,
                            "reason": "invalid_name"})
            continue
        target = archive / event / category / name
        if target.exists():
            skipped.append({"category": category, "name": name, "reason": "exists"})
            continue
        staging = runtime / "ingest" / uuid.uuid4().hex
        try:
            _stage(challenge, staging, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(target)
        except Skipped as exc:
            skipped.append({"category": category, "name": name, "reason": exc.reason})
        except FileExistsError:
            skipped.append({"category": category, "name": name, "reason": "exists"})
        except OSError:
            skipped.append({"category": category, "name": name, "reason": "write_failed"})
        else:
            written += 1
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return {"written": written, "skipped": skipped}


def create_app(bot):
    """Build the Control API around a live bot. Starting and stopping the server stays with the caller."""
    app = FastAPI(title="ctf-archive-bot control API")
    app.state.bot = bot
    api = APIRouter(prefix="/api/v1", dependencies=[Depends(_require_token)])

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return _envelope(exc.status_code, exc.detail, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse(status_code=422, content={"error": "invalid_request",
                                                      "detail": _validation_detail(exc)})

    def guild_or_fail():
        guilds = getattr(bot, "guilds", None) or []
        if not guilds:
            raise _fail(503, "guild_unavailable", "the bot is not connected to a server")
        return guilds[0]

    @app.get("/health")
    async def health():
        jobs = bot.store.recent_jobs(50)
        return {"status": "ok", "online": bool(getattr(bot, "online", False)),
                "schema": SCHEMA_VERSION,
                "thread_log": bool(getattr(bot.settings, "thread_log", False)),
                "queued_pulls": sum(1 for job in jobs
                                    if job.kind == "pull" and job.state in {"queued", "running"})}

    @api.post("/pull", status_code=202)
    async def queue_pull(config: PullConfig):
        guild = guild_or_fail()
        plan = PullPlan(event=config.event, guild=guild.id, channel=None, thread=None,
                        members=list(config.members), categories=config.categories or ["*"],
                        scope=config.scope or "unfinished", mode="now", preset=config.preset or "")
        try:
            plan.entries = bot.pulls.resolve(guild, plan)
        except ValueError as exc:
            raise _fail(409, "pull_unavailable", str(exc)[:300]) from None
        if not plan.entries:
            raise _fail(409, "no_matches", "no challenge threads match this filter")
        job_id = await bot.pulls.queue.enqueue(plan, actor=0)
        return {"job_id": job_id, "entries": len(plan.entries)}

    @api.get("/pull/{job_id}")
    async def pull_status(job_id: str):
        job = bot.store.job(job_id)
        if job is None:
            raise _fail(404, "job_not_found", "no job with that id")
        return _job_view(job)

    @api.get("/alarms")
    async def list_alarms():
        guilds = getattr(bot, "guilds", None) or []
        alarms = bot.store.alarms(guilds[0].id) if guilds else []
        return {"alarms": [_alarm_view(alarm) for alarm in alarms]}

    @api.post("/alarms", status_code=201)
    async def create_alarm(config: AlarmConfig):
        if config.start_at <= int(time.time()):
            raise _fail(400, "start_at_in_past", "start_at must be in the future")
        guild = guild_or_fail()
        alarm_id = uuid.uuid4().hex[:12]
        bot.store.add_alarm(alarm_id, guild.id, config.channel, _slug(config.name), config.name,
                            config.start_at, config.end_at, config.ctftime_id,
                            json.dumps(config.offsets), config.mention, config.sync_event,
                            config.auto_crawl, 0)
        return {"alarm_id": alarm_id}

    @api.get("/archives")
    async def list_archives(limit: int = 20):
        limit = max(1, min(limit, 200))
        return {"jobs": [_job_view(job) for job in bot.store.recent_jobs(limit)]}

    @api.get("/archives/{job_id}/download")
    async def download_archive(job_id: str):
        job = bot.store.job(job_id)
        if job is None:
            raise _fail(404, "job_not_found", "no job with that id")
        if not job.artifact:
            raise _fail(404, "artifact_missing", "this job has no artifact")
        runtime = Path(bot.settings.runtime).resolve()
        path = Path(job.artifact)
        resolved = (path if path.is_absolute() else runtime / path).resolve()
        if resolved != runtime and runtime not in resolved.parents:
            raise _fail(403, "forbidden_path", "the artifact is outside the runtime directory")
        if not resolved.is_file():
            raise _fail(404, "artifact_missing", "the artifact is gone")
        return FileResponse(resolved, filename=resolved.name, media_type="application/octet-stream")

    @api.post("/ingest/challenges", status_code=202)
    def ingest_challenges(raw: bytes = Depends(_require_signature)):
        try:
            bundle = ChallengeBundle.model_validate_json(raw)
        except ValidationError as exc:
            raise _fail(422, "invalid_bundle", _validation_detail(exc)) from None
        return _ingest(bot.settings, bundle)

    app.include_router(api)
    return app
