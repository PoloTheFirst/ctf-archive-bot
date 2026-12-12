"""Bulk pull: turn a member selection and challenge filters into a queued enrollment job."""

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any

import discord

from .archive import has_challenge_folder, read_catalog
from .discord_sync import CHANNEL_TYPES, clip, enroll_members
from .sync import CATALOG

log = logging.getLogger(__name__)

MODES = {"now": "Add members now", "save": "Save as a preset", "both": "Add now and save"}
SCOPES = {"unfinished": "Unfinished only", "all": "All challenges", "thread": "Current thread only"}
CAP_HEADROOM = 950


def eta_seconds(entries, members):
    return max(5, round(entries * (0.8 + 0.35 * max(1, members))))


@dataclass
class PullPlan:
    event: str
    guild: int
    channel: int | None
    thread: int | None
    members: list[int]
    categories: list[str]
    scope: str
    mode: str
    preset: str
    entries: list[dict] = field(default_factory=list)

    def to_json(self):
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("Unreadable pull configuration") from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError("Unreadable pull configuration")
        known: dict[str, Any] = {name: data.get(name) for name in cls.__dataclass_fields__}
        return cls(**known)


class PullQueue:
    """Serial worker so two pulls never race on the same thread."""

    def __init__(self, bot):
        self.bot = bot
        self.items: asyncio.Queue[tuple[str, PullPlan]] = asyncio.Queue()
        self.task = None
        self.current = None

    def start(self):
        self.task = asyncio.create_task(self.run())
        return self.task

    async def resume(self):
        for job in reversed(self.bot.store.recent_jobs(50)):
            if job.kind not in {"pull", "crawl"} or job.state not in {"queued", "running"}:
                continue
            try:
                plan = PullPlan.from_json(job.config)
            except ValueError:
                self.bot.store.update_job(
                    job.id, state="failed", error="unreadable configuration", finished_at=int(time.time())
                )
                continue
            self.bot.store.update_job(job.id, state="queued", started_at=None)
            await self.items.put((job.id, plan))
            log.info("Resumed pull job %s", job.id)

    async def enqueue(self, plan, actor, kind="pull"):
        job_id = uuid.uuid4().hex[:12]
        self.bot.store.create_job(job_id, kind, plan.guild, plan.channel, actor, plan.to_json())
        self.bot.store.update_job(job_id, total=len(plan.entries))
        await self.items.put((job_id, plan))
        return job_id

    async def run(self):
        while True:
            job_id, plan = await self.items.get()
            self.current = job_id
            try:
                await self.execute(job_id, plan)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Pull job %s failed", job_id)
                self.bot.store.update_job(
                    job_id, state="failed", error=str(exc)[:500], finished_at=int(time.time())
                )
            finally:
                self.current = None
                self.items.task_done()

    async def execute(self, job_id, plan):
        store = self.bot.store
        store.update_job(job_id, state="running", started_at=int(time.time()))
        guild = self.bot.get_guild(plan.guild)
        if guild is None:
            raise ValueError("The server is unavailable")
        eligible = await self.audience(guild, plan.members)
        if not eligible:
            raise ValueError("None of the selected members can be resolved any more")
        await self.headroom(guild, {entry["parent"] for entry in plan.entries})
        actor = store.job(job_id).requested_by
        added = failed = done = 0
        for entry in plan.entries:
            parent = guild.get_channel(entry["parent"]) or await self.bot.fetch_channel(entry["parent"])
            challenge = read_catalog(self.bot.settings.runtime / CATALOG, self.bot.first_number).get(
                tuple(entry["key"])
            )
            if challenge is None:
                failed += 1
                continue
            thread = await self.thread_for(parent, challenge, invoker=actor)
            try:
                joined, errors = await enroll_members(
                    thread,
                    [m for m in eligible if parent.permissions_for(m).view_channel],
                    current=lambda challenge=challenge: has_challenge_folder(
                        self.bot.archive, challenge.key, getattr(self.bot.publisher, "paths", None)
                    ),
                )
                added += joined
                failed += errors
            except discord.HTTPException as exc:
                failed += len(eligible)
                log.warning("Pull %s failed for %s: %s", job_id, challenge.identifier, exc)
            done += 1
            store.update_job(job_id, progress=done)
        store.update_job(
            job_id, state="done", finished_at=int(time.time()), artifact=f"members={added} errors={failed}"
        )
        await self.announce(plan, job_id, len(eligible), added, failed)

    async def thread_for(self, parent, challenge, *, invoker=None):
        card = self.bot.store.card(parent.id, challenge.identifier)
        if card and card.message:
            thread = await self.bot.fetch_channel(card.message)
            if isinstance(thread, discord.Thread) and thread.parent_id == parent.id:
                return thread
        await self.bot.publisher.publish(parent, challenge, invoker=invoker, auto_pull=False)
        card = self.bot.store.card(parent.id, challenge.identifier)
        if card is None or card.message is None:
            raise ValueError("A challenge thread could not be created")
        thread = await self.bot.fetch_channel(card.message)
        if not isinstance(thread, discord.Thread):
            raise ValueError("A challenge thread could not be created")
        return thread

    async def audience(self, guild, ids):
        found = []
        for ident in ids:
            member = guild.get_member(ident)
            role = guild.get_role(ident)
            if role is not None:
                found.extend(role.members)
            elif member is not None:
                found.append(member)
            else:
                try:
                    found.append(await guild.fetch_member(ident))
                except discord.HTTPException:
                    log.warning("Selected member %s is gone", ident)
        unique = {member.id: member for member in found if not member.bot}
        return list(unique.values())

    async def headroom(self, guild, parents):
        active = await guild.active_threads()
        counts = Counter(thread.parent_id for thread in active)
        for parent in parents:
            if counts[parent] >= CAP_HEADROOM:
                raise ValueError(
                    f"Channel {parent} is close to the 1000 active thread limit. "
                    "Archive finished threads and pull in smaller batches."
                )

    async def announce(self, plan, job_id, members, added, failed):
        channel = self.bot.get_channel(plan.channel) if plan.channel else None
        if channel is None:
            return
        text = (
            f"Pull {job_id} finished · {len(plan.entries)} threads, {members} members, "
            f"{added} added, {failed} failed."
        )
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Cannot announce pull %s", job_id)


class PullModal(discord.ui.Modal):
    def __init__(self, pulls, interaction, categories, preset=None):
        super().__init__(title="Pull members into threads", timeout=900)
        self.pulls = pulls
        self.guild_id = interaction.guild_id
        self.channel_id = interaction.channel_id
        self.thread = interaction.channel.id if isinstance(interaction.channel, discord.Thread) else None
        self.members = discord.ui.MentionableSelect(min_values=1, max_values=10)
        options = [discord.SelectOption(label="All categories", value="*", default=True)]
        options += [discord.SelectOption(label=clip(name, 100), value=name) for name in categories[:24]]
        self.categories = discord.ui.Select(
            placeholder="Categories", min_values=1, max_values=len(options), options=options
        )
        self.mode = discord.ui.Select(
            options=[discord.SelectOption(label=label, value=value) for value, label in MODES.items()]
        )
        scopes = [
            discord.SelectOption(label=label, value=value)
            for value, label in SCOPES.items()
            if value != "thread" or self.thread is not None
        ]
        self.scope = discord.ui.Select(options=scopes)
        self.preset = discord.ui.TextInput(
            required=False,
            max_length=40,
            placeholder="Rule name, for example reviewers",
            default=preset.name if preset else "",
        )
        self.add_item(
            discord.ui.Label(
                text="Members", description="People or roles to add to every thread", component=self.members
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Categories", description="All categories or a selection", component=self.categories
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Mode", component=self.mode, description="Adding now queues the pull immediately"
            )
        )
        self.add_item(discord.ui.Label(text="Filter", component=self.scope))
        self.add_item(
            discord.ui.Label(
                text="Preset name", description="Optional, required when saving", component=self.preset
            )
        )

    async def on_submit(self, interaction):
        categories = list(self.categories.values)
        if "*" in categories:
            categories = ["*"]
        plan = PullPlan(
            event=self.pulls.bot.publisher.current,
            guild=self.guild_id,
            channel=self.channel_id,
            thread=self.thread,
            members=list(self.members.values),
            categories=categories,
            scope=self.scope.values[0],
            mode=self.mode.values[0],
            preset=self.preset.value.strip(),
        )
        await self.pulls.preview(interaction, plan)


class ConfirmView(discord.ui.View):
    def __init__(self, pulls, plan, owner):
        super().__init__(timeout=900)
        self.pulls, self.plan, self.owner = pulls, plan, owner

    async def interaction_check(self, interaction):
        return interaction.user.id == self.owner

    @discord.ui.button(label="Confirm & queue", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        await interaction.response.defer()
        try:
            await self.pulls.enqueue(interaction, self.plan, self)
        except ValueError as exc:
            await interaction.followup.send(str(exc)[:1500], ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="Pull cancelled.", view=None)


class Pulls:
    def __init__(self, bot):
        self.bot = bot
        self.queue = PullQueue(bot)

    def catalog(self):
        return read_catalog(self.bot.settings.runtime / CATALOG, self.bot.first_number)

    async def open_modal(self, interaction, preset_name=None):
        event = self.bot.publisher.current
        catalog = self.catalog()
        categories = sorted({key[1] for key in catalog if key[0] == event}, key=str.casefold)
        preset = None
        if preset_name:
            preset = self.bot.store.presets(interaction.guild_id, event).get(preset_name)
            if preset is None:
                await interaction.response.send_message("No pull preset with that name.", ephemeral=True)
                return
        await interaction.response.send_modal(PullModal(self, interaction, categories, preset))

    def resolve(self, guild, plan):
        catalog = self.catalog()
        store = self.bot.store
        entries = []
        if plan.scope == "thread":
            thread = self.bot.get_channel(plan.thread) if plan.thread else None
            row = store.card_by_message(getattr(thread, "parent_id", 0), getattr(thread, "id", 0))
            if row is None or thread is None:
                raise ValueError("This thread is not tracked by the archive bot")
            by_identifier = {entry.identifier: entry for entry in catalog.values()}
            entry = by_identifier.get(row[0])
            if entry is None:
                raise ValueError("The challenge for this thread is no longer in the catalog")
            parent = guild.get_channel(thread.parent_id)
            return [{"parent": parent.id, "key": list(entry.key), "identifier": entry.identifier}]
        parents = {}
        for event_name, ident in store.channels(guild.id, self.bot.first_number).items():
            channel = guild.get_channel(ident)
            if isinstance(channel, CHANNEL_TYPES):
                parents[event_name] = channel
        parent = parents.get(plan.event)
        if parent is None:
            raise ValueError("The competition channel is unavailable")
        for key, entry in sorted(catalog.items()):
            if key[0] != plan.event or not has_challenge_folder(
                self.bot.archive, key, getattr(self.bot.publisher, "paths", None)
            ):
                continue
            if plan.categories != ["*"] and key[1] not in plan.categories:
                continue
            card = store.card(parent.id, entry.identifier)
            if plan.scope == "unfinished" and card is not None and card.status != "unfinished":
                continue
            entries.append({"parent": parent.id, "key": list(key), "identifier": entry.identifier})
        return entries

    def describe(self, plan, entries, members):
        people = []
        for ident in plan.members:
            member = self.bot.get_user(ident)
            people.append(member.display_name if member else str(ident))
        return (
            "**Pull preview**\n"
            f"Competition · {plan.event}\n"
            f"Members · {len(members)} resolved from {len(plan.members)} selections\n"
            f"Challenges · {len(entries)}\n"
            f"Filter · {SCOPES[plan.scope]} · Mode · {MODES[plan.mode]}\n"
            f"Queue ETA · about {eta_seconds(len(entries), len(members))} s\n"
            f"Preset · {clip(plan.preset, 60) if plan.preset else 'not saved'}\n"
            "Confirm to queue the pull for this server."
        )

    async def preview(self, interaction, plan):
        guild = self.bot.get_guild(plan.guild)
        if guild is None:
            raise ValueError("The server is unavailable")
        plan.entries = self.resolve(guild, plan)
        if not plan.entries:
            await interaction.response.send_message("No challenge threads match this filter.", ephemeral=True)
            return
        members = await self.queue.audience(guild, plan.members)
        if not members:
            await interaction.response.send_message(
                "None of the selected members can be resolved.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            self.describe(plan, plan.entries, members),
            view=ConfirmView(self, plan, interaction.user.id),
            ephemeral=True,
        )

    async def enqueue(self, interaction, plan, view):
        if plan.mode in {"save", "both"}:
            if not plan.preset:
                raise ValueError("Name the preset before saving the rule")
            self.bot.store.save_preset(
                plan.guild, plan.event, plan.preset, plan.to_json(), interaction.user.id
            )
        job = await self.queue.enqueue(plan, interaction.user.id)
        view.stop()
        await interaction.followup.send(
            f"Queued pull {job} · {len(plan.entries)} threads · "
            f"about {eta_seconds(len(plan.entries), len(plan.members))} s. Follow it with /ctf queue status.",
            ephemeral=True,
        )

    def presets(self, guild_id):
        return self.bot.store.presets(guild_id, self.bot.publisher.current)
