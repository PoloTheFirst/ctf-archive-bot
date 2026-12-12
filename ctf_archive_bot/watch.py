"""Poll the crawler's committed releases; organize releases across numbered competition folders."""

import asyncio
import io
import json
import logging
import math
import os
import re
import time
from pathlib import Path

import discord

from .archive import (
    EVENT,
    PACKAGE,
    atomic_write,
    challenge_id,
    children,
    competition_number,
    component,
    crawler_read,
    delivery_stamp,
    encode,
    events,
    file_stamp,
    has_challenge_folder,
    read_catalog,
    read_challenge,
    release_files,
)
from .discord_sync import active_auto_pull_rule, enroll_members, pull_selected_members
from .sync import CATALOG, exclusive

log = logging.getLogger(__name__)
INTERVAL = 15
HOLD_KEY = "watcher_hold"
HOLD_ENV = "CTF_ARCHIVE_WATCH_HOLD"
HOLD_DEFAULT = {"hold": False, "reason": ""}
YEAR_SUFFIXES = (re.compile(r"\d{4}$"), re.compile(r"\d{2}$"))


def releases(event):
    """Deliveries in one competition folder, keyed by category and challenge name."""
    with crawler_read(event):
        found = {}
        for category in children(event):
            for folder in children(category):
                stamp = delivery_stamp(release_files(folder))
                if stamp:
                    found[(component(category.name), component(folder.name))] = stamp
        return found


def discover(archive, first_number):
    """Scan each competition folder for deliveries and keep the folder every name came from."""
    found, waiting, folders = {}, [], {}
    for event in events(archive, first_number):
        folders[event.name] = event
        try:
            found[event.name] = releases(event)
        except (BlockingIOError, FileNotFoundError):
            waiting.append(event.name)
    return found, waiting, folders


def disk_key(archive, folder):
    """The catalogue key of the folder a release was read from, or None when it is outside the archive."""
    try:
        return tuple(component(part) for part in folder.relative_to(archive).parts)
    except ValueError:
        return None


def identity_candidates(name):
    """Names a competition folder may have carried before a year suffix was appended to it."""
    names = []
    for pattern in YEAR_SUFFIXES:
        match = pattern.search(name)
        if match is not None and match.start():
            names.append(name[: match.start()])
    return names


def competition_identity(name, known, store, guild):
    """Resolve a discovered folder to the competition it belongs to, or None when it is unresolved.

    A folder bound under its own name is its own competition. A recorded alias or a folder whose
    trailing year suffix was added after the binding resolves to the bound name. A folder sharing a
    number with a bound competition but matching none of those is a rename the operator has not
    bound yet; any other name is a new competition and keeps the discovery flow it always had.
    """
    if name in known:
        return name
    alias = store.competition_alias(guild, name)
    if alias in known:
        return alias
    matches = {candidate for candidate in identity_candidates(name) if candidate in known}
    if len(matches) == 1:
        canonical = matches.pop()
        store.remember_competition_alias(guild, name, canonical)
        return canonical
    if competition_number(name) in {competition_number(event) for event in known if EVENT.match(event)}:
        return None
    return name


def hold_record(store):
    """The persisted runtime hold, or None when the operator never stored one."""
    raw = store.setting(HOLD_KEY)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return dict(HOLD_DEFAULT, updated_at=None)
    if not isinstance(value, dict):
        return dict(HOLD_DEFAULT, updated_at=None)
    reason, updated = value.get("reason"), value.get("updated_at")
    return {
        "hold": value.get("hold") if isinstance(value.get("hold"), bool) else False,
        "reason": reason if isinstance(reason, str) else "",
        "updated_at": updated if type(updated) is int else None,
    }


def hold_state(store, environ=None):
    """The effective watcher hold; an explicit environment override wins over the stored value."""
    environ = os.environ if environ is None else environ
    stored = hold_record(store)
    reason, updated = (stored["reason"], stored["updated_at"]) if stored else ("", None)
    if environ.get(HOLD_ENV) == "1":
        return {
            "paused": True,
            "source": "env",
            "reason": reason,
            "env_override": True,
            "updated_at": updated,
        }
    return {
        "paused": bool(stored and stored["hold"]),
        "source": "runtime" if stored else "none",
        "reason": reason,
        "env_override": False,
        "updated_at": updated,
    }


def record_hold(store, hold, reason=""):
    """Persist the operator's requested hold so the next scan honours it without a restart."""
    store.remember(
        HOLD_KEY, json.dumps({"hold": bool(hold), "reason": reason, "updated_at": int(time.time())})
    )


def open_release(archive, repo, key, expected, first_number, runtime=None, folder=None):
    """Keep the opened inode for upload while allowing the crawler to replace its files.

    key is the delivery identity; folder is the release's real path on disk, which differs from the
    identity once a competition folder has been renamed.
    """
    folder = Path(folder) if folder is not None else archive.joinpath(*key)
    package = None
    try:
        with crawler_read(folder.parents[1]):
            if folder.resolve() != folder:
                raise ValueError("Release path changed during discovery")
            files = release_files(folder)
            if delivery_stamp(files) != expected:
                raise ValueError("Release changed during discovery")
            result = read_challenge(folder, key, files)
            if result is None:
                raise ValueError("Waiting for the handout referenced by the prompt")
            entry, raw = result
            if PACKAGE in files:
                package = (folder / PACKAGE).open("rb")
                if file_stamp(os.fstat(package.fileno())) != files[PACKAGE]:
                    raise ValueError("Handout changed during discovery")
        runtime = runtime or repo / ".runtime"
        with exclusive(runtime / "refresh.lock"):
            entries = read_catalog(runtime / CATALOG, first_number)
            previous = disk_key(archive, folder)
            if previous is not None and previous != key:
                entries.pop(previous, None)
            entries[key] = entry
            atomic_write(runtime.joinpath("challenges", *key, "README.md"), raw)
            atomic_write(runtime / CATALOG, encode(entries))
        return entry, package
    except BaseException:
        if package:
            package.close()
        raise


async def send_package(thread, bot_id, handout, stream, *, current=lambda: True):
    # The digest marker also recovers a successful send whose reply was lost.
    limit = thread.guild.filesize_limit
    chunk = min(limit, 8 * 1024**2) if handout.size > limit else max(handout.size, 1)
    count = max(1, math.ceil(handout.size / chunk))
    prefix = f"ctf-handout/{handout.sha256}/{chunk}/"
    sent: set[str] = set()
    async for message in thread.history(limit=None):
        if message.author.id == bot_id and message.attachments:
            sent.update(e.footer.text for e in message.embeds if e.footer.text)
    missing = [i for i in range(count) if f"{prefix}{i}" not in sent]
    if not missing or not current():
        return
    archived = thread.archived
    if archived:
        await thread.edit(archived=False, reason="Deliver competition handouts")
    try:
        for i in missing:
            if not current():
                return
            stream.seek(i * chunk)
            data = await asyncio.to_thread(stream.read, chunk)
            if len(data) != min(chunk, handout.size - i * chunk):
                raise OSError("Handout changed during upload")
            filename = handout.name
            description = f"{handout.size:,} bytes · SHA-256 `{handout.sha256}`"
            if count > 1:
                filename += f".part{i + 1:06d}"
                description += (
                    f"\nPart {i + 1} of {count}. Download all parts to one folder and run "
                    f"`cat {handout.name}.part* > {handout.name}`."
                )
            embed = discord.Embed(title=filename, description=description)
            embed.set_footer(text=f"{prefix}{i}")
            upload = discord.File(io.BytesIO(data), filename=filename)
            try:
                await thread.send(embed=embed, file=upload)
            finally:
                upload.close()
    finally:
        if archived:
            await thread.edit(archived=True, reason="Restore challenge archive state")


class ArchiveWatcher:
    def __init__(self, bot):
        self.bot = bot
        self.state = "Starting"
        self.last_scan = 0
        self.pending = 0
        self.previous = {}
        self.unbound = []

    async def scan(self):
        bot = self.bot
        discovered, waiting, folders = await asyncio.to_thread(discover, bot.archive, bot.first_number)
        self.last_scan = int(time.time())
        anchor = bot.get_channel(bot.anchor_id)
        if anchor is None:
            raise RuntimeError("Competition channel is unavailable")
        guild = anchor.guild.id
        known = bot.store.channels(guild)
        known[bot.publisher.current] = anchor.id
        found, paths, self.unbound = self.identify(discovered, folders, known, guild)
        bot.publisher.paths = paths
        previous, self.previous = self.previous, found
        delivered = {name: bot.store.delivered(channel) for name, channel in known.items()}

        if hold_state(bot.store)["paused"]:
            self.pending = sum(
                delivered.get(key[0], {}).get(challenge_id(key)) not in (stamp, "baseline")
                for key, stamp in found.items()
            )
            self.state = self.describe("Paused by operator")
            return

        ready = []
        self.pending = 0
        for key, stamp in found.items():
            ident = challenge_id(key)
            prior = delivered.get(key[0], {}).get(ident)
            if prior == "baseline":
                bot.store.finish_delivery(known[key[0]], ident, stamp)
            elif prior != stamp:
                self.pending += 1
                if previous.get(key) == stamp:
                    ready.append((key, stamp))
        idle_state = "Waiting for the crawler" if waiting else "Watching"
        self.state = self.describe("Waiting for files to settle" if self.pending else idle_state)
        parents = {bot.publisher.current: anchor}
        rosters = {}
        errors = []
        for key, stamp in ready:
            self.state = f"Delivering {key[2]}"
            try:
                async with bot.work:
                    event = key[0]
                    if event not in parents:
                        parents[event] = await bot.publisher.parent(
                            anchor, event, bot.store.channels(anchor.guild.id)
                        )
                    parent = parents[event]
                    entry, package = await asyncio.to_thread(
                        open_release,
                        bot.archive,
                        bot.repo,
                        key,
                        stamp,
                        bot.first_number,
                        bot.settings.runtime,
                        folder=paths[event].joinpath(*key[1:]),
                    )
                    try:

                        def current(key=key):
                            return has_challenge_folder(bot.archive, key, paths)

                        pulled: list[tuple[int, int, list[int]] | None] = []
                        await bot.publisher.publish(parent, entry, enrollment=pulled)
                        card = bot.store.card(parent.id, entry.identifier)
                        thread = await bot.publisher.thread(
                            parent, card.message, entry, card.status, enrollment=pulled
                        )
                        if package:
                            handout = next(h for h in entry.handouts if h.name == PACKAGE)
                            await send_package(thread, bot.user.id, handout, package, current=current)
                        if card.status == "unfinished" and current():
                            if active_auto_pull_rule(bot.store, parent.guild.id, parent.id):
                                if not pulled:
                                    await pull_selected_members(bot.store, thread)
                            else:
                                if parent.id not in rosters:
                                    rosters[parent.id] = [
                                        m
                                        async for m in parent.guild.fetch_members(limit=None)
                                        if parent.permissions_for(m).view_channel
                                    ]
                                _, failed = await enroll_members(thread, rosters[parent.id], current=current)
                                if failed:
                                    raise RuntimeError(f"{failed} member additions need a retry")
                        if current():
                            bot.store.finish_delivery(parent.id, entry.identifier, stamp)
                            self.pending -= 1
                    finally:
                        if package:
                            package.close()
            except (OSError, ValueError, RuntimeError, discord.HTTPException) as exc:
                errors.append(f"{key[2]} ({type(exc).__name__})")
                log.warning("Will retry %s: %s", key, exc)
        async with bot.work:
            catalog = read_catalog(bot.settings.runtime / CATALOG, bot.first_number)
            bot.store.retire_moved(guild, bot.archive, catalog, found, paths)
        self.state = self.describe(
            "Retrying " + errors[0]
            if errors
            else ("Waiting for files to settle" if self.pending else idle_state)
        )

    def identify(self, discovered, folders, known, guild):
        """Map discovered folders onto competition identities, keeping their on-disk paths apart."""
        found, paths, unbound = {}, {}, []
        for name in sorted(discovered):
            competition = competition_identity(name, known, self.bot.store, guild)
            if competition is None:
                unbound.append(name)
                continue
            paths[competition] = folders[name]
            for (category, challenge), stamp in discovered[name].items():
                found[(competition, category, challenge)] = stamp
        return found, paths, unbound

    def describe(self, text):
        """The watcher state, naming the folders no competition binding covers when there are any."""
        return f"{text} · {len(self.unbound)} unbound folder(s)" if self.unbound else text

    async def run(self):
        while True:
            try:
                await self.bot.wait_until_ready()
                if self.bot.online:
                    await self.scan()
            except BlockingIOError:
                self.state = "Waiting for the crawler"
            except Exception as exc:
                self.state = f"Retrying archive scan ({type(exc).__name__})"
                log.exception("Archive watcher will retry")
            await asyncio.sleep(INTERVAL)

    def snapshot(self):
        bot = self.bot
        channel = bot.get_channel(bot.anchor_id)
        return dict(
            online=bot.online,
            updated=int(time.time()),
            watcher=self.state,
            pending=self.pending,
            last_scan=self.last_scan,
            archive=str(bot.archive),
            competition=bot.publisher.current,
            unbound=list(self.unbound),
            channel_url=channel.jump_url if channel is not None else None,
        )
