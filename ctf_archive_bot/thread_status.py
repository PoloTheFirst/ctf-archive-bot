import asyncio
import logging
import time

import discord

from .archive import challenge_id, has_challenge_folder, read_catalog
from .discord_sync import marked_status
from .sync import CATALOG

log = logging.getLogger(__name__)


class ThreadStatusSync:
    def __init__(self, bot):
        self.bot = bot
        self.last_scan = 0

    def tracked(self, channels):
        catalog = read_catalog(self.bot.repo / ".runtime" / CATALOG, self.bot.first_number)
        paths = {parent: {} for parent in channels.values()}
        for key, entry in catalog.items():
            if key[0] in channels and has_challenge_folder(self.bot.archive, key):
                paths[channels[key[0]]][entry.identifier] = key
        tracked = {}
        for parent, active in paths.items():
            messages = self.bot.store.tracked_threads(parent)
            tracked[parent] = {message: active[ident] for message, ident in messages.items() if ident in active}
        return tracked

    async def observe(self, parent, thread_id, name, path):
        mark = marked_status(name)
        if not mark or path is None:
            return
        key = challenge_id(path)
        async with self.bot.publisher.status_lock:
            card = self.bot.store.card(parent, key)
            if not card or card.message != thread_id or card.status != card.applied or card.status == mark:
                return
            # The event or list response may predate a picker edit. Confirm the current title under its lock.
            thread = await self.bot.fetch_channel(thread_id)
            if isinstance(thread, discord.Thread) and thread.parent_id == parent:
                current = marked_status(thread.name)
                if current and current != card.status and has_challenge_folder(self.bot.archive, path):
                    self.bot.store.checkpoint(parent, key, status=current, applied=current)

    async def scan(self, guild):
        store = self.bot.store
        remaining = self.tracked(store.channels(guild.id, self.bot.first_number))

        async def inspect(thread):
            key = remaining.get(thread.parent_id, {}).pop(thread.id, None)
            if key is not None:
                try:
                    await self.observe(thread.parent_id, thread.id, thread.name, key)
                except (discord.NotFound, discord.Forbidden):
                    log.warning("Cannot read tracked thread %s", thread.id)

        for thread in await guild.active_threads():
            await inspect(thread)
        for parent, missing in remaining.items():
            channel = guild.get_channel(parent)
            if not missing or channel is None:
                continue
            try:
                async for thread in channel.archived_threads(limit=None):
                    await inspect(thread)
                    if not missing:
                        break
            except (discord.NotFound, discord.Forbidden):
                log.warning("Cannot list archived threads in %s", parent)
        self.last_scan = int(time.time())

    async def run(self, guild_id):
        while True:
            await self.bot.wait_until_ready()
            guild = self.bot.get_guild(guild_id)
            if guild is not None and not guild.unavailable:
                try:
                    await self.scan(guild)
                except Exception:
                    log.exception("Will retry the thread status scan")
            await asyncio.sleep(300)
