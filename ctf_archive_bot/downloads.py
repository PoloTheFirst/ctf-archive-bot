"""Download modal and the background archive packager."""

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path

import discord
from discord import app_commands

from .packaging import build_package
from .pull import PullPlan
from .thread_log import capture

log = logging.getLogger(__name__)

SCOPES = {"unfinished": "Unfinished only", "all": "All challenges"}
PACKAGE_TTL_HOURS = 168


def sweep_packages(directory, ttl_hours=PACKAGE_TTL_HOURS, now=None):
    """Delete packaged archives older than the retention window."""
    cutoff = int(time.time() if now is None else now) - max(1, int(ttl_hours)) * 3600
    removed = []
    folder = Path(directory)
    if not folder.is_dir():
        return removed
    for package in folder.glob("*.tar.gz"):
        try:
            if int(package.stat().st_mtime) < cutoff:
                package.unlink()
                removed.append(package.name)
        except OSError:
            log.warning("Cannot remove expired package %s", package)
    return removed


class DownloadModal(discord.ui.Modal):
    def __init__(self, downloads, event):
        super().__init__(title="Package the archive", timeout=600, custom_id="download:set")
        self.downloads = downloads
        self.event = discord.ui.Label(
            text="Competition",
            description="The event folder name, for example 4-bi0sCTF",
            component=discord.ui.TextInput(default=event, max_length=100),
        )
        self.scope = discord.ui.Label(
            text="Scope",
            component=discord.ui.Select(options=[discord.SelectOption(label=label, value=value)
                                                 for value, label in SCOPES.items()]),
        )
        self.thread_log = discord.ui.Label(
            text="Thread transcript",
            description="Adds a capped transcript to every challenge folder.",
            component=discord.ui.Select(options=[discord.SelectOption(label="Include", value="on"),
                                                 discord.SelectOption(label="Skip", value="off")]),
        )
        for item in (self.event, self.scope, self.thread_log):
            self.add_item(item)

    async def on_submit(self, interaction):
        event = str(self.event.component.value).strip()
        scope = self.scope.component.values[0]
        thread_log = self.thread_log.component.values[0] == "on"
        job_id = await self.downloads.enqueue(interaction, event, scope, thread_log)
        await interaction.response.send_message(
            f"Packaging {event} ({SCOPES[scope]}). Job {job_id}. Use /ctf queue status for progress.", ephemeral=True)


class Downloads:
    def __init__(self, bot):
        self.bot = bot
        self.items = asyncio.Queue()
        self.task = None

    def start(self):
        self.sweep()
        self.task = asyncio.create_task(self.run())
        return self.task

    def sweep(self):
        ttl = getattr(self.bot.settings, "package_ttl_hours", PACKAGE_TTL_HOURS) or PACKAGE_TTL_HOURS
        try:
            return sweep_packages(self.bot.settings.runtime / "packages", ttl)
        except OSError:
            log.warning("Cannot sweep expired packages")
            return []

    async def enqueue(self, interaction, event, scope, thread_log):
        return self.enqueue_request(event, scope, thread_log, interaction.guild_id,
                                    interaction.channel_id, interaction.user.id)

    def enqueue_request(self, event, scope, thread_log, guild, channel, actor=0):
        job_id = uuid.uuid4().hex[:12]
        config = json.dumps({"event": event, "scope": scope, "thread_log": bool(thread_log)})
        self.bot.store.create_job(job_id, "archive", guild, channel, actor, config)
        self.items.put_nowait(job_id)
        return job_id

    async def run(self):
        while True:
            job_id = await self.items.get()
            try:
                await self.execute(job_id)
            except Exception as error:
                log.exception("Archive job %s failed", job_id)
                self.bot.store.update_job(job_id, state="failed", error=str(error)[:500],
                                          finished_at=int(time.time()))
            finally:
                self.sweep()
                self.items.task_done()

    async def execute(self, job_id):
        job = self.bot.store.job(job_id)
        if job is None:
            return
        config = json.loads(job.config)
        started = int(time.time())
        self.bot.store.update_job(job_id, state="running", started_at=started)
        guild = self.bot.get_guild(job.guild)
        if guild is None:
            raise ValueError("The guild is unavailable")
        plan = PullPlan(event=config["event"], guild=job.guild, channel=job.channel, thread=None,
                        members=[], categories=["*"], scope=config["scope"], mode="now", preset="", entries=[])
        entries = self.bot.pulls.resolve(guild, plan)
        if not entries:
            raise ValueError("No challenges matched this package")
        catalog = self.bot.pulls.catalog()
        parent = job.channel
        pairs, logs = [], {}
        for index, entry in enumerate(entries, start=1):
            key = tuple(entry["key"])
            challenge = catalog[key]
            card = self.bot.store.card(parent, challenge.identifier)
            pairs.append((key, card.status if card is not None else "unfinished"))
            if config["thread_log"] and card is not None and card.message:
                try:
                    thread = await self.bot.fetch_channel(card.message)
                    logs[key] = await capture(thread, limit=self.bot.settings.thread_log_limit)
                except (discord.HTTPException, AttributeError):
                    log.warning("No transcript for %s", "/".join(key))
            self.bot.store.update_job(job_id, progress=index, total=len(entries))
        destination = self.bot.settings.runtime / "packages" / f"{job_id}.tar.gz"
        result = await asyncio.to_thread(
            build_package, self.bot.archive, destination, event=config["event"], scope=config["scope"],
            entries=pairs, thread_logs=logs, include_thread_log=config["thread_log"])
        self.bot.store.update_job(job_id, state="done", progress=len(entries), total=len(entries),
                                  artifact=str(destination), artifact_sha256=result.get("sha256"),
                                  artifact_bytes=result.get("bytes"), finished_at=int(time.time()))
        await self.announce(job, destination, result)

    async def announce(self, job, destination, result):
        channel = self.bot.get_channel(job.channel)
        if channel is None:
            return
        size = result.get("bytes", destination.stat().st_size)
        embed = discord.Embed(title="Archive package ready", colour=discord.Colour.green(),
                              description=f"Job {job.id} · {size / 1_048_576:.1f} MB")
        embed.add_field(name="File", value=destination.name)
        embed.add_field(name="Challenges", value=str(result.get("files", 0)))
        try:
            if size <= 8 * 1024 * 1024:
                await channel.send(embed=embed, file=discord.File(destination))
            else:
                await channel.send(embed=embed)
        except discord.HTTPException:
            log.exception("Cannot deliver the package")
