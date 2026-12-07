"""Download form, the background archive packager and the delivery link."""

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path

import discord

from .archive import competition_order
from .menus import claim, drop_components, drop_view
from .packaging import build_package
from .pull import PullPlan
from .thread_log import capture

log = logging.getLogger(__name__)

SCOPES = {"unfinished": "Unfinished only", "all": "All challenges", "challenge": "One challenge"}
PACKAGE_TTL_HOURS = 168
ATTACH_LIMIT = 8 * 1024 * 1024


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


class DownloadForm(discord.ui.View):
    """One form: competition, scope, transcripts, and the challenge drill-down in place."""

    def __init__(self, downloads, interaction, entries):
        super().__init__(timeout=600)
        self.downloads = downloads
        self.bot = downloads.bot
        self.owner = interaction.user.id
        self.entries = entries
        self.message = None
        events = sorted({key[0] for key in entries}, key=competition_order)
        current = getattr(self.bot.publisher, "current", "")
        self.events = events[:25]
        self.event = current if current in self.events else (self.events[0] if self.events else "")
        self.scope_value = "unfinished"
        self.transcript_value = "on"
        self.category_value = None
        self.challenge_value = None
        self.render()

    def categories(self):
        return sorted({key[1] for key in self.entries if key[0] == self.event})

    def challenges(self):
        return sorted(key[2] for key in self.entries
                      if key[0] == self.event and key[1] == self.category_value)

    def render(self):
        self.clear_items()
        self.competition = discord.ui.Select(
            placeholder="Competition",
            options=[discord.SelectOption(label=event, value=event, default=event == self.event)
                     for event in self.events])
        self.competition.callback = self.pick_competition
        self.add_item(self.competition)
        if self.scope_value == "challenge":
            categories = self.categories()
            if self.category_value not in categories:
                self.category_value = categories[0] if categories else None
                self.challenge_value = None
            self.category = discord.ui.Select(
                placeholder="Category", disabled=not categories,
                options=[discord.SelectOption(label=name, value=name, default=name == self.category_value)
                         for name in categories[:25]] or [discord.SelectOption(label="No category", value="-")])
            self.category.callback = self.pick_category
            self.add_item(self.category)
            names = self.challenges()[:25]
            self.challenge = discord.ui.Select(
                placeholder="Challenge", disabled=not names,
                options=[discord.SelectOption(label=name, value=name, default=name == self.challenge_value)
                         for name in names] or [discord.SelectOption(label="No challenge", value="-")])
            self.challenge.callback = self.pick_challenge
            self.add_item(self.challenge)
        else:
            self.scope = discord.ui.Select(
                placeholder="Scope",
                options=[discord.SelectOption(label=label, value=value, default=value == self.scope_value)
                         for value, label in SCOPES.items()])
            self.scope.callback = self.pick_scope
            self.add_item(self.scope)
        self.transcript = discord.ui.Select(
            placeholder="Thread transcript",
            options=[discord.SelectOption(label="Include transcripts", value="on",
                                          default=self.transcript_value == "on"),
                     discord.SelectOption(label="Skip transcripts", value="off",
                                          default=self.transcript_value == "off")])
        self.transcript.callback = self.pick_transcript
        self.add_item(self.transcript)
        if self.scope_value == "challenge":
            self.back = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary)
            self.back.callback = self.leave_challenge
            self.add_item(self.back)
            self.package = discord.ui.Button(label="Package challenge", style=discord.ButtonStyle.primary,
                                             disabled=self.challenge_value is None)
        else:
            self.package = discord.ui.Button(label="Package", style=discord.ButtonStyle.primary)
        self.package.callback = self.proceed
        self.add_item(self.package)
        return self

    def content(self):
        transcripts = "included" if self.transcript_value == "on" else "skipped"
        if self.scope_value == "challenge":
            picked = f" · {self.challenge_value}" if self.challenge_value else ""
            return (f"Package {self.event} (One challenge). Transcripts {transcripts}.{picked} "
                    "Pick a category and a challenge, then press Package challenge.")
        return (f"Package {self.event} ({SCOPES[self.scope_value]}). "
                f"Transcripts {transcripts}. Press Package.")

    async def refresh(self, interaction):
        self.render()
        await interaction.response.edit_message(content=self.content(), view=self)

    async def pick_competition(self, interaction):
        self.event = self.competition.values[0]
        self.category_value = None
        self.challenge_value = None
        await self.refresh(interaction)

    async def pick_scope(self, interaction):
        self.scope_value = self.scope.values[0]
        self.challenge_value = None
        await self.refresh(interaction)

    async def leave_challenge(self, interaction):
        self.scope_value = "all" if self.scope_value == "challenge" else self.scope_value
        self.challenge_value = None
        await self.refresh(interaction)

    async def pick_category(self, interaction):
        self.category_value = self.category.values[0]
        self.challenge_value = None
        await self.refresh(interaction)

    async def pick_challenge(self, interaction):
        self.challenge_value = self.challenge.values[0]
        await self.refresh(interaction)

    async def pick_transcript(self, interaction):
        self.transcript_value = self.transcript.values[0]
        await self.refresh(interaction)

    async def proceed(self, interaction):
        if self.scope_value == "challenge":
            if not (self.challenge_value and self.category_value):
                await interaction.response.send_message("Pick a category and a challenge first.",
                                                        ephemeral=True)
                return
            key = (self.event, self.category_value, self.challenge_value)
            await drop_components(interaction)
            await self.start(interaction, key[0], "challenge", self.transcript_value == "on", key)
            return
        await drop_components(interaction)
        await self.start(interaction, self.event, self.scope_value, self.transcript_value == "on")

    async def start(self, interaction, event, scope, transcript, challenge=None):
        job_id = await self.downloads.enqueue(interaction, event, scope, transcript, challenge)
        await interaction.response.send_message(
            f"Packaging {event} ({SCOPES[scope]}). Job {job_id}. Use /ctf queue status for progress.",
            ephemeral=True)

    async def interaction_check(self, interaction):
        self.message = getattr(interaction, "message", None) or self.message
        return await claim(interaction, self.owner)

    async def on_timeout(self):
        await drop_view(self.message)

    async def on_error(self, interaction, error, item):
        await self.bot.report_error(interaction, error)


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

    async def open(self, interaction):
        entries = self.bot.challenge_entries(interaction)
        if not entries:
            await interaction.response.send_message("No catalogued challenges are available to you.", ephemeral=True)
            return
        form = DownloadForm(self, interaction, entries)
        await interaction.response.send_message(form.content(), view=form, ephemeral=True)

    async def enqueue(self, interaction, event, scope, thread_log, challenge=None):
        return self.enqueue_request(event, scope, thread_log, interaction.guild_id,
                                    interaction.channel_id, interaction.user.id, challenge)

    def enqueue_request(self, event, scope, thread_log, guild, channel, actor=0, challenge=None):
        job_id = uuid.uuid4().hex[:12]
        config = json.dumps({"event": event, "scope": scope, "thread_log": bool(thread_log),
                             "challenge": list(challenge) if challenge else None})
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
        scope = "all" if config["scope"] == "challenge" else config["scope"]
        plan = PullPlan(event=config["event"], guild=job.guild, channel=job.channel, thread=None,
                        members=[], categories=["*"], scope=scope, mode="now", preset="", entries=[])
        entries = self.bot.pulls.resolve(guild, plan)
        if config.get("challenge"):
            wanted = tuple(config["challenge"])
            entries = [entry for entry in entries if tuple(entry["key"]) == wanted]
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

    async def deliver(self, destination, size):
        """Publish the package off-site and return a download URL, or None."""
        if size <= ATTACH_LIMIT:
            return None
        try:
            from .publish import publish_package
        except ImportError:
            log.warning("The download link module is unavailable")
            return None
        try:
            return await asyncio.to_thread(publish_package, self.bot.settings, destination)
        except Exception:
            log.exception("Cannot publish %s", destination.name)
            return None

    async def announce(self, job, destination, result):
        channel = self.bot.get_channel(job.channel)
        if channel is None:
            return
        size = result.get("bytes", destination.stat().st_size)
        embed = discord.Embed(title="Archive package ready", colour=discord.Colour.green(),
                              description=f"Job {job.id} · {size / 1_048_576:.1f} MB")
        embed.add_field(name="File", value=destination.name)
        embed.add_field(name="Challenges", value=str(result.get("challenges", 0)))
        view = None
        if size <= ATTACH_LIMIT:
            delivery = {"file": discord.File(destination)}
        else:
            url = await self.deliver(destination, size)
            if url:
                view = discord.ui.View()
                view.add_item(discord.ui.Button(label=f"Download · {size / 1_048_576:.1f} MB", url=url,
                                                style=discord.ButtonStyle.link))
            delivery = {}
            if not url:
                embed.add_field(name="Download", value="The download link is unavailable; ask a manager.",
                                inline=False)
        try:
            await channel.send(embed=embed, view=view, **delivery)
        except discord.HTTPException:
            log.exception("Cannot deliver the package")
