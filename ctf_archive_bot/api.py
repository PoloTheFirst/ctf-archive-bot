"""Authenticated local Control API, created around the live bot without starting Discord work.

Routes that touch the store are async on purpose: sqlite3 connections are thread affine,
and the bot creates them on its event-loop thread.
"""

import asyncio
import base64
import binascii
import collections
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import shutil
import sqlite3
import tarfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import discord
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .alarms import end_alarm
from .archive import Handout, atomic_write, challenge_id, children, component, events
from .contracts import (
    MAX_ATTACHMENT_BYTES,
    MAX_CHALLENGE_BODY_BYTES,
    AlarmConfig,
    AlarmUpdate,
    BroadcastChannels,
    ChallengeThreadConfig,
    ChannelConfig,
    DownloadConfig,
    MessageConfig,
    Payload,
    PullConfig,
    ThreadMembersConfig,
    ThreadPullRuleConfig,
    WatcherHoldConfig,
)
from .discord_sync import (
    active_auto_pull_rule,
    challenge_card,
    create_public_thread,
    enroll_thread_members,
    thread_title,
)
from .migrations import SCHEMA_VERSION
from .pull import PullPlan, eta_seconds
from .version import API_VERSION, VERSION_CODE, __version__
from .watch import hold_state, record_hold

DEFAULT_CODES = {
    400: "bad_request",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    411: "length_required",
    413: "request_too_large",
    422: "invalid_request",
    500: "internal_error",
    502: "bad_gateway",
    503: "unavailable",
}

BOT_UNIT = "ctf-archive-bot.service"
THREAD_CAP = 1000
THREADS_CAP = 500
TICKET_TTL = 300
CHANNEL_NAME_CAP = 90
CHANNEL_TOPIC = "ctf-archive/competition/"
BINDABLE_TYPES = {"text", "news", "announcement", "forum"}
BROADCAST_TYPES = {"text", "news", "announcement"}
CHALLENGE_TYPES = {"text", "news", "announcement"}
CHALLENGE_PATH = re.compile(r"/guilds/[^/]+/channels/[^/]+/challenge-threads/?$")
DEFAULT_FILE_LIMIT = 10 * 1024 * 1024
STARTER_FILE_CAP = 10
log = logging.getLogger(__name__)
CAPABILITIES = (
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
)
BROADCAST_LIMIT = 10
BROADCAST_WINDOW = 60
MEMBER_TTL = 300
MEMBER_TIMEOUT = 20
MASS_MENTIONS = ("@everyone", "@here")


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


def _iso(stamp):
    return datetime.fromtimestamp(int(stamp), tz=UTC).isoformat()


def _asset_url(asset):
    url = getattr(asset, "url", None)
    return url if isinstance(url, str) and url else None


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
    return {
        "id": job.id,
        "kind": job.kind,
        "state": job.state,
        "progress": job.progress,
        "total": job.total,
        "error": job.error,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "artifact": _artifact_name(job.artifact),
        "artifact_sha256": job.artifact_sha256,
        "artifact_bytes": job.artifact_bytes,
    }


def _alarm_view(alarm):
    return {
        "id": alarm.id,
        "channel": alarm.channel,
        "event_slug": alarm.event_slug,
        "event_name": alarm.event_name,
        "start_at": alarm.start_at,
        "end_at": alarm.end_at,
        "ctftime_id": alarm.ctftime_id,
        "offsets": _json_list(alarm.offsets),
        "mention": alarm.mention,
        "sync_event": bool(alarm.sync_event),
        "auto_crawl": bool(alarm.auto_crawl),
        "state": alarm.state,
        "created_at": alarm.created_at,
    }


class TicketBook:
    """One-shot download tickets, bound to a job id and bounded by a TTL."""

    def __init__(self, ttl=TICKET_TTL):
        self.ttl = int(ttl)
        self.tickets = {}

    def prune(self, now=None):
        stamp = int(time.time() if now is None else now)
        for ticket, (_, expires) in list(self.tickets.items()):
            if expires <= stamp:
                self.tickets.pop(ticket, None)

    def mint(self, job_id, now=None):
        stamp = int(time.time() if now is None else now)
        self.prune(stamp)
        ticket = secrets.token_urlsafe(32)
        self.tickets[ticket] = (str(job_id), stamp + self.ttl)
        return ticket, stamp + self.ttl

    def redeem(self, ticket, job_id, now=None):
        stamp = int(time.time() if now is None else now)
        entry = self.tickets.get(ticket)
        if entry is None:
            return False
        bound, expires = entry
        if expires <= stamp:
            self.tickets.pop(ticket, None)
            return False
        if bound != str(job_id):
            return False
        self.tickets.pop(ticket, None)
        return True


def _caller_authenticated(request):
    settings = getattr(request.app.state.bot, "settings", None)
    bearer = str(getattr(settings, "control_credential", "") or "").strip()
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied = supplied.strip()
    return (
        bool(bearer)
        and scheme.lower() == "bearer"
        and hmac.compare_digest(supplied.encode("utf-8"), bearer.encode("utf-8"))
    )


def _thread_usage(bot):
    active = 0
    guilds = getattr(bot, "guilds", None) or []
    try:
        channels = bot.store.channels(guilds[0].id, getattr(bot, "first_number", 0)) if guilds else {}
        active = sum(len(bot.store.tracked_threads(parent)) for parent in channels.values())
    except (AttributeError, TypeError, ValueError, sqlite3.Error):
        active = 0
    active = min(active, THREAD_CAP)
    return {"active": active, "cap": THREAD_CAP, "headroom": max(0, THREAD_CAP - active)}


def _health_snapshot(bot, authenticated):
    watcher = getattr(bot, "watcher", None)
    raw = {}
    if watcher is not None and hasattr(watcher, "snapshot"):
        raw = dict(watcher.snapshot())
    online = bool(raw.get("online", getattr(bot, "online", False)))
    thread_status = getattr(bot, "thread_status", None)
    snapshot = {
        "online": online,
        "updated": int(raw.get("updated") or time.time()),
        "watcher": str(raw.get("watcher", "") or ""),
        "pending": int(raw.get("pending") or 0),
        "last_scan": int(raw.get("last_scan") or 0),
        "competition": str(raw.get("competition", "") or ""),
        "channel_url": raw.get("channel_url") if authenticated else None,
        "last_thread_scan": int(getattr(thread_status, "last_scan", 0) or 0),
        "unbound": [str(name) for name in raw.get("unbound") or ()],
        "unit": {"name": BOT_UNIT, "active": online},
    }
    if authenticated:
        snapshot["archive"] = raw.get("archive")
    return snapshot


def _type_name(value):
    return str(getattr(value, "name", None) or value)


def _archive_categories(bot):
    """The archive tree's own vocabulary: categories that hold at least one challenge."""
    root = getattr(bot, "archive", None)
    if root is None:
        raise ValueError("the archive directory is unavailable")
    root = Path(root)
    if not root.is_dir():
        raise ValueError("the archive directory is unavailable")
    grouped: dict[str, list[str]] = {}
    for event in events(root, int(getattr(bot, "first_number", 0) or 0)):
        names = [category.name for category in children(event) if children(category)]
        if names:
            grouped[event.name] = names
    return {event: sorted(names, key=str.casefold) for event, names in sorted(grouped.items())}


def _catalog_categories(bot):
    """The cached catalog walk; only used when the archive cannot be read."""
    catalog = getattr(getattr(bot, "pulls", None), "catalog", None)
    if catalog is None:
        return {}
    try:
        entries = catalog() or {}
    except Exception:  # a missing or malformed catalog must not take the metadata route down
        return {}
    grouped: dict[str, set[str]] = {}
    for key in entries:
        try:
            event, category = str(key[0]), str(key[1])
        except (IndexError, KeyError, TypeError):
            continue
        if event and category:
            grouped.setdefault(event, set()).add(category)
    return {event: sorted(names, key=str.casefold) for event, names in sorted(grouped.items())}


def _challenge_categories(bot):
    """Challenge categories grouped by event, read from disk so the console never sees stale ones."""
    try:
        return _archive_categories(bot)
    except (OSError, TypeError, ValueError):
        return _catalog_categories(bot)


async def _guild_threads(guild, cap=THREADS_CAP):
    """Challenge threads from the forum caches plus the guild's active threads, deduplicated."""
    seen: dict[int, Any] = {}
    for channel in getattr(guild, "channels", None) or []:
        if _type_name(getattr(channel, "type", "")) != "forum":
            continue
        cached = list(getattr(channel, "threads", None) or [])
        if cached:
            for thread in cached:
                seen.setdefault(int(thread.id), thread)
            continue
        archived = getattr(channel, "archived_threads", None)
        if not callable(archived):
            continue
        try:
            async for thread in archived(limit=cap):
                seen.setdefault(int(thread.id), thread)
        except (discord.HTTPException, AttributeError, TypeError):
            continue
    for thread in getattr(guild, "threads", None) or []:
        seen.setdefault(int(thread.id), thread)
    rows = sorted(seen.values(), key=lambda thread: str(getattr(thread, "name", "")).casefold())
    return (
        [
            {
                "id": int(thread.id),
                "name": str(getattr(thread, "name", "")),
                "parent_id": int(getattr(thread, "parent_id", 0) or 0),
                "archived": bool(getattr(thread, "archived", False)),
            }
            for thread in rows[:cap]
        ],
        len(rows) > cap,
    )


async def _channel_threads(channel, guild, include_archived):
    """Active threads in one channel, plus its public archived threads when asked."""
    me = getattr(guild, "me", None)
    permissions = getattr(channel, "permissions_for", None)
    if me is not None and callable(permissions):
        allowed = permissions(me)
        if not bool(getattr(allowed, "view_channel", True)):
            raise _fail(403, "channel_forbidden", "the bot cannot view that channel")
        if include_archived and not bool(getattr(allowed, "read_message_history", True)):
            raise _fail(403, "threads_forbidden", "listing archived threads needs Read Message History")
    parent = int(channel.id)
    seen = {}
    try:
        active = await guild.active_threads()
    except discord.Forbidden:
        raise _fail(403, "threads_forbidden", "the bot cannot read this server's threads") from None
    except (discord.HTTPException, discord.InvalidData) as exc:
        raise _fail(
            502, "threads_unavailable", f"Discord refused the active threads: {str(exc)[:200]}"
        ) from None
    for thread in active or []:
        if int(getattr(thread, "parent_id", 0) or 0) == parent:
            seen[int(thread.id)] = thread
    if include_archived:
        archived = getattr(channel, "archived_threads", None)
        if callable(archived):
            try:
                async for thread in archived(limit=THREADS_CAP + 1):
                    seen.setdefault(int(thread.id), thread)
            except discord.Forbidden:
                raise _fail(
                    403, "threads_forbidden", "listing archived threads needs Read Message History"
                ) from None
            except (discord.HTTPException, discord.InvalidData) as exc:
                raise _fail(
                    502, "threads_unavailable", f"Discord refused the archived threads: {str(exc)[:200]}"
                ) from None
    rows = sorted(
        seen.values(),
        key=lambda thread: (str(getattr(thread, "name", "")).casefold(), int(getattr(thread, "id", 0) or 0)),
    )
    return (
        [
            {
                "id": str(thread.id),
                "name": str(getattr(thread, "name", "")),
                "parent_id": str(getattr(thread, "parent_id", 0) or 0),
                "archived": bool(getattr(thread, "archived", False)),
            }
            for thread in rows[:THREADS_CAP]
        ],
        len(rows) > THREADS_CAP,
    )


async def _discord_metadata(bot, guild, limit, query, offset=0):
    channels = list(getattr(guild, "channels", None) or [])
    categories = list(getattr(guild, "categories", None) or [])
    if not categories:
        categories = [
            channel for channel in channels if _type_name(getattr(channel, "type", "")) == "category"
        ]
    rows = [
        {
            "id": int(channel.id),
            "name": str(getattr(channel, "name", "")),
            "type": _type_name(getattr(channel, "type", "")),
            "parent_id": getattr(channel, "parent_id", None),
            "position": int(getattr(channel, "position", 0) or 0),
        }
        for channel in channels
    ]
    category_rows = [
        {
            "id": int(channel.id),
            "name": str(getattr(channel, "name", "")),
            "position": int(getattr(channel, "position", 0) or 0),
        }
        for channel in categories
    ]
    roles = [
        {
            "id": int(role.id),
            "name": str(getattr(role, "name", "")),
            "color": int(getattr(role, "color", 0) or 0),
        }
        for role in (getattr(guild, "roles", None) or [])
    ]
    needle = (query or "").strip().lower()
    members = []
    for member in getattr(guild, "members", None) or []:
        name = str(getattr(member, "display_name", None) or getattr(member, "name", ""))
        if needle and needle not in name.lower():
            continue
        members.append(
            {"id": int(member.id), "display_name": name, "bot": bool(getattr(member, "bot", False))}
        )
    page = members[offset : offset + limit]
    threads, threads_truncated = await _guild_threads(guild)
    return {
        "guild_id": str(guild.id),
        "channels": rows,
        "categories": category_rows,
        "roles": roles,
        "members": page,
        "challenge_categories": _challenge_categories(bot),
        "threads": threads,
        "threads_truncated": threads_truncated,
        "truncated": offset + len(page) < len(members),
    }


def _artifact_path(bot, job):
    if not job.artifact:
        raise _fail(404, "artifact_missing", "this job has no artifact")
    runtime = Path(bot.settings.runtime).resolve()
    path = Path(job.artifact)
    resolved = (path if path.is_absolute() else runtime / path).resolve()
    if resolved != runtime and runtime not in resolved.parents:
        raise _fail(403, "forbidden_path", "the artifact is outside the runtime directory")
    if not resolved.is_file():
        raise _fail(404, "artifact_missing", "the artifact is gone")
    return resolved


def _read_manifest(path):
    try:
        with tarfile.open(path, "r:gz") as archive:
            for name in archive.getnames():
                if name == "manifest.json" or name.endswith("/manifest.json"):
                    member = archive.extractfile(name)
                    if member is None:
                        return None
                    return json.loads(member.read().decode("utf-8"))
    except (OSError, tarfile.TarError, ValueError):
        return None
    return None


async def _run_sync(bot, job_id, runner):
    store = bot.store
    store.update_job(job_id, state="running", started_at=int(time.time()))
    try:
        await runner()
    except Exception as error:
        store.update_job(job_id, state="failed", error=str(error)[:500], finished_at=int(time.time()))
        return
    store.update_job(job_id, state="done", progress=1, total=1, finished_at=int(time.time()))


def _token(request):
    settings = getattr(request.app.state.bot, "settings", None)
    bearer = str(getattr(settings, "control_credential", "") or "").strip()
    if not bearer:
        raise _fail(503, "api_token_missing", "set CTF_ARCHIVE_BOT_API_TOKEN to serve the control API")
    return bearer


async def _require_token(request: Request):
    bearer = _token(request)
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    supplied = supplied.strip()
    if (
        scheme.lower() != "bearer"
        or not supplied
        or not hmac.compare_digest(supplied.encode("utf-8"), bearer.encode("utf-8"))
    ):
        raise _fail(401, "unauthorized", "a Bearer token is required")


async def _require_signature(request: Request):
    bearer = _token(request)
    body = await request.body()
    scheme, _, supplied = request.headers.get("x-ctf-signature", "").partition("=")
    expected = hmac.new(bearer.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if (
        scheme.lower() != "sha256"
        or not supplied.strip()
        or not hmac.compare_digest(supplied.strip().lower().encode("utf-8"), expected.encode("utf-8"))
    ):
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
            skipped.append({"category": challenge.category, "name": challenge.name, "reason": "invalid_name"})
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


def _broadcast_channels(bot):
    """The effective allow-list and where it came from; every route reads the list here."""
    stored = bot.store.setting("broadcast_channels")
    if stored is not None:
        return (tuple(item for item in _json_list(stored) if isinstance(item, int) and item > 0), "settings")
    fallback = tuple(int(item) for item in getattr(bot.settings, "broadcast_channels", ()))
    return fallback, ("env" if fallback else "none")


def _guild_channels(guild):
    """Every channel this guild currently exposes, keyed by id."""
    return {
        int(channel.id): channel
        for channel in getattr(guild, "channels", None) or []
        if getattr(channel, "id", None) is not None
    }


def _file_limit(guild):
    """Discord's per-file upload limit for this guild, with a conservative fallback."""
    try:
        value = int(getattr(guild, "filesize_limit", 0) or 0)
    except (TypeError, ValueError):
        value = 0
    return value or DEFAULT_FILE_LIMIT


def _challenge_channel(channel, guild):
    """A channel a challenge starter post and its public thread can be created in."""
    if _type_name(getattr(channel, "type", "")) not in CHALLENGE_TYPES:
        return False
    me = getattr(guild, "me", None)
    permissions = getattr(channel, "permissions_for", None)
    if me is None or not callable(permissions):
        return False
    allowed = permissions(me)
    return bool(
        getattr(allowed, "view_channel", False)
        and getattr(allowed, "send_messages", False)
        and getattr(allowed, "send_messages_in_threads", False)
        and getattr(allowed, "create_public_threads", False)
    )


def _keyed_lock(state, key):
    """One asyncio lock per Discord target so concurrent calls cannot duplicate work."""
    locks = getattr(state, "thread_locks", None)
    if locks is None:
        locks = state.thread_locks = {}
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    return lock


async def _thread_named(guild, channel, name):
    """An active or archived thread in this channel with the legacy title, beyond any UI cap."""
    parent = int(channel.id)
    active = getattr(guild, "active_threads", None)
    if callable(active):
        try:
            threads = await active()
        except discord.Forbidden:
            raise _fail(403, "threads_forbidden", "the bot cannot read this server's threads") from None
        except (discord.HTTPException, discord.InvalidData) as exc:
            raise _fail(
                502, "threads_unavailable", f"Discord refused the active threads: {str(exc)[:200]}"
            ) from None
        for thread in threads or []:
            if (
                int(getattr(thread, "parent_id", 0) or 0) == parent
                and str(getattr(thread, "name", "")) == name
            ):
                return thread
    archived = getattr(channel, "archived_threads", None)
    if not callable(archived):
        return None
    try:
        async for thread in archived(limit=None):
            if str(getattr(thread, "name", "")) == name:
                return thread
    except discord.Forbidden:
        raise _fail(
            403, "threads_forbidden", "matching archived threads needs Read Message History"
        ) from None
    except (discord.HTTPException, discord.InvalidData) as exc:
        raise _fail(
            502, "threads_unavailable", f"Discord refused the archived threads: {str(exc)[:200]}"
        ) from None
    return None


async def _thread_by_id(guild, thread_id):
    """One thread of this guild, whether cached or fetched from Discord."""
    try:
        ident = int(thread_id)
    except (TypeError, ValueError):
        raise _fail(404, "thread_not_found", "the guild has no thread with that id") from None
    if ident <= 0:
        raise _fail(404, "thread_not_found", "the guild has no thread with that id")
    getter = getattr(guild, "get_thread", None)
    thread = getter(ident) if callable(getter) else None
    if thread is None:
        fetch = getattr(guild, "fetch_channel", None)
        if callable(fetch):
            try:
                thread = await fetch(ident)
            except discord.NotFound:
                raise _fail(404, "thread_not_found", "the guild has no thread with that id") from None
            except discord.Forbidden:
                raise _fail(403, "threads_forbidden", "the bot cannot read that thread") from None
            except (discord.HTTPException, discord.InvalidData) as exc:
                raise _fail(
                    502, "threads_unavailable", f"Discord refused the thread: {str(exc)[:200]}"
                ) from None
    if thread is None:
        raise _fail(404, "thread_not_found", "the guild has no thread with that id")
    owner = getattr(getattr(thread, "guild", None), "id", None)
    if owner is not None and int(owner) != int(guild.id):
        raise _fail(404, "thread_not_found", "the guild has no thread with that id")
    kind = _type_name(getattr(thread, "type", ""))
    if kind and "thread" not in kind:
        raise _fail(409, "channel_wrong_type", "member pull targets a thread")
    return thread


def _challenge_targets(bot, guild, channel, config):
    """The member ids a starter post enrolls: the explicit list, else the saved enabled rule."""
    if config.member_ids is not None:
        return [int(item) for item in config.member_ids]
    rule = active_auto_pull_rule(bot.store, int(guild.id), int(channel.id))
    if rule is None:
        return []
    return [int(item) for item in _json_list(rule.member_ids)]


async def _post_thread_handouts(thread, handouts, payload, limit, skipped_files):
    """Deliver every handout the starter post could not carry, one file per thread message."""
    for handout in handouts:
        data = payload[handout.name]
        if len(data) > limit:
            skipped_files.append(
                {"name": handout.name, "reason": f"larger than the {limit} byte upload limit"}
            )
            continue
        handle = discord.File(io.BytesIO(data), filename=handout.name)
        try:
            await thread.send(file=handle, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            # One refused file must not stop the rest of the handouts reaching the thread.
            log.warning(
                "Handout %s did not reach thread %s: %s", handout.name, getattr(thread, "id", ""), exc
            )
            skipped_files.append(
                {"name": handout.name, "reason": f"Discord refused the file: {str(exc)[:120]}"}
            )
        finally:
            handle.close()


async def _create_challenge_thread(bot, guild, channel, config):
    """Post the legacy card and its public thread, then hand over the remaining handouts."""
    key = (config.competition, config.category, config.challenge_name)
    name = thread_title(key, "unfinished")
    if config.skip_if_exists:
        existing = await _thread_named(guild, channel, name)
        if existing is not None:
            return {
                "status": "skipped",
                "thread_id": str(getattr(existing, "id", "")),
                "added_count": 0,
                "skipped_count": 0,
                "failed_members": [],
                "skipped_files": [],
            }
    limit = _file_limit(guild)
    if sum(item.byte_size for item in config.attachments) > MAX_ATTACHMENT_BYTES:
        raise _fail(
            413,
            "attachments_too_large",
            f"the attachments may not exceed {MAX_ATTACHMENT_BYTES} raw bytes in total",
        )
    payload = {item.name: item.raw() for item in config.attachments}
    handouts = [
        Handout(item.name, len(payload[item.name]), hashlib.sha256(payload[item.name]).hexdigest())
        for item in config.attachments
    ]
    embed, files, used = challenge_card(
        competition=config.competition,
        category=config.category,
        name=config.challenge_name,
        prompt=config.readme_markdown.strip(),
        raw=config.readme_markdown.encode("utf-8"),
        handouts=handouts,
        read=lambda handout: payload.get(handout.name),
        limit=limit,
        identifier=challenge_id(key),
    )
    skipped_files: list[dict[str, str]] = []
    try:
        if _type_name(getattr(channel, "type", "")) == "forum":
            raise _fail(400, "channel_unsupported", "starter posts need a text or announcement channel")
        message = await channel.send(embed=embed, files=files)
        thread = await create_public_thread(channel, name, message=message)
    except discord.Forbidden:
        raise _fail(403, "thread_forbidden", "the bot cannot post in that channel") from None
    except discord.HTTPException as exc:
        raise _fail(502, "discord_error", f"Discord refused the starter post: {str(exc)[:200]}") from None
    finally:
        for handle in files:
            handle.close()
    await _post_thread_handouts(
        thread, [item for item in handouts if item.name not in used], payload, limit, skipped_files
    )
    targets = _challenge_targets(bot, guild, channel, config)
    added, skipped, failed = 0, 0, []
    if targets:
        try:
            added, skipped, failed = await enroll_thread_members(bot.store, thread, targets)
        except (discord.HTTPException, discord.ClientException) as exc:
            log.warning("Starter thread %s enrolled no members: %s", getattr(thread, "id", ""), exc)
            failed = list(targets)
    bot.store.audit(
        0,
        "challenge_thread.create",
        f"channel:{channel.id}",
        json.dumps(
            {
                "thread_id": str(getattr(thread, "id", "")),
                "title": name,
                "members": [str(item) for item in targets],
                "added_count": added,
            }
        ),
    )
    return {
        "status": "created",
        "thread_id": str(getattr(thread, "id", "")),
        "added_count": added,
        "skipped_count": skipped,
        "failed_members": [str(item) for item in failed],
        "skipped_files": skipped_files,
    }


class _ChallengeBodyLimit:
    """Refuse an oversized challenge JSON body before Starlette buffers it into memory."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _guarded(scope):
        return (
            str(scope.get("type")) == "http"
            and str(scope.get("method", "")).upper() == "POST"
            and CHALLENGE_PATH.search(scope.get("path", "")) is not None
        )

    async def __call__(self, scope, receive, send):
        if not self._guarded(scope):
            return await self.app(scope, receive, send)
        declared = {key.lower(): value for key, value in scope.get("headers") or ()}.get(b"content-length")
        if declared is None:
            return await self._refuse(
                send, 411, "length_required", "challenge requests must declare Content-Length"
            )
        try:
            length = int(declared)
        except ValueError:
            return await self._refuse(send, 400, "invalid_request", "Content-Length is not a number")
        if length < 0:
            return await self._refuse(send, 400, "invalid_request", "Content-Length may not be negative")
        if length > MAX_CHALLENGE_BODY_BYTES:
            return await self._refuse(
                send,
                413,
                "request_too_large",
                f"the JSON body may not exceed {MAX_CHALLENGE_BODY_BYTES} bytes",
            )
        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            body.extend(message.get("body") or b"")
            if len(body) > MAX_CHALLENGE_BODY_BYTES:
                return await self._refuse(
                    send,
                    413,
                    "request_too_large",
                    f"the JSON body may not exceed {MAX_CHALLENGE_BODY_BYTES} bytes",
                )
            if not message.get("more_body", False):
                break
        if len(body) != length:
            return await self._refuse(
                send, 400, "invalid_request", "Content-Length does not match the received body"
            )
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return {"type": "http.request", "body": b"", "more_body": False}
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        return await self.app(scope, replay, send)

    @staticmethod
    async def _refuse(send, status, code, detail):
        body = json.dumps({"error": code, "detail": detail}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _channel_name(event):
    """The channel title Publisher.parent creates; keep the two expressions in step."""
    return re.sub(r"[^\w-]+", "-", event.casefold()).strip("-")[:CHANNEL_NAME_CAP] or "competition"


def _competition_topic(event):
    """The topic tag Publisher.parent writes; keep the two expressions in step."""
    return CHANNEL_TOPIC + hashlib.sha256(event.encode()).hexdigest()


def _anchor_channel(bot, guild, channels):
    anchor = channels.get(int(getattr(bot.settings, "channel_id", 0) or 0))
    if anchor is None:
        current = str(getattr(getattr(bot, "publisher", None), "current", "") or "")
        anchor = channels.get(bot.store.channels(guild.id).get(current))
    return anchor


def _rate_allows(state, now=None, limit=BROADCAST_LIMIT, window=BROADCAST_WINDOW):
    """A coarse per-process guard; one operator cannot outrun ten broadcasts a minute."""
    stamps = getattr(state, "broadcast_stamps", None)
    if stamps is None:
        stamps = state.broadcast_stamps = collections.deque()
    moment = time.monotonic() if now is None else now
    while stamps and moment - stamps[0] >= window:
        stamps.popleft()
    if len(stamps) >= limit:
        return False
    stamps.append(moment)
    return True


def create_app(bot):
    """Build the Control API around a live bot. Starting and stopping the server stays with the caller."""
    app = FastAPI(title="ctf-archive-bot control API")
    app.add_middleware(_ChallengeBodyLimit)
    app.state.bot = bot
    app.state.tickets = TicketBook()
    app.state.tasks = set()
    api = APIRouter(prefix="/api/v1", dependencies=[Depends(_require_token)])

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return _envelope(exc.status_code, exc.detail, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse(
            status_code=422, content={"error": "invalid_request", "detail": _validation_detail(exc)}
        )

    def guild_or_fail():
        guilds = getattr(bot, "guilds", None) or []
        if not guilds:
            raise _fail(503, "guild_unavailable", "the bot is not connected to a server")
        return guilds[0]

    member_cache = app.state.member_cache = {}

    def guild_by_id(raw):
        try:
            wanted = int(raw)
        except (TypeError, ValueError):
            wanted = None
        for guild in getattr(bot, "guilds", None) or []:
            if int(getattr(guild, "id", 0) or 0) == wanted:
                return guild
        raise _fail(404, "guild_not_found", "the bot is not connected to that server")

    def channel_by_id(guild, raw):
        try:
            wanted = int(raw)
        except (TypeError, ValueError):
            wanted = None
        channel = _guild_channels(guild).get(wanted)
        if channel is None:
            raise _fail(404, "channel_not_found", "the guild has no channel with that id")
        return channel

    def thread_capable(channel):
        return _type_name(getattr(channel, "type", "")) in BINDABLE_TYPES

    def rule_view(rule):
        return {
            "guild_id": str(rule.guild),
            "channel_id": str(rule.channel),
            "enabled": bool(rule.enabled),
            "include_invoker": bool(rule.include_invoker),
            "member_ids": [str(item) for item in _json_list(rule.member_ids)],
            "updated_at": _iso(rule.updated_at),
        }

    async def member_rows(guild, refresh=False):
        key = int(guild.id)
        cached = member_cache.get(key)
        if cached and not refresh and time.time() - cached[0] < MEMBER_TTL:
            return cached[1]

        async def roster():
            return [member async for member in guild.fetch_members(limit=None)]

        hint = (
            "enable the Server Members Intent (GUILD_MEMBERS) for the bot in the "
            "Discord Developer Portal and invite it again"
        )
        try:
            members = await asyncio.wait_for(roster(), timeout=MEMBER_TIMEOUT)
        except TimeoutError:
            raise _fail(
                503, "guild_members_unavailable", "Discord did not return the member list in time"
            ) from None
        except discord.PrivilegedIntentsRequired:
            raise _fail(503, "guild_members_intent_missing", hint) from None
        except discord.Forbidden:
            raise _fail(
                503,
                "guild_members_forbidden",
                "the bot cannot list this server's members; check the Server Members Intent "
                "and that the bot can access this guild",
            ) from None
        except discord.ClientException:
            raise _fail(503, "guild_members_intent_missing", hint) from None
        except discord.HTTPException as exc:
            raise _fail(
                503, "guild_members_unavailable", f"Discord refused the member list: {str(exc)[:200]}"
            ) from None
        expected = int(getattr(guild, "member_count", 0) or 0)
        if expected and len(members) < expected:
            raise _fail(
                503,
                "guild_members_incomplete",
                f"Discord returned {len(members)} of {expected} members; try again",
            )
        rows = []
        for member in members:
            if getattr(member, "bot", False):
                continue
            roles = [
                str(getattr(role, "name", ""))
                for role in getattr(member, "roles", None) or []
                if str(getattr(role, "name", "")) != "@everyone"
            ]
            rows.append(
                {
                    "id": str(member.id),
                    "username": str(getattr(member, "name", "")),
                    "display_name": str(getattr(member, "display_name", None) or getattr(member, "name", "")),
                    "avatar_url": _asset_url(getattr(member, "display_avatar", None)),
                    "roles": roles,
                }
            )
        rows.sort(key=lambda row: (row["display_name"].casefold(), row["username"].casefold()))
        member_cache[key] = (time.time(), rows)
        return rows

    async def download_auth(request: Request):
        ticket = request.query_params.get("ticket", "").strip()
        if ticket:
            if not app.state.tickets.redeem(ticket, request.path_params.get("job_id", "")):
                raise _fail(
                    403,
                    "ticket_invalid",
                    "the ticket is unknown, expired, already used or bound to another job",
                )
            return
        await _require_token(request)

    downloads_api = APIRouter(prefix="/api/v1", dependencies=[Depends(download_auth)])

    @app.get("/health")
    async def health(request: Request):
        jobs = bot.store.recent_jobs(50)
        authenticated = _caller_authenticated(request)
        return {
            "status": "ok",
            "online": bool(getattr(bot, "online", False)),
            "schema": SCHEMA_VERSION,
            "thread_log": bool(getattr(bot.settings, "thread_log", False)),
            "queued_pulls": sum(
                1 for job in jobs if job.kind in {"pull", "crawl"} and job.state in {"queued", "running"}
            ),
            "api_version": API_VERSION,
            "bot_version": __version__,
            "version_code": VERSION_CODE,
            "threads": _thread_usage(bot),
            "hold": hold_state(bot.store),
            "snapshot": _health_snapshot(bot, authenticated),
        }

    @api.get("/watcher/hold")
    async def read_watcher_hold():
        return hold_state(bot.store)

    @api.post("/watcher/hold")
    async def set_watcher_hold(config: WatcherHoldConfig):
        record_hold(bot.store, config.hold, config.reason or "")
        return hold_state(bot.store)

    @api.post("/pull", status_code=202)
    async def queue_pull(config: PullConfig):
        guild = guild_or_fail()
        if config.scope == "thread" and not config.thread:
            raise _fail(400, "thread_unsupported", "scope 'thread' requires a thread id")
        plan = PullPlan(
            event=config.event,
            guild=guild.id,
            channel=None,
            thread=config.thread,
            members=list(config.members),
            categories=config.categories or ["*"],
            scope=config.scope or "unfinished",
            mode=config.mode,
            preset=config.preset or "",
        )
        if plan.mode in {"save", "both"} and not config.dry_run:
            if not plan.preset:
                raise _fail(400, "preset_required", "mode 'save' needs a preset name")
            bot.store.save_preset(plan.guild, plan.event, plan.preset, plan.to_json(), 0)
        try:
            plan.entries = bot.pulls.resolve(guild, plan)
        except ValueError as exc:
            raise _fail(409, "pull_unavailable", str(exc)[:300]) from None
        if config.dry_run:
            audience = await bot.pulls.queue.audience(guild, plan.members)
            return JSONResponse(
                status_code=200,
                content={
                    "dry_run": True,
                    "event": plan.event,
                    "scope": plan.scope,
                    "mode": plan.mode,
                    "challenges": len(plan.entries),
                    "members": len(audience),
                    "eta_seconds": eta_seconds(len(plan.entries), len(audience)),
                },
            )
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
        bot.store.add_alarm(
            alarm_id,
            guild.id,
            config.channel,
            _slug(config.name),
            config.name,
            config.start_at,
            config.end_at,
            config.ctftime_id,
            json.dumps(config.offsets),
            config.mention,
            config.sync_event,
            config.auto_crawl,
            0,
        )
        return {"alarm_id": alarm_id}

    @api.patch("/alarms/{alarm_id}")
    async def update_alarm(alarm_id: str, config: AlarmUpdate):
        if bot.store.alarm(alarm_id) is None:
            raise _fail(404, "alarm_not_found", "no alarm with that id")
        fields = {name: getattr(config, name) for name in config.model_fields_set}
        if not fields:
            raise _fail(400, "empty_update", "provide end_at, sync_event or auto_crawl")
        bot.store.set_alarm(alarm_id, **fields)
        return _alarm_view(bot.store.alarm(alarm_id))

    @api.delete("/alarms/{alarm_id}")
    async def cancel_alarm(alarm_id: str):
        if bot.store.alarm(alarm_id) is None:
            raise _fail(404, "alarm_not_found", "no alarm with that id")
        if not bot.store.cancel_alarm(alarm_id, 0):
            raise _fail(409, "alarm_not_active", "the alarm is already closed")
        return {"alarm_id": alarm_id, "state": "cancelled"}

    @api.post("/alarms/{alarm_id}/run", status_code=202)
    async def run_alarm(alarm_id: str):
        alarm = bot.store.alarm(alarm_id)
        if alarm is None:
            raise _fail(404, "alarm_not_found", "no alarm with that id")
        scheduler = getattr(getattr(bot, "alarms", None), "scheduler", None)
        if scheduler is None:
            raise _fail(503, "alarm_scheduler_unavailable", "the alarm scheduler is not running")
        try:
            job_id = await scheduler.start_crawl(alarm, force=True, raise_errors=True)
        except Exception as error:
            raise _fail(502, "crawl_failed", str(error)[:300]) from None
        if not job_id:
            raise _fail(409, "no_matches", "no challenge threads match this alarm")
        return {"job_id": job_id}

    @api.post("/alarms/{alarm_id}/end")
    async def finish_alarm(alarm_id: str):
        alarm = bot.store.alarm(alarm_id)
        if alarm is None:
            raise _fail(404, "alarm_not_found", "no alarm with that id")
        return _alarm_view(end_alarm(bot.store, alarm)) | {"ended": True}

    @api.get("/archives")
    async def list_archives(limit: int = 20):
        limit = max(1, min(limit, 200))
        return {"jobs": [_job_view(job) for job in bot.store.recent_jobs(limit)]}

    @api.post("/archives", status_code=202)
    async def request_archive(config: DownloadConfig):
        guild = guild_or_fail()
        downloads = getattr(bot, "downloads", None)
        if downloads is None or not callable(getattr(downloads, "enqueue_request", None)):
            raise _fail(503, "archive_unavailable", "this build cannot build packages")
        channel = bot.store.channels(guild.id, getattr(bot, "first_number", 0)).get(config.event)
        if channel is None:
            raise _fail(409, "channel_unavailable", "this competition has no channel yet")
        job_id = downloads.enqueue_request(config.event, config.scope, guild.id, channel, 0, config.challenge)
        return {"job_id": job_id}

    @api.post("/archives/{job_id}/ticket", status_code=201)
    async def mint_ticket(job_id: str):
        job = bot.store.job(job_id)
        if job is None:
            raise _fail(404, "job_not_found", "no job with that id")
        if not job.artifact:
            raise _fail(404, "artifact_missing", "this job has no artifact")
        ticket, expires_at = app.state.tickets.mint(job_id)
        return {"ticket": ticket, "expires_at": expires_at}

    @api.get("/archives/{job_id}/manifest")
    async def archive_manifest(job_id: str):
        job = bot.store.job(job_id)
        if job is None:
            raise _fail(404, "job_not_found", "no job with that id")
        manifest = await asyncio.to_thread(_read_manifest, _artifact_path(bot, job))
        if manifest is None:
            raise _fail(404, "manifest_missing", "the package has no readable manifest")
        return manifest

    @api.get("/meta")
    async def meta():
        allowed, source = _broadcast_channels(bot)
        return {
            "api_version": API_VERSION,
            "bot_version": __version__,
            "version_code": VERSION_CODE,
            "schema": SCHEMA_VERSION,
            "capabilities": list(CAPABILITIES),
            "broadcast": {"channels": list(allowed), "source": source},
        }

    @api.get("/discord/metadata")
    async def discord_metadata(limit: int = 100, query: str = "", offset: int = 0):
        guild = guild_or_fail()
        return await _discord_metadata(
            bot, guild, max(1, min(limit, 1000)), query, max(0, min(offset, 10_000))
        )

    @api.get("/channels")
    async def list_channels():
        guild = guild_or_fail()
        catalogue = _guild_channels(guild)
        rows = []
        for event, channel_id in sorted(bot.store.channels(guild.id).items()):
            channel = catalogue.get(channel_id)
            rows.append(
                {
                    "event": event,
                    "channel": channel_id,
                    "name": str(getattr(channel, "name", "")) if channel else "",
                    "type": _type_name(getattr(channel, "type", "")) if channel else "",
                    "exists": channel is not None,
                }
            )
        return {"channels": rows}

    @api.post("/channels", status_code=201)
    async def bind_channel(config: ChannelConfig):
        guild = guild_or_fail()
        catalogue = _guild_channels(guild)
        created = False
        if config.channel is not None:
            channel = catalogue.get(config.channel)
            if channel is None:
                raise _fail(404, "channel_not_found", "the guild has no channel with that id")
            if _type_name(getattr(channel, "type", "")) not in BINDABLE_TYPES:
                raise _fail(409, "channel_wrong_type", "bind a text, announcement or forum channel")
        elif config.create:
            anchor = _anchor_channel(bot, guild, catalogue)
            if anchor is None:
                raise _fail(
                    409, "anchor_unavailable", "the current competition channel is not visible to the bot"
                )
            forum = _type_name(getattr(anchor, "type", "")) == "forum"
            factory = getattr(guild, "create_forum" if forum else "create_text_channel")
            channel = await factory(
                _channel_name(config.event),
                category=anchor.category,
                overwrites=anchor.overwrites,
                topic=_competition_topic(config.event),
                reason="CTF archive channel binding",
            )
            created = True
        else:
            raise _fail(400, "channel_required", "provide channel or create")
        if config.channel is not None and config.channel in {
            ident for event, ident in bot.store.channels(guild.id).items() if event != config.event
        }:
            raise _fail(409, "channel_already_bound", "that channel is bound to another event")
        bot.store.bind(guild.id, config.event, int(channel.id))
        return {
            "event": config.event,
            "channel": int(channel.id),
            "name": str(getattr(channel, "name", "")),
            "created": created,
        }

    @api.delete("/channels/{event}")
    async def unbind_channel(event: str):
        guild = guild_or_fail()
        if event not in bot.store.channels(guild.id):
            raise _fail(404, "channel_not_bound", "no channel is bound to that event")
        bot.store.unbind(guild.id, event)
        return {"event": event, "unbound": True}

    @api.get("/guilds")
    async def list_guilds():
        guilds = list(getattr(bot, "guilds", None) or [])
        if not guilds:
            raise _fail(503, "guild_unavailable", "the bot is not connected to a server")
        rows = [
            {
                "id": str(guild.id),
                "name": str(getattr(guild, "name", "")),
                "icon_url": _asset_url(getattr(guild, "icon", None)),
            }
            for guild in guilds
        ]
        rows.sort(key=lambda row: row["name"].casefold())
        return {"guilds": rows}

    @api.get("/guilds/{guild_id}/channels")
    async def list_guild_channels(guild_id: str):
        guild = guild_by_id(guild_id)
        catalogue = _guild_channels(guild)
        categories = getattr(guild, "categories", None)
        if not isinstance(categories, list):
            categories = [
                channel
                for channel in catalogue.values()
                if _type_name(getattr(channel, "type", "")) == "category"
            ]
        categories = {
            int(channel.id): channel for channel in categories if getattr(channel, "id", None) is not None
        }
        rows = []
        for channel in catalogue.values():
            if not _challenge_channel(channel, guild):
                continue
            position = int(getattr(channel, "position", 0) or 0)
            parent_id = getattr(channel, "category_id", None)
            parent = getattr(channel, "category", None) or (
                categories.get(int(parent_id)) if parent_id else None
            )
            parent_id = str(parent_id) if parent_id else None
            parent_name = str(getattr(parent, "name", "")) if parent else None
            rows.append(
                (
                    (int(getattr(parent, "position", 0) or 0) if parent else 0),
                    position,
                    str(getattr(channel, "name", "")).casefold(),
                    {
                        "id": str(channel.id),
                        "name": str(getattr(channel, "name", "")),
                        "type": _type_name(getattr(channel, "type", "")),
                        "category_id": parent_id,
                        "category_name": parent_name,
                        "parent_id": parent_id,
                        "parent_name": parent_name,
                        "position": position,
                    },
                )
            )
        rows.sort(key=lambda row: row[:3])
        return {"channels": [row[3] for row in rows], "file_limit": _file_limit(guild)}

    @api.get("/guilds/{guild_id}/channels/{channel_id}/threads")
    async def list_channel_threads(guild_id: str, channel_id: str, archived: bool = False):
        guild = guild_by_id(guild_id)
        channel = channel_by_id(guild, channel_id)
        if not thread_capable(channel):
            raise _fail(
                409, "channel_wrong_type", "threads are listed for text, announcement or forum channels"
            )
        threads, truncated = await _channel_threads(channel, guild, archived)
        return {"threads": threads, "truncated": truncated}

    @api.post("/guilds/{guild_id}/channels/{channel_id}/challenge-threads", status_code=201)
    async def create_challenge_thread(
        guild_id: str, channel_id: str, config: ChallengeThreadConfig, response: Response
    ):
        guild = guild_by_id(guild_id)
        channel = channel_by_id(guild, channel_id)
        if not _challenge_channel(channel, guild):
            raise _fail(
                409,
                "channel_wrong_type",
                "starter posts need a text or announcement channel the bot can post in",
            )
        async with _keyed_lock(app.state, (int(guild.id), int(channel.id))):
            result = await _create_challenge_thread(bot, guild, channel, config)
        if result["status"] == "skipped":
            response.status_code = 200
        return result

    @api.post("/guilds/{guild_id}/threads/{thread_id}/members")
    async def pull_thread_members(guild_id: str, thread_id: str, config: ThreadMembersConfig):
        guild = guild_by_id(guild_id)
        thread = await _thread_by_id(guild, thread_id)
        member_ids = [int(item) for item in config.member_ids]
        async with _keyed_lock(app.state, (int(guild.id), int(thread_id))):
            try:
                added, skipped, failed = await enroll_thread_members(bot.store, thread, member_ids)
            except discord.Forbidden:
                raise _fail(403, "thread_forbidden", "the bot cannot manage that thread") from None
            except discord.HTTPException as exc:
                raise _fail(502, "discord_error", f"Discord refused the pull: {str(exc)[:200]}") from None
        return {
            "thread_id": str(thread_id),
            "added_count": added,
            "skipped_count": skipped,
            "failed_members": [str(item) for item in failed],
        }

    @api.get("/guilds/{guild_id}/members")
    async def list_guild_members(guild_id: str, refresh: bool = False):
        guild = guild_by_id(guild_id)
        return {"members": await member_rows(guild, refresh)}

    @api.get("/guilds/{guild_id}/thread-pull-rules")
    async def list_thread_pull_rules(guild_id: str):
        guild = guild_by_id(guild_id)
        return {"rules": [rule_view(rule) for rule in bot.store.thread_pull_rules(int(guild.id))]}

    @api.put("/guilds/{guild_id}/thread-pull-rules/{channel_id}")
    async def save_thread_pull_rule(guild_id: str, channel_id: str, config: ThreadPullRuleConfig):
        guild = guild_by_id(guild_id)
        channel = channel_by_id(guild, channel_id)
        if not thread_capable(channel):
            raise _fail(409, "channel_wrong_type", "auto-pull works in text, announcement or forum channels")
        fields = {
            name: value for name, value in config.model_dump(exclude_unset=True).items() if value is not None
        }
        if not fields:
            raise _fail(400, "empty_update", "provide enabled, include_invoker or member_ids")
        stored = bot.store.thread_pull_rule(int(guild.id), int(channel.id))
        enabled = fields.get("enabled", bool(stored.enabled) if stored else False)
        include_invoker = fields.get("include_invoker", bool(stored.include_invoker) if stored else True)
        member_ids = fields.get("member_ids", _json_list(stored.member_ids) if stored else [])
        rule = bot.store.save_thread_pull_rule(
            int(guild.id), int(channel.id), enabled, include_invoker, member_ids
        )
        bot.store.audit(
            0,
            "thread_pull.rule",
            f"channel:{channel.id}",
            json.dumps(
                {
                    "enabled": bool(enabled),
                    "include_invoker": bool(include_invoker),
                    "member_ids": [int(item) for item in member_ids],
                }
            ),
        )
        return {"rule": rule_view(rule)}

    @api.delete("/guilds/{guild_id}/thread-pull-rules/{channel_id}")
    async def delete_thread_pull_rule(guild_id: str, channel_id: str):
        guild = guild_by_id(guild_id)
        channel = channel_by_id(guild, channel_id)
        bot.store.delete_thread_pull_rule(int(guild.id), int(channel.id))
        bot.store.audit(0, "thread_pull.clear", f"channel:{channel.id}", "")
        return {"deleted": True}

    @api.get("/guilds/{guild_id}/thread-pulls")
    async def list_thread_pulls(guild_id: str, limit: int = 20):
        guild = guild_by_id(guild_id)
        limit = max(1, min(limit, 200))
        return {
            "pulls": [
                {
                    "guild_id": str(event.guild),
                    "channel_id": str(event.channel),
                    "thread_id": str(event.thread),
                    "added_count": event.added,
                    "skipped_count": event.skipped,
                    "failed_members": [str(item) for item in _json_list(event.failed)],
                    "timestamp": _iso(event.created_at),
                }
                for event in bot.store.recent_thread_pulls(int(guild.id), limit)
            ]
        }

    @api.get("/broadcast/channels")
    async def get_broadcast_channels():
        allowed, source = _broadcast_channels(bot)
        return {"channels": list(allowed), "source": source}

    @api.put("/broadcast/channels")
    async def set_broadcast_channels(config: BroadcastChannels):
        guild = guild_or_fail()
        catalogue = _guild_channels(guild)
        for channel_id in config.channels:
            channel = catalogue.get(channel_id)
            if channel is None:
                raise _fail(404, "channel_not_found", "the guild has no channel with that id")
            if _type_name(getattr(channel, "type", "")) not in BROADCAST_TYPES:
                raise _fail(409, "channel_wrong_type", "broadcast into a text or announcement channel")
        bot.store.remember("broadcast_channels", json.dumps(config.channels))
        return {"channels": config.channels, "source": "settings"}

    @api.post("/sync", status_code=202)
    async def start_sync():
        guild = guild_or_fail()
        runner = getattr(bot, "sync_now", None)
        if not callable(runner):
            raise _fail(503, "sync_unavailable", "this build cannot run a sync")
        job_id = uuid.uuid4().hex[:12]
        bot.store.create_job(job_id, "sync", guild.id, None, 0, "{}")
        task = asyncio.create_task(_run_sync(bot, job_id, runner))
        app.state.tasks.add(task)
        task.add_done_callback(app.state.tasks.discard)
        return {"job_id": job_id}

    @api.post("/messages")
    async def send_message(config: MessageConfig):
        """One prepared message to one allow-listed channel; never a mass mention."""
        allowed, _ = _broadcast_channels(bot)
        if not allowed:
            raise _fail(
                400,
                "broadcast_disabled",
                "the broadcast allow-list is empty; set it with PUT /api/v1/broadcast/channels "
                "or CTF_ARCHIVE_BOT_BROADCAST_CHANNELS",
            )
        if config.channel not in allowed:
            raise _fail(400, "channel_not_allowed", "that channel is not on the broadcast allow-list")
        text = config.content.strip()
        if any(token in text.casefold() for token in MASS_MENTIONS):
            raise _fail(400, "mass_mention_refused", "a broadcast may not mention everyone or here")
        lookup = getattr(bot, "get_channel", None)
        channel = lookup(config.channel) if callable(lookup) else None
        if channel is None:
            raise _fail(404, "channel_not_found", "the bot cannot see that channel")
        view = {
            "channel": config.channel,
            "channel_name": str(getattr(channel, "name", "")),
            "characters": len(text),
            "mentions": "none",
        }
        if config.dry_run:
            return {"dry_run": True, **view}
        if not _rate_allows(app.state):
            raise _fail(429, "rate_limited", f"at most {BROADCAST_LIMIT} broadcasts a minute")
        try:
            sent = await channel.send(content=text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            raise _fail(502, "send_failed", str(exc)[:200]) from None
        bot.store.audit(0, "message.send", f"channel:{config.channel}", text[:500])
        return {**view, "message_id": int(getattr(sent, "id", 0)), "sent_at": int(time.time())}

    @downloads_api.get("/archives/{job_id}/download")
    async def download_archive(job_id: str):
        job = bot.store.job(job_id)
        if job is None:
            raise _fail(404, "job_not_found", "no job with that id")
        resolved = _artifact_path(bot, job)
        return FileResponse(resolved, filename=resolved.name, media_type="application/octet-stream")

    @api.post("/ingest/challenges", status_code=202)
    def ingest_challenges(raw: bytes = Depends(_require_signature)):
        try:
            bundle = ChallengeBundle.model_validate_json(raw)
        except ValidationError as exc:
            raise _fail(422, "invalid_bundle", _validation_detail(exc)) from None
        return _ingest(bot.settings, bundle)

    app.include_router(api)
    app.include_router(downloads_api)
    return app
