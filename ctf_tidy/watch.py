"""Poll the crawler's committed releases; organize releases across numbered competition folders."""
import asyncio
import fcntl
import hashlib
import io
import json
import logging
import math
import os
import stat
import time
from contextlib import contextmanager

import discord

from .archive import Challenge, Handout, atomic_write, challenge_id, children, component, encode, events, read_catalog
from .discord_sync import enroll_members
from .sync import CATALOG, exclusive

log = logging.getLogger(__name__)
INTERVAL = 15
PACKAGE = "attachments.tar.gz"


@contextmanager
def crawler_read(event):
    fd = os.open(event, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def release_stamp(folder):
    stamps = []
    for name in ("README.md", PACKAGE):
        try:
            info = (folder / name).lstat()
        except FileNotFoundError:
            if name == "README.md":
                return None
            break
        if not stat.S_ISREG(info.st_mode):
            return None
        stamps.append((info.st_ino, info.st_size, info.st_mtime_ns))
    return json.dumps(stamps)


def releases(event):
    with crawler_read(event):
        found = {}
        for category in children(event):
            for folder in children(category):
                stamp = release_stamp(folder)
                if stamp:
                    key = (event.name, component(category.name), component(folder.name))
                    found[key] = stamp
        return found


def discover(archive, first_number):
    found = {}
    waiting = []
    for event in events(archive, first_number):
        try:
            found.update(releases(event))
        except (BlockingIOError, FileNotFoundError):
            waiting.append(event.name)
    return found, waiting


def open_release(archive, repo, key, expected):
    """Keep the opened inode for upload while allowing the crawler to replace its files."""
    folder = archive.joinpath(*key)
    package = None
    try:
        with crawler_read(archive / key[0]):
            if folder.resolve() != folder or release_stamp(folder) != expected:
                raise ValueError("Release changed during discovery")
            raw = (folder / "README.md").read_bytes()
            handouts = ()
            if (folder / PACKAGE).is_file():
                package = (folder / PACKAGE).open("rb")
                digest = hashlib.file_digest(package, "sha256").hexdigest()
                handouts = (Handout(PACKAGE, os.fstat(package.fileno()).st_size, digest),)
                package.seek(0)
            elif b"](attachments.tar.gz)" in raw:
                raise ValueError("Waiting for the handout referenced by the prompt")
            if release_stamp(folder) != expected:
                raise ValueError("Release changed while reading")
        entry = Challenge(key, hashlib.sha256(raw).hexdigest(), handouts)
        runtime = repo / ".runtime"
        with exclusive(runtime / "refresh.lock"):
            entries = read_catalog(runtime / CATALOG)
            entries[key] = entry
            atomic_write(runtime.joinpath("challenges", *key, "README.md"), raw)
            atomic_write(runtime / CATALOG, encode(entries))
        return entry, package
    except BaseException:
        if package:
            package.close()
        raise


async def send_package(thread, bot_id, handout, stream):
    # The digest marker also recovers a successful send whose reply was lost.
    limit = thread.guild.filesize_limit
    chunk = min(limit, 8 * 1024**2) if handout.size > limit else max(handout.size, 1)
    count = max(1, math.ceil(handout.size / chunk))
    prefix = f"ctf-handout/{handout.sha256}/{chunk}/"
    sent = set()
    async for message in thread.history(limit=None):
        if message.author.id == bot_id and message.attachments:
            sent.update(e.footer.text for e in message.embeds if e.footer.text)
    missing = [i for i in range(count) if f"{prefix}{i}" not in sent]
    if not missing:
        return
    archived = thread.archived
    if archived:
        await thread.edit(archived=False, reason="Deliver competition handouts")
    try:
        for i in missing:
            stream.seek(i * chunk)
            data = await asyncio.to_thread(stream.read, chunk)
            if len(data) != min(chunk, handout.size - i * chunk):
                raise OSError("Handout changed during upload")
            filename = handout.name
            description = f"{handout.size:,} bytes · SHA-256 `{handout.sha256}`"
            if count > 1:
                filename += f".part{i + 1:06d}"
                description += (f"\nPart {i + 1} of {count}. Download all parts to one folder and run "
                                f"`cat {handout.name}.part* > {handout.name}`.")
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

    async def scan(self):
        bot = self.bot
        found, waiting = await asyncio.to_thread(discover, bot.archive, bot.first_number)
        self.last_scan = int(time.time())
        previous, self.previous = self.previous, found
        anchor = bot.get_channel(bot.anchor_id)
        if anchor is None:
            raise RuntimeError("Competition channel is unavailable")
        known = bot.store.channels(anchor.guild.id)
        known[bot.publisher.current] = anchor.id
        delivered = {name: bot.store.delivered(channel) for name, channel in known.items()}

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
        self.state = "Waiting for files to settle" if self.pending else idle_state
        if not ready:
            return
        parents = {bot.publisher.current: anchor}
        rosters = {}
        errors = []
        for key, stamp in ready:
            self.state = f"Delivering {key[2]}"
            try:
                async with bot.work:
                    event = key[0]
                    if event not in parents:
                        parents[event] = await bot.publisher.parent(anchor, event, bot.store.channels(anchor.guild.id))
                    parent = parents[event]
                    entry, package = await asyncio.to_thread(open_release, bot.archive, bot.repo, key, stamp)
                    try:
                        await bot.publisher.publish(parent, entry)
                        card = bot.store.card(parent.id, entry.identifier)
                        thread = await bot.publisher.thread(parent, card.message, entry, card.status)
                        if package:
                            await send_package(thread, bot.user.id, entry.handouts[0], package)
                        if card.status == "unfinished":
                            if parent.id not in rosters:
                                rosters[parent.id] = [m async for m in parent.guild.fetch_members(limit=None)
                                          if parent.permissions_for(m).view_channel]
                            _, failed = await enroll_members(thread, rosters[parent.id])
                            if failed:
                                raise RuntimeError(f"{failed} member additions need a retry")
                        bot.store.finish_delivery(parent.id, entry.identifier, stamp)
                        self.pending -= 1
                    finally:
                        if package:
                            package.close()
            except (OSError, ValueError, RuntimeError, discord.HTTPException) as exc:
                errors.append(f"{key[2]} ({type(exc).__name__})")
                log.warning("Will retry %s: %s", key, exc)
        self.state = "Retrying " + errors[0] if errors else ("Waiting for files to settle" if self.pending else idle_state)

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
        return dict(online=bot.online, updated=int(time.time()), watcher=self.state, pending=self.pending,
                    last_scan=self.last_scan, archive=str(bot.archive), competition=bot.publisher.current,
                    channel_url=channel.jump_url if channel is not None else None)
