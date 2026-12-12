"""Event alarms: modal, confirmation card and reminder scheduler."""

import asyncio
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime

import discord

from .pull import PullPlan

log = logging.getLogger(__name__)

OFFSETS = (86400, 21600, 3600, 900, 300, 0)
OFFSET_LABELS = {86400: "T-24h", 21600: "T-6h", 3600: "T-1h", 900: "T-15m", 300: "T-5m", 0: "T-0"}
DEFAULT_OFFSETS = (3600, 0)
TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?(?:\s*(UTC|Z|[+-]\d{2}:?\d{2}))?$"
)
MIN_LEAD = 60


def parse_time(text):
    """Accept YYYY-MM-DD HH:MM UTC, an explicit offset, or a Unix timestamp."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Enter a start time")
    if raw.isdecimal():
        value = int(raw)
        if value < 1_000_000_000:
            raise ValueError("A Unix timestamp must be in seconds")
        return value
    match = TIME_RE.match(raw)
    if not match:
        raise ValueError("Use YYYY-MM-DD HH:MM UTC, +08:00 style offsets, or a Unix timestamp")
    year, month, day, hour, minute, second, zone = match.groups()
    offset = 0
    if zone and zone not in ("UTC", "Z"):
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        offset = sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    stamp = int(datetime_utc(int(year), int(month), int(day), int(hour), int(minute), int(second or 0)))
    return stamp - offset


def datetime_utc(year, month, day, hour, minute, second):
    from calendar import timegm

    return timegm((year, month, day, hour, minute, second))


def describe(stamp):
    return f"<t:{stamp}:F> (<t:{stamp}:R>)"


def slugify(name):
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug or "event"


def reminder_line(offset):
    return "now" if offset == 0 else OFFSET_LABELS.get(offset, f"T-{offset}s")


def alarm_embed(alarm):
    start = int(alarm.start_at)
    lines = [f"Start: {describe(start)}"]
    if alarm.ctftime_id:
        lines.append(f"CTFtime: https://ctftime.org/event/{alarm.ctftime_id}")
    if alarm.end_at:
        lines.append(f"End: {describe(int(alarm.end_at))}")
    offsets = json.loads(alarm.offsets)
    lines.append("Reminders: " + ", ".join(reminder_line(int(value)) for value in offsets))
    lines.append(f"Channel: <#{alarm.channel}>")
    if alarm.mention:
        lines.append(f"Mention: <@&{alarm.mention}>")
    lines.append(f"Discord scheduled event: {'on' if alarm.sync_event else 'off'}")
    lines.append(f"Auto-crawl at T-0: {'on' if alarm.auto_crawl else 'off'}")
    return discord.Embed(
        title=f"Alarm · {alarm.event_name}", colour=discord.Colour.blurple(), description="\n".join(lines)
    )


class EndModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="Event end time", timeout=300, custom_id="alarm:end")
        self.view_ref = view
        default = describe(view.draft["end_at"]) if view.draft.get("end_at") else ""
        self.end = discord.ui.Label(
            text="End time",
            description="Same formats as the start time. Leave empty to clear.",
            component=discord.ui.TextInput(
                placeholder="2026-01-03 12:00 UTC", default=default, required=False
            ),
        )
        self.add_item(self.end)

    async def on_submit(self, interaction):
        raw = str(self.end.component.value or "").strip()
        try:
            self.view_ref.draft["end_at"] = parse_time(raw) if raw else None
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await self.view_ref.refresh(interaction)


class AlarmConfirm(discord.ui.View):
    def __init__(self, alarms, draft, actor):
        super().__init__(timeout=900)
        self.alarms = alarms
        self.draft = draft
        self.actor = actor

    def embed(self):
        lines = [
            f"Event: {self.draft['name']}",
            f"Start: {describe(self.draft['start_at'])}",
            f"Channel: <#{self.draft['channel']}>",
            "Reminders: " + ", ".join(reminder_line(value) for value in self.draft["offsets"]),
        ]
        if self.draft.get("mention"):
            lines.append(f"Mention: <@&{self.draft['mention']}>")
        if self.draft.get("end_at"):
            lines.append(f"End: {describe(int(self.draft['end_at']))}")
        lines.append(f"Discord scheduled event: {'on' if self.draft['sync_event'] else 'off'}")
        lines.append(f"Auto-crawl at T-0: {'on' if self.draft['auto_crawl'] else 'off'}")
        if self.draft.get("ctftime_id"):
            lines.append(f"CTFtime: https://ctftime.org/event/{self.draft['ctftime_id']}")
        return discord.Embed(
            title="Confirm alarm", colour=discord.Colour.blurple(), description="\n".join(lines)
        )

    async def refresh(self, interaction):
        self.sync_event.style = (
            discord.ButtonStyle.success if self.draft["sync_event"] else discord.ButtonStyle.secondary
        )
        self.auto_crawl.style = (
            discord.ButtonStyle.success if self.draft["auto_crawl"] else discord.ButtonStyle.secondary
        )
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Sync scheduled event", style=discord.ButtonStyle.secondary)
    async def sync_event(self, interaction, button):
        self.draft["sync_event"] = not self.draft["sync_event"]
        await self.refresh(interaction)

    @discord.ui.button(label="Auto-crawl at T-0", style=discord.ButtonStyle.secondary)
    async def auto_crawl(self, interaction, button):
        self.draft["auto_crawl"] = not self.draft["auto_crawl"]
        await self.refresh(interaction)

    @discord.ui.button(label="Set end time", style=discord.ButtonStyle.secondary)
    async def set_end(self, interaction, button):
        await interaction.response.send_modal(EndModal(self))

    @discord.ui.button(label="Save alarm", style=discord.ButtonStyle.success)
    async def save(self, interaction, button):
        draft = dict(self.draft)
        alarm_id = uuid.uuid4().hex[:12]
        self.alarms.bot.store.add_alarm(
            alarm_id,
            interaction.guild_id,
            draft["channel"],
            slugify(draft["name"]),
            draft["name"],
            draft["start_at"],
            draft.get("end_at"),
            draft.get("ctftime_id"),
            json.dumps(sorted(draft["offsets"], reverse=True)),
            draft.get("mention"),
            draft["sync_event"],
            draft["auto_crawl"],
            interaction.user.id,
        )
        for child in self.children:
            child.disabled = True
        note = ""
        if draft["sync_event"]:
            try:
                await self.alarms.create_event(interaction.guild, draft)
            except discord.HTTPException as error:
                note = f"\nDiscord scheduled event failed: {error.status}"
        await interaction.response.edit_message(
            content=f"Alarm saved for {draft['name']} (id {alarm_id}).{note}", embed=self.embed(), view=self
        )
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction, button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Alarm not created.", embed=None, view=self)
        self.stop()


class AlarmModal(discord.ui.Modal):
    def __init__(self, alarms, preset_name=""):
        super().__init__(title="Set an event alarm", timeout=900, custom_id="alarm:set")
        self.alarms = alarms
        self.name = discord.ui.Label(
            text="Event name",
            component=discord.ui.TextInput(placeholder="bi0sCTF 2026", default=preset_name, max_length=100),
        )
        self.start = discord.ui.Label(
            text="Start time",
            description="YYYY-MM-DD HH:MM UTC, +08:00 offsets, or a Unix timestamp",
            component=discord.ui.TextInput(placeholder="2026-01-02 12:00 UTC", max_length=40),
        )
        self.channel = discord.ui.Label(
            text="Announcement channel",
            component=discord.ui.ChannelSelect(
                channel_types=[discord.ChannelType.text, discord.ChannelType.news]
            ),
        )
        self.mention = discord.ui.Label(
            text="Mention (optional)",
            component=discord.ui.MentionableSelect(min_values=0, max_values=1),
        )
        self.reminders = discord.ui.Label(
            text="Reminders",
            component=discord.ui.Select(
                min_values=1,
                max_values=len(OFFSETS),
                placeholder="Reminder offsets",
                options=[
                    discord.SelectOption(
                        label=OFFSET_LABELS[value], value=str(value), default=value in DEFAULT_OFFSETS
                    )
                    for value in OFFSETS
                ],
            ),
        )
        for item in (self.name, self.start, self.channel, self.mention, self.reminders):
            self.add_item(item)

    async def on_submit(self, interaction):
        try:
            start_at = parse_time(str(self.start.component.value))
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        if start_at <= int(time.time()) + MIN_LEAD:
            await interaction.response.send_message("The start time must be in the future", ephemeral=True)
            return
        draft = {
            "name": str(self.name.component.value).strip(),
            "start_at": start_at,
            "channel": self.channel.component.values[0].id,
            "mention": str(self.mention.component.values[0].id) if self.mention.component.values else None,
            "offsets": sorted((int(value) for value in self.reminders.component.values), reverse=True),
            "end_at": None,
            "ctftime_id": None,
            "sync_event": False,
            "auto_crawl": False,
        }
        view = AlarmConfirm(self.alarms, draft, interaction.user)
        await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True)


class Alarms:
    def __init__(self, bot):
        self.bot = bot
        self.scheduler = AlarmScheduler(bot)

    async def open_modal(self, interaction, preset_name=""):
        await interaction.response.send_modal(AlarmModal(self, preset_name))

    async def create_event(self, guild, draft):
        if guild is None:
            raise ValueError("No guild")
        await guild.create_scheduled_event(
            name=f"{draft['name']} starts",
            start_time=datetime.fromtimestamp(int(draft["start_at"]), tz=UTC),
            entity_type=discord.EntityType.external,
            location="Discord",
            privacy_level=discord.PrivacyLevel.guild_only,
        )

    def list(self, guild):
        return self.bot.store.alarms(guild)

    def cancel(self, guild, alarm_id, actor):
        alarm = self.bot.store.alarm(alarm_id)
        if alarm is None or alarm.guild != guild:
            raise ValueError("Unknown alarm")
        return self.bot.store.cancel_alarm(alarm_id, actor)


class AlarmScheduler:
    def __init__(self, bot, interval=30):
        self.bot = bot
        self.interval = interval

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Alarm scheduler tick failed")
            await asyncio.sleep(self.interval)

    async def tick(self, now=None):
        current = int(now if now is not None else time.time())
        for alarm in self.bot.store.alarms():
            fired = set(json.loads(alarm.fired or "[]"))
            for offset in json.loads(alarm.offsets):
                offset = int(offset)
                due = int(alarm.start_at) - offset
                if offset in fired or due > current or due < int(alarm.created_at):
                    continue
                await self.remind(alarm, offset)
                fired.add(offset)
                self.bot.store.set_alarm(alarm.id, fired=json.dumps(sorted(fired)))

    async def remind(self, alarm, offset):
        channel = self.bot.get_channel(int(alarm.channel))
        if channel is None:
            return
        when = "The event starts now" if offset == 0 else f"The event starts <t:{int(alarm.start_at)}:R>"
        embed = discord.Embed(
            title=alarm.event_name,
            colour=discord.Colour.gold(),
            description=f"{reminder_line(offset)} · {when}",
        )
        embed.add_field(name="Start", value=describe(int(alarm.start_at)))
        allowed = (
            discord.AllowedMentions(roles=[discord.Object(int(alarm.mention))]) if alarm.mention else None
        )
        content = f"<@&{alarm.mention}>" if alarm.mention else None
        try:
            await channel.send(content=content, embed=embed, allowed_mentions=allowed)
        except discord.HTTPException:
            log.exception("Cannot post an alarm reminder")
        if offset == 0:
            await self.start_crawl(alarm)

    async def start_crawl(self, alarm, force=False, raise_errors=False):
        if not (force or int(alarm.auto_crawl or 0)) or not self.bot.settings.feature("pull"):
            return None
        try:
            plan = PullPlan(
                event=alarm.event_slug,
                guild=int(alarm.guild),
                channel=int(alarm.channel),
                thread=None,
                members=[],
                categories=["*"],
                scope="unfinished",
                mode="now",
                preset="",
                entries=[],
            )
            guild = self.bot.get_guild(int(alarm.guild))
            if guild is None:
                return None
            plan.entries = self.bot.pulls.resolve(guild, plan)
            if plan.entries:
                return await self.bot.pulls.queue.enqueue(plan, actor=0, kind="crawl")
        except Exception:
            if raise_errors:
                raise
            log.exception("Auto-crawl at T-0 failed for %s", alarm.event_slug)
        return None


def end_alarm(store, alarm, now=None):
    """Close an event alarm by stamping its end and marking it complete."""
    stamp = int(time.time() if now is None else now)
    store.set_alarm(alarm.id, end_at=stamp, state="complete")
    return store.alarm(alarm.id) or alarm
