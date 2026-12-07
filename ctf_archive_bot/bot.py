import asyncio
import json
import logging
import math
from collections import Counter

import discord
from discord import app_commands

from .archive import atomic_write, competition_order, has_challenge_folder, read_catalog
from .discord_sync import CHANNEL_TYPES, Publisher, enroll_members, marked_status
from .picker import Picker
from .state import Store
from .sync import CATALOG, reconcile
from .thread_status import ThreadStatusSync
from .watch import ArchiveWatcher

log = logging.getLogger(__name__)


class Bot(discord.Client):
    def __init__(self, settings):
        repo, archive, channel_id = settings.repo, settings.archive, settings.channel_id
        current, remote, branch, publish = settings.current, settings.remote, settings.branch, settings.publish
        first_number = settings.first_number
        self.settings = settings
        self.token = settings.token
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        super().__init__(intents=intents, chunk_guilds_at_startup=False, allowed_mentions=discord.AllowedMentions.none())
        self.repo, self.archive, self.anchor_id = repo, archive, channel_id
        self.first_number = first_number
        self.remote, self.branch, self.publish_catalog = remote, branch, publish
        self.store = Store(settings.db_path)
        self.work = asyncio.Lock()
        self.publisher = Publisher(self, self.store, repo, archive, current)
        self.tree = app_commands.CommandTree(self)
        self.tree.on_error = self.report_error
        self.online = False
        self.watcher = ArchiveWatcher(self)
        self.thread_status = ThreadStatusSync(self)
        self.background = []

    async def setup_hook(self):
        anchor = await self.fetch_channel(self.anchor_id)
        if not isinstance(anchor, CHANNEL_TYPES):
            raise ValueError("The configured competition channel must be a text or forum channel")
        self.store.bind(anchor.guild.id, self.publisher.current, anchor.id)
        self.register(anchor.guild)
        await self.tree.sync(guild=anchor.guild)
        self.background = [asyncio.create_task(self.watcher.run()), asyncio.create_task(self.heartbeat()),
                           asyncio.create_task(self.thread_status.run(anchor.guild.id))]

    def register(self, guild):
        group = app_commands.Group(name="ctf", description="Competition challenge archive")
        group.command(name="refresh", description="Compare the archive with the catalog and publish challenges")(self.refresh)
        group.command(name="status", description="Check the bot connection, archive watcher and latest scans")(self.show_status)
        group.command(name="update", description="Choose a competition, category and challenge to update")(self.update_challenge)
        self.tree.add_command(group, guild=guild)

    async def publish_commands(self):
        """Log in once, register the guild commands and leave without starting the bot."""
        await self.login(self.token)
        try:
            channel = await self.fetch_channel(self.anchor_id)
            self.register(channel.guild)
            await self.tree.sync(guild=channel.guild)
        finally:
            await self.close()

    async def on_raw_thread_update(self, payload):
        name = payload.data.get("name", "")
        if not marked_status(name):
            return
        channels = self.store.channels(payload.guild_id, self.first_number)
        if payload.parent_id in channels.values():
            path = self.thread_status.tracked(channels)[payload.parent_id].get(payload.thread_id)
            await self.thread_status.observe(payload.parent_id, payload.thread_id, name, path)

    async def on_ready(self):
        self.online = True

    async def on_resumed(self):
        self.online = True

    async def on_disconnect(self):
        self.online = False

    def write_health(self):
        raw = json.dumps(dict(self.watcher.snapshot(), last_thread_scan=self.thread_status.last_scan),
                         ensure_ascii=False).encode()
        atomic_write(self.repo / ".runtime" / "health.json", raw)

    async def heartbeat(self):
        while True:
            try:
                self.write_health()
            except OSError:
                log.exception("Cannot update desktop status")
            await asyncio.sleep(5)

    async def show_status(self, interaction: discord.Interaction):
        watch = self.watcher
        latency = f" · {round(self.latency * 1000)} ms" if math.isfinite(self.latency) else ""
        last = f"<t:{watch.last_scan}:R>" if watch.last_scan else "starting up"
        embed = discord.Embed(title="CTF Archive Bot · Online", colour=discord.Colour.green(),
                              description=f"Connected to Discord{latency}")
        embed.add_field(name="Competition", value=self.publisher.current)
        embed.add_field(name="Archive watcher", value=watch.state[:1024])
        embed.add_field(name="Pending challenges", value=str(watch.pending))
        embed.add_field(name="Last archive scan", value=last)
        scanned = self.thread_status.last_scan
        embed.add_field(name="Last thread status scan", value=f"<t:{scanned}:R>" if scanned else "starting up")
        if self.user:
            embed.set_thumbnail(url=self.user.display_avatar.url)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    def available(self, interaction):
        if not isinstance(interaction.user, discord.Member) or not interaction.guild:
            return {}
        result = {}
        for event, ident in self.store.channels(interaction.guild_id, self.first_number).items():
            channel = interaction.guild.get_channel(ident)
            if isinstance(channel, CHANNEL_TYPES):
                permissions = channel.permissions_for(interaction.user)
                if permissions.view_channel and permissions.send_messages_in_threads:
                    result[event] = channel
        return result

    async def update_challenge(self, interaction: discord.Interaction):
        available = self.available(interaction)
        catalog = read_catalog(self.repo / ".runtime" / CATALOG, self.first_number)
        entries = {k: v for k, v in catalog.items() if k[0] in available and has_challenge_folder(self.archive, k)}
        if not entries:
            await interaction.response.send_message("No challenges available. A server manager can run /ctf refresh.",
                                                    ephemeral=True)
            return
        picker = Picker(self, interaction, entries)
        await interaction.response.send_message(picker.content(), view=picker, ephemeral=True)

    async def refresh(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Manage Server permission is required to refresh.", ephemeral=True)
            return
        if self.work.locked():
            await interaction.response.send_message("An archive update is already running. Try again shortly.",
                                                    ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.work:
            result = await asyncio.to_thread(reconcile, self.repo, self.archive, self.remote, self.branch,
                                             self.publish_catalog, self.first_number)
            counts = Counter()
            failures = []
            anchor = self.get_channel(self.anchor_id)
            if not isinstance(anchor, CHANNEL_TYPES) or anchor.guild.id != interaction.guild_id:
                raise ValueError("Competition channel is unavailable")
            known = self.store.channels(anchor.guild.id)
            events = sorted({k[0] for k in result.device}, key=competition_order)
            enrollment = []
            for event in events:
                try:
                    parent = await self.publisher.parent(anchor, event, known)
                except (discord.HTTPException, ValueError) as exc:
                    failures.append(f"{event} ({type(exc).__name__})")
                    log.exception("Cannot prepare competition channel %s", event)
                    continue
                for key, entry in result.device.items():
                    if key[0] != event:
                        continue
                    try:
                        counts[await self.publisher.publish(parent, entry)] += 1
                        card = self.store.card(parent.id, entry.identifier)
                        if card.status == "unfinished":
                            enrollment.append((parent, card.message, key))
                    except (discord.HTTPException, OSError, ValueError) as exc:
                        failures.append(f"{'/'.join(key)} ({type(exc).__name__})")
                        log.exception("Cannot publish %s", key)
            if enrollment:
                await interaction.edit_original_response(content=(
                    f"{len(enrollment)} challenge threads ready. Checking server membership…"))
                roster = [member async for member in anchor.guild.fetch_members(limit=None)]
                eligible = {}
                for parent, thread_id, key in enrollment:
                    if not has_challenge_folder(self.archive, key):
                        continue
                    if parent.id not in eligible:
                        eligible[parent.id] = [m for m in roster if parent.permissions_for(m).view_channel]
                    try:
                        thread = await self.fetch_channel(thread_id)
                        if not isinstance(thread, discord.Thread) or thread.parent_id != parent.id:
                            raise ValueError("Challenge thread belongs to another channel")
                        added, failed = await enroll_members(thread, eligible[parent.id],
                                                             current=lambda: has_challenge_folder(self.archive, key))
                        counts["joined"] += added
                        counts["member_errors"] += failed
                    except (ValueError, discord.HTTPException) as exc:
                        failures.append(f"Thread enrollment {thread_id} ({type(exc).__name__})")
                        log.exception("Cannot reconcile thread membership")
            self.store.retire_moved(anchor.guild.id, self.archive, result.entries, result.device)
            message = (f"Local catalog · {len(result.entries)} challenges, {result.added} added, "
                       f"{result.changed} changed.\nDiscord · {counts['posted']} posted, "
                       f"{counts['updated']} updated, {counts['unchanged']} unchanged.\n"
                       f"Membership · {counts['joined']} added, {counts['member_errors']} failed.")
            if self.remote:
                action = "Catalog pushed." if result.github_changed else "Branch unchanged."
                message += (f"\nGit comparison · {result.device_only} device only, "
                            f"{result.from_remote} upstream only, {result.different} different. {action}")
            if failures:
                message += f"\n{len(failures)} failed. Run refresh to retry.\n" + "\n".join(failures[:3])
            log.info("Refresh complete: %s", message)
            if not interaction.is_expired():
                await interaction.edit_original_response(content=message[:1950])

    async def report_error(self, interaction, error):
        cause = getattr(error, "original", error)
        log.error("Discord action failed", exc_info=(type(cause), cause, cause.__traceback__))
        message = "Update incomplete. Check the bot log and retry."
        if isinstance(cause, (ValueError, RuntimeError)):
            message = str(cause)[:1500]
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def close(self):
        for task in self.background:
            task.cancel()
        await asyncio.gather(*self.background, return_exceptions=True)
        self.online = False
        try:
            self.write_health()
        except OSError:
            log.exception("Cannot write offline status")
        try:
            await super().close()
        finally:
            self.store.db.close()
