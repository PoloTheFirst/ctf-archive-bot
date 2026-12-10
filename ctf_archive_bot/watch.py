"""Poll the crawler's committed releases; organize releases across numbered competition folders."""
import asyncio
import io
import logging
import math
import os
import time

import discord

from .archive import (PACKAGE, atomic_write, challenge_id, children, component, crawler_read,
                      delivery_stamp, encode, events, file_stamp, has_challenge_folder, read_catalog,
                      read_challenge, release_files)
from .discord_sync import active_auto_pull_rule, enroll_members, pull_selected_members
from .sync import CATALOG, exclusive

log = logging.getLogger(__name__)
INTERVAL = 15


def releases(event):
    with crawler_read(event):
        found = {}
        for category in children(event):
            for folder in children(category):
                stamp = delivery_stamp(release_files(folder))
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


def open_release(archive, repo, key, expected, first_number, runtime=None):
    """Keep the opened inode for upload while allowing the crawler to replace its files."""
    folder = archive.joinpath(*key)
    package = None
    try:
        with crawler_read(archive / key[0]):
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
    sent = set()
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

        if os.environ.get("CTF_ARCHIVE_WATCH_HOLD") == "1":
            self.pending = sum(delivered.get(key[0], {}).get(challenge_id(key)) not in (stamp, "baseline")
                               for key, stamp in found.items())
            self.state = "Paused by operator"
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
        self.state = "Waiting for files to settle" if self.pending else idle_state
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
                    entry, package = await asyncio.to_thread(open_release, bot.archive, bot.repo, key, stamp,
                                                            bot.first_number, bot.settings.runtime)
                    try:
                        def current():
                            return has_challenge_folder(bot.archive, key)
                        pulled = []
                        await bot.publisher.publish(parent, entry, enrollment=pulled)
                        card = bot.store.card(parent.id, entry.identifier)
                        thread = await bot.publisher.thread(parent, card.message, entry, card.status,
                                                            enrollment=pulled)
                        if package:
                            handout = next(h for h in entry.handouts if h.name == PACKAGE)
                            await send_package(thread, bot.user.id, handout, package, current=current)
                        if card.status == "unfinished" and current():
                            if active_auto_pull_rule(bot.store, parent.guild.id, parent.id):
                                if not pulled:
                                    await pull_selected_members(bot.store, thread)
                            else:
                                if parent.id not in rosters:
                                    rosters[parent.id] = [m async for m in parent.guild.fetch_members(limit=None)
                                              if parent.permissions_for(m).view_channel]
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
            bot.store.retire_moved(anchor.guild.id, bot.archive, catalog, found)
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
