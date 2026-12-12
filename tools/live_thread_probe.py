#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Create one bot-owned sample thread and verify the saved auto-pull rule live.

The probe uses the production Publisher.create_and_apply_rule path, the actual
runtime Store, and Discord's HTTP API only. It never starts the bot, opens a
gateway, calls the Control API, deletes the sample, or retries enrollment.
The starter message disables mentions and the thread name rejects @.
"""

import argparse
import asyncio
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import discord  # noqa: E402  # Resolve project modules after initializing the checkout path.

from ctf_archive_bot.config import ConfigError, load  # noqa: E402  # Resolve project modules after initializing the checkout path.
from ctf_archive_bot.discord_sync import Publisher, marked_status  # noqa: E402  # Resolve project modules after initializing the checkout path.
from ctf_archive_bot.state import Store  # noqa: E402  # Resolve project modules after initializing the checkout path.

PROBE_TEXT = "One-off thread probe; no action required."


class ProbeError(RuntimeError):
    """The live probe could not complete safely."""


def parser():
    probe = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    probe.add_argument(
        "--channel",
        type=int,
        required=True,
        help="text or forum channel id whose saved rule should be exercised",
    )
    probe.add_argument("--name", help="thread name (default: probe-<UTC timestamp>)")
    probe.add_argument(
        "--confirm",
        action="store_true",
        help="actually use the Discord HTTP API; without this the probe is a dry run",
    )
    probe.add_argument(
        "--repo",
        type=Path,
        default=ROOT,
        help="deployment checkout whose .env and runtime DB provide the token and rule",
    )
    return probe


def thread_name(args):
    name = args.name or f"probe-{datetime.now(UTC):%Y%m%d-%H%M%S}"
    name = name.strip()
    if not name:
        raise ProbeError("thread name cannot be empty")
    if len(name) > 100:
        raise ProbeError("thread name must be at most 100 characters")
    if "@" in name:
        raise ProbeError("thread name must not contain @; this probe never mentions anyone")
    if marked_status(name) is not None:
        raise ProbeError("thread name must not start with a challenge status mark")
    return name


def permissions(channel, member):
    allowed = channel.permissions_for(member)
    missing = []
    for name, label in (
        ("view_channel", "View Channel"),
        ("create_public_threads", "Create Public Threads"),
        ("send_messages", "Send Messages"),
        ("manage_threads", "Manage Threads"),
    ):
        if not getattr(allowed, name, False):
            missing.append(label)
    if missing:
        raise ProbeError("the bot is missing: " + ", ".join(missing))


def saved_rule(store, guild_id, channel_id):
    """Require an enabled saved rule with explicit member ids before creating anything."""
    rule = store.thread_pull_rule(int(guild_id), int(channel_id))
    if rule is None or not rule.enabled:
        raise ProbeError("no enabled saved auto-pull rule for this channel")
    try:
        targets = [int(item) for item in json.loads(rule.member_ids or "[]")]
    except (TypeError, ValueError):
        raise ProbeError("the saved auto-pull rule has malformed member ids") from None
    if not targets:
        raise ProbeError("the saved auto-pull rule has no explicit member ids to verify")
    return rule, targets


def make_client():
    intents = discord.Intents.none()
    intents.guilds = True
    intents.members = True
    return discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())


async def login(token):
    """Authenticate over HTTP only; do not connect a gateway."""
    client = make_client()
    try:
        await client.login(token)
    except BaseException:
        await client.close()
        raise
    return client


async def resolve_channel(client, channel_id):
    """Resolve a channel to a full Guild, using one HTTP read to learn its guild id."""
    peek = await client.fetch_channel(int(channel_id))
    guild_ref = getattr(peek, "guild", None)
    guild_id = getattr(guild_ref, "id", None)
    if guild_id is None:
        raise ProbeError("cannot determine the guild for that channel")
    guild = await client.fetch_guild(int(guild_id))
    channel = await guild.fetch_channel(int(channel_id))
    if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
        raise ProbeError("target channel must be a text or forum channel")
    return guild, channel


async def bot_member(client, guild):
    member = guild.get_member(client.user.id)
    if member is None:
        member = await guild.fetch_member(client.user.id)
    return member


async def run_probe(client, store, settings, args):
    guild, channel = await resolve_channel(client, args.channel)
    permissions(channel, await bot_member(client, guild))
    rule, targets = saved_rule(store, guild.id, channel.id)

    publisher = Publisher(client, store, settings.repo, settings.archive, settings.current or "probe")
    starter = None
    if isinstance(channel, discord.TextChannel):
        starter = await channel.send(
            PROBE_TEXT, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True
        )
    embed = discord.Embed(title="Thread probe", description=PROBE_TEXT)
    thread = await publisher.create_and_apply_rule(
        channel,
        args.name,
        message=starter,
        embed=embed if isinstance(channel, discord.ForumChannel) else None,
        invoker=None,
        auto_pull=True,
    )

    result = {
        "confirmed": True,
        "guild_id": str(guild.id),
        "channel_id": str(channel.id),
        "thread_id": str(thread.id),
        "name": thread.name,
        "parent_id": str(thread.parent_id),
        "archived": bool(thread.archived),
        "mentions": "disabled",
        "left_active": True,
        "rule": {
            "enabled": bool(rule.enabled),
            "include_invoker": bool(rule.include_invoker),
            "member_ids": [str(item) for item in targets],
        },
        "starter_message_id": str(starter.id) if starter is not None else None,
        "url": getattr(thread, "jump_url", None),
    }
    errors = []
    if int(thread.parent_id) != int(channel.id):
        errors.append("Discord returned a thread under another parent channel")
    if bool(getattr(thread, "archived", False)):
        errors.append("newly created sample thread is already archived")

    joined = set()
    try:
        joined = {int(member.id) for member in await thread.fetch_members()}
        result["thread_members"] = len(joined)
        result["member_ids_present"] = sorted(joined & set(targets))
        result["missing_member_ids"] = sorted(set(targets) - joined)
        if result["missing_member_ids"]:
            errors.append("saved-rule members are missing from fetch_members")
    except (discord.HTTPException, discord.ClientException) as exc:
        errors.append(f"fetch_members failed: {type(exc).__name__}: {exc}")

    try:
        active = await guild.active_threads()
        result["active_threads"] = len(active)
        result["active_listed"] = any(int(item.id) == int(thread.id) for item in active)
        if not result["active_listed"]:
            errors.append("created thread is not present in guild.active_threads()")
    except (discord.HTTPException, discord.ClientException) as exc:
        errors.append(f"active_threads failed: {type(exc).__name__}: {exc}")

    event = next(
        (
            item
            for item in store.recent_thread_pulls(guild.id, limit=50)
            if int(item.thread) == int(thread.id)
        ),
        None,
    )
    if event is None:
        errors.append("no thread_pull_events row was recorded for the sample thread")
    else:
        failed = json.loads(event.failed or "[]")
        result["telemetry"] = {
            "added": event.added,
            "skipped": event.skipped,
            "failed": failed,
            "created_at": event.created_at,
        }
        if failed:
            errors.append("the saved rule recorded failed member additions")

    result["verified"] = not errors
    if errors:
        result["error"] = "; ".join(errors)
    return result


async def probe(args):
    settings = load(args.repo)
    if not settings.bot_credential:
        raise ConfigError("set CTF_ARCHIVE_BOT_TOKEN (or the legacy DISCORD_BOT_TOKEN) in .env")
    if not settings.db_path.is_file():
        raise ProbeError(
            f"runtime database not found at {settings.db_path}; "
            "point --repo at the deployment checkout or set CTF_ARCHIVE_BOT_RUNTIME"
        )
    store = Store(str(settings.db_path))
    client = None
    try:
        client = await login(settings.bot_credential)
        return await run_probe(client, store, settings, args)
    finally:
        if client is not None:
            await client.close()
        store.db.close()


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        args.name = thread_name(args)
    except ProbeError as exc:
        print(f"{parser().prog}: {exc}", file=sys.stderr)
        return 2
    if not args.confirm:
        print(
            json.dumps(
                {
                    "confirmed": False,
                    "channel_id": str(args.channel),
                    "name": args.name,
                    "mode": "saved-rule http-only",
                    "mentions": "disabled",
                    "left_active": True,
                    "note": "requires --confirm and an enabled saved auto-pull rule in the runtime DB",
                },
                indent=2,
            )
        )
        return 0
    try:
        result = asyncio.run(probe(args))
    except (ConfigError, ProbeError, discord.DiscordException, OSError, ValueError, sqlite3.Error) as exc:
        print(f"{parser().prog}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result.get("verified") else 1


if __name__ == "__main__":
    sys.exit(main())
