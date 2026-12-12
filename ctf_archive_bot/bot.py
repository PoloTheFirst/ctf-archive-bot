import asyncio
import contextlib
import json
import logging
import math
from collections import Counter

import discord
from discord import app_commands

from .alarms import Alarms, alarm_embed
from .archive import atomic_write, challenge_id, competition_order, has_challenge_folder, read_catalog
from .discord_sync import (
    CHANNEL_TYPES,
    Publisher,
    active_auto_pull_rule,
    clip,
    enroll_members,
    marked_status,
    pull_selected_members,
)
from .downloads import Downloads
from .duplicates import collapse
from .picker import Picker
from .pull import MODES, SCOPES, PullPlan, Pulls
from .state import STATES, Store
from .submissions import Submissions, WriteupChoice, WriteupModal
from .sync import CATALOG, reconcile
from .thread_status import ThreadStatusSync
from .watch import ArchiveWatcher

log = logging.getLogger(__name__)
UNCLAIMED_GRACE = 1.0
THREAD_CREATE_SETTLE = 1.5


class Bot(discord.Client):
    def __init__(self, settings):
        repo, archive, channel_id = settings.repo, settings.archive, settings.channel_id
        current, remote, branch, publish = (
            settings.current,
            settings.remote,
            settings.branch,
            settings.publish,
        )
        first_number = settings.first_number
        self.settings = settings
        self.bot_credential = settings.bot_credential
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        super().__init__(
            intents=intents, chunk_guilds_at_startup=False, allowed_mentions=discord.AllowedMentions.none()
        )
        self.repo, self.archive, self.anchor_id = repo, archive, channel_id
        self.first_number = first_number
        self.remote, self.branch, self.publish_catalog = remote, branch, publish
        self.store = Store(settings.db_path)
        self.work = asyncio.Lock()
        self.publisher = Publisher(self, self.store, repo, archive, current, settings.runtime)
        self.submissions = Submissions(self)
        self.pulls = Pulls(self)
        self.alarms = Alarms(self)
        self.downloads = Downloads(self)
        self.api = None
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
        self.background = [
            asyncio.create_task(self.watcher.run()),
            asyncio.create_task(self.heartbeat()),
            asyncio.create_task(self.thread_status.run(anchor.guild.id)),
            self.pulls.queue.start(),
            asyncio.create_task(self.alarms.scheduler.run()),
            self.downloads.start(),
        ]
        await self.start_api()

    def register(self, guild):
        group = app_commands.Group(name="ctf", description="Competition challenge archive")
        group.command(
            name="refresh", description="Compare the archive with the catalog and publish challenges"
        )(self.refresh)
        group.command(
            name="status", description="Check the bot connection, archive watcher and latest scans"
        )(self.show_status)
        group.command(name="update", description="Choose a competition, category and challenge")(
            self.update_challenge
        )
        group.command(name="submit", description="Submit the flag that solved a challenge")(self.submit_flag)
        writeup = app_commands.Group(name="writeup", description="Write-ups for archived challenges")
        writeup.command(name="add", description="Post a write-up for a challenge")(self.add_writeup)
        writeup.command(name="accept", description="Copy a write-up into the archive folder")(
            self.accept_writeup
        )
        writeup.command(name="reject", description="Discard a posted write-up")(self.reject_writeup)
        group.add_command(writeup)
        flag = app_commands.Group(name="flag", description="Manage recorded flags")
        flag.command(name="show", description="Reveal the recorded flag (managers only)")(self.show_flag)
        flag.command(name="revert", description="Revert a solved challenge to unfinished")(self.revert_flag)
        group.add_command(flag)
        group.command(name="mark", description="Correct a thread status by hand (managers only)")(self.mark)
        pull = group.command(name="pull", description="Add members to challenge threads")(self.pull)
        pull.autocomplete("preset")(self.preset_autocomplete)
        presets = app_commands.Group(name="presets", description="Saved pull rules")
        presets.command(name="list", description="List saved pull rules")(self.list_presets)
        presets.command(name="delete", description="Delete a saved pull rule")(self.delete_preset)
        group.add_command(presets)
        queue = app_commands.Group(name="queue", description="Background archive jobs")
        queue.command(name="status", description="Show queued and recent jobs")(self.queue_status)
        group.add_command(queue)
        alarms = app_commands.Group(name="alarm", description="Event start-time reminders")
        alarms.command(name="set", description="Schedule reminders for an event")(self.set_alarm)
        alarms.command(name="list", description="List active event alarms")(self.list_alarms)
        alarms.command(name="cancel", description="Cancel an event alarm")(self.cancel_alarm)
        group.add_command(alarms)
        group.command(name="download", description="Package the archive as a tar.gz")(self.download)
        self.tree.add_command(group, guild=guild)

    async def start_api(self):
        settings = self.settings
        if not (settings.feature("api") and settings.control_credential):
            return
        try:
            import uvicorn

            from .api import create_app
        except ImportError:
            log.warning("The Control API needs fastapi and uvicorn; install the api extras")
            return
        try:
            server = uvicorn.Server(
                uvicorn.Config(
                    create_app(self), host=settings.api_host, port=settings.api_port, log_level="warning"
                )
            )
        except OSError:
            log.exception("The Control API cannot bind %s:%s", settings.api_host, settings.api_port)
            return
        self.api = server
        self.background.append(asyncio.create_task(server.serve()))
        log.info("Control API listening on %s:%s", settings.api_host, settings.api_port)

    async def publish_commands(self):
        """Log in once, register the guild commands and leave without starting the bot."""
        await self.login(self.bot_credential)
        try:
            channel = await self.fetch_channel(self.anchor_id)
            self.register(channel.guild)
            await self.tree.sync(guild=channel.guild)
        finally:
            await self.close()

    async def on_thread_create(self, thread):
        """A thread opened by hand enrolls its channel rule; a bot thread already did."""
        guild = getattr(thread, "guild", None)
        parent_id = getattr(thread, "parent_id", None)
        if guild is None or parent_id is None or getattr(thread, "owner_id", None) == self.user.id:
            return
        if marked_status(getattr(thread, "name", "")):
            return
        if active_auto_pull_rule(self.store, guild.id, parent_id) is None:
            return
        # Discord settles a new thread's permissions just after THREAD_CREATE, and an add
        # that races that window fails for every target, so wait one breath before adding.
        await asyncio.sleep(THREAD_CREATE_SETTLE)
        owner = getattr(thread, "owner_id", None)
        if await pull_selected_members(self.store, thread, invoker=owner) is None:
            # The rule is enabled but selected nobody: record the consultation so an operator
            # can tell this apart from a thread the bot never saw.
            self.store.record_thread_pull(int(guild.id), int(parent_id), int(thread.id), 0, 0, [])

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

    async def on_interaction(self, interaction):
        """Answer a click that no menu claimed, instead of leaving it to time out.

        Discord answers "didn't respond in time" when nothing acknowledges a
        click within three seconds, which is what an expired menu, a restart or
        a stale message looks like to a member.
        """
        if interaction.type not in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            return
        await asyncio.sleep(UNCLAIMED_GRACE)
        if interaction.response.is_done():
            return
        message = getattr(interaction, "message", None)
        log.warning(
            "Nothing handled a %s interaction on message %s",
            interaction.type.name,
            getattr(message, "id", None),
        )
        with contextlib.suppress(discord.HTTPException):
            await interaction.response.send_message(
                "That menu is out of date. Run the command again for a fresh one.", ephemeral=True
            )

    def write_health(self):
        raw = json.dumps(
            dict(self.watcher.snapshot(), last_thread_scan=self.thread_status.last_scan), ensure_ascii=False
        ).encode()
        atomic_write(self.settings.runtime / "health.json", raw)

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
        embed = discord.Embed(
            title="CTF Archive Bot · Online",
            colour=discord.Colour.green(),
            description=f"Connected to Discord{latency}",
        )
        embed.add_field(name="Competition", value=self.publisher.current)
        embed.add_field(name="Archive watcher", value=watch.state[:1024])
        embed.add_field(name="Pending challenges", value=str(watch.pending))
        embed.add_field(name="Last archive scan", value=last)
        scanned = self.thread_status.last_scan
        embed.add_field(
            name="Last thread status scan", value=f"<t:{scanned}:R>" if scanned else "starting up"
        )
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

    def challenge_entries(self, interaction):
        """Catalogue entries the member may act on, keyed by (event, category, name)."""
        available = self.available(interaction)
        catalog = read_catalog(self.settings.runtime / CATALOG, self.first_number)
        paths = getattr(getattr(self, "publisher", None), "paths", None)
        return collapse(
            {
                k: v
                for k, v in catalog.items()
                if k[0] in available and has_challenge_folder(self.archive, k, paths)
            }
        )

    async def open_picker(self, interaction, on_pick=None):
        entries = self.challenge_entries(interaction)
        if not entries:
            await interaction.response.send_message(
                "No catalogued challenges are available to you.", ephemeral=True
            )
            return
        picker = Picker(self, interaction, entries, on_pick)
        await interaction.response.send_message(picker.content(), view=picker, ephemeral=True)

    async def update_challenge(self, interaction: discord.Interaction):
        entries = self.challenge_entries(interaction)
        if not entries:
            await interaction.response.send_message(
                "No challenges available. A server manager can run /ctf refresh.", ephemeral=True
            )
            return
        picker = Picker(self, interaction, entries)
        await interaction.response.send_message(picker.content(), view=picker, ephemeral=True)

    # --- pull ----------------------------------------------------------
    async def pull(self, interaction, preset: str | None = None):
        await self.pulls.open_modal(interaction, preset)

    async def preset_autocomplete(self, interaction, current):
        presets = self.pulls.presets(interaction.guild_id)
        return [
            app_commands.Choice(name=clip(name, 100), value=name)
            for name in presets
            if current.casefold() in name.casefold()
        ][:25]

    async def list_presets(self, interaction):
        presets = self.pulls.presets(interaction.guild_id)
        if not presets:
            await interaction.response.send_message(
                "No pull presets saved for this competition.", ephemeral=True
            )
            return
        lines = []
        for preset in presets.values():
            try:
                plan = PullPlan.from_json(preset.config)
            except ValueError:
                lines.append(f"· {preset.name} (unreadable)")
                continue
            lines.append(
                f"· {preset.name} · {SCOPES[plan.scope]} · {MODES[plan.mode]} · {', '.join(plan.categories)}"
            )
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    async def delete_preset(self, interaction, name: str):
        if not self.manager(interaction):
            await interaction.response.send_message("Manage Server permission is required.", ephemeral=True)
            return
        removed = self.store.delete_preset(interaction.guild_id, self.publisher.current, name)
        text = f"Deleted preset {name}." if removed else "No preset with that name."
        await interaction.response.send_message(text, ephemeral=True)

    async def queue_status(self, interaction):
        jobs = self.store.recent_jobs(10)
        if not jobs:
            await interaction.response.send_message("No archive jobs yet.", ephemeral=True)
            return
        lines = []
        for job in jobs:
            stamp = f"<t:{job.created_at}:R>"
            lines.append(
                f"· {job.id} · {job.kind} · {job.state} · {job.progress}/{job.total} · {stamp}"
                + (f" · {job.error}" if job.error else "")
            )
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    async def set_alarm(self, interaction, event: str = ""):
        if not self.manager(interaction):
            await interaction.response.send_message(
                "You need Manage Server or Manage Threads.", ephemeral=True
            )
            return
        await self.alarms.open_modal(interaction, event)

    async def list_alarms(self, interaction):
        if not self.manager(interaction):
            await interaction.response.send_message(
                "You need Manage Server or Manage Threads.", ephemeral=True
            )
            return
        rows = self.alarms.list(interaction.guild_id)
        if not rows:
            await interaction.response.send_message("No active alarms.", ephemeral=True)
            return
        lines = [
            f"{row.id} · {row.event_name} · {alarm_embed(row).description.splitlines()[0]}" for row in rows
        ]
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    async def cancel_alarm(self, interaction, alarm_id: str):
        if not self.manager(interaction):
            await interaction.response.send_message(
                "You need Manage Server or Manage Threads.", ephemeral=True
            )
            return
        try:
            changed = self.alarms.cancel(interaction.guild_id, alarm_id.strip(), interaction.user.id)
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Alarm {alarm_id} cancelled." if changed else "Alarm was not active.", ephemeral=True
        )

    async def download(self, interaction):
        if not self.manager(interaction):
            await interaction.response.send_message(
                "You need Manage Server or Manage Threads.", ephemeral=True
            )
            return
        await self.downloads.open(interaction)

    # --- submissions ---------------------------------------------------
    def manager(self, interaction):
        return bool(
            interaction.guild
            and isinstance(interaction.user, discord.Member)
            and (
                interaction.user.guild_permissions.manage_guild
                or interaction.user.guild_permissions.manage_threads
            )
        )

    async def submit_flag(self, interaction):
        await self.open_picker(interaction)

    async def add_writeup(self, interaction):
        async def on_pick(reply, key):
            await self.writeup_form(reply, "/".join(key))

        await self.open_picker(interaction, on_pick)

    async def writeup_form(self, interaction, challenge):
        entry = self.submissions.entry(challenge)
        parent = self.available(interaction).get(entry.key[0]) if entry else None
        if entry is None or parent is None:
            await interaction.response.send_message("That challenge is not available to you.", ephemeral=True)
            return
        await interaction.response.send_modal(WriteupModal(self.submissions, entry, parent))

    async def accept_writeup(self, interaction, writeup_id: int | None = None):
        if not self.manager(interaction):
            await interaction.response.send_message("Manage Server permission is required.", ephemeral=True)
            return
        if writeup_id is not None:
            await self.accept_writeup_id(interaction, writeup_id)
            return

        async def on_pick(reply, key):
            await self.choose_writeup(reply, key, "accept")

        await self.open_picker(interaction, on_pick)

    async def accept_writeup_id(self, interaction, writeup_id):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            path = await asyncio.to_thread(self.submissions.accept_writeup, writeup_id, interaction.user.id)
        except ValueError as exc:
            await interaction.followup.send(str(exc)[:1500], ephemeral=True)
            return
        await interaction.followup.send(f"Write-up {writeup_id} archived under {path}.", ephemeral=True)

    async def reject_writeup(self, interaction, writeup_id: int | None = None):
        if not self.manager(interaction):
            await interaction.response.send_message("Manage Server permission is required.", ephemeral=True)
            return
        if writeup_id is not None:
            await self.reject_writeup_id(interaction, writeup_id)
            return

        async def on_pick(reply, key):
            await self.choose_writeup(reply, key, "reject")

        await self.open_picker(interaction, on_pick)

    async def choose_writeup(self, interaction, key, action):
        records = self.store.pending_writeups(challenge_id(key))
        if not records:
            await interaction.response.send_message(
                f"No posted write-ups are waiting for {key[2]}.", ephemeral=True
            )
            return
        view = WriteupChoice(self, interaction, key, records, action)
        await interaction.response.send_message(view.content(), view=view, ephemeral=True)

    async def review_writeup(self, interaction, record, action):
        if action == "accept":
            await self.accept_writeup_id(interaction, record.id)
            return
        await self.reject_writeup_id(interaction, record.id)

    async def reject_writeup_id(self, interaction, writeup_id):
        await interaction.response.defer(ephemeral=True)
        record = self.store.writeup(writeup_id)
        if record is None or record.state != "posted":
            await interaction.followup.send("That write-up is not waiting for review.", ephemeral=True)
            return
        import shutil

        shutil.rmtree(self.settings.runtime / "inbox" / str(writeup_id), ignore_errors=True)
        self.store.settle_writeup(writeup_id, "rejected", None, interaction.user.id)
        self.store.audit(interaction.user.id, "writeup.reject", f"writeup:{writeup_id}", "")
        await interaction.followup.send(f"Write-up {writeup_id} rejected.", ephemeral=True)

    async def show_flag(self, interaction):
        if not self.manager(interaction):
            await interaction.response.send_message("Manage Server permission is required.", ephemeral=True)
            return

        async def on_pick(reply, key):
            await self.submissions.reveal(reply, "/".join(key))

        await self.open_picker(interaction, on_pick)

    async def revert_flag(self, interaction, reason: str = "Reverted by a manager"):
        if not self.manager(interaction):
            await interaction.response.send_message("Manage Server permission is required.", ephemeral=True)
            return

        async def on_pick(reply, key):
            await self.revert_challenge(reply, "/".join(key), reason)

        await self.open_picker(interaction, on_pick)

    async def revert_challenge(self, interaction, challenge, reason):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.submissions.revert(interaction, challenge, reason)
        except ValueError as exc:
            await interaction.followup.send(str(exc)[:1500], ephemeral=True)

    async def mark(self, interaction, state: str, reason: str = ""):
        if not self.manager(interaction):
            await interaction.response.send_message("Manage Server permission is required.", ephemeral=True)
            return

        async def on_pick(reply, key):
            await self.mark_challenge(reply, "/".join(key), state)

        await self.open_picker(interaction, on_pick)

    async def mark_challenge(self, interaction, challenge, state):
        entry = self.submissions.entry(challenge)
        parent = self.available(interaction).get(entry.key[0]) if entry else None
        if entry is None or parent is None:
            await interaction.response.send_message("That challenge is not available to you.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.work:
            link = await self.publisher.apply_status(parent, entry, state, invoker=interaction.user.id)
        self.store.audit(interaction.user.id, "status.mark", entry.identifier, state)
        await interaction.followup.send(
            f"Marked {STATES[state][0]}. [Open the thread]({link})", ephemeral=True
        )

    async def sync_now(self):
        """Run one reconcile pass in a worker thread and return its summary."""
        async with self.work:
            return await asyncio.to_thread(
                reconcile,
                self.repo,
                self.archive,
                self.remote,
                self.branch,
                self.publish_catalog,
                self.first_number,
                self.settings.runtime,
            )

    async def refresh(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "Manage Server permission is required to refresh.", ephemeral=True
            )
            return
        if self.work.locked():
            await interaction.response.send_message(
                "An archive update is already running. Try again shortly.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.work:
            result = await asyncio.to_thread(
                reconcile,
                self.repo,
                self.archive,
                self.remote,
                self.branch,
                self.publish_catalog,
                self.first_number,
            )
            counts: Counter[str] = Counter()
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
                        pulled: list[tuple[int, int, list[int]] | None] = []
                        counts[
                            await self.publisher.publish(
                                parent, entry, invoker=interaction.user.id, enrollment=pulled
                            )
                        ] += 1
                        card = self.store.card(parent.id, entry.identifier)
                        if card.status == "unfinished":
                            enrollment.append((parent, card.message, key, pulled))
                    except (discord.HTTPException, OSError, ValueError) as exc:
                        failures.append(f"{'/'.join(key)} ({type(exc).__name__})")
                        log.exception("Cannot publish %s", key)
            if enrollment:
                await interaction.edit_original_response(
                    content=(f"{len(enrollment)} challenge threads ready. Checking server membership…")
                )
                roster, eligible = None, {}
                paths = getattr(getattr(self, "publisher", None), "paths", None)
                for parent, thread_id, key, pulled in enrollment:
                    if not has_challenge_folder(self.archive, key, paths):
                        continue
                    try:
                        thread = await self.fetch_channel(thread_id)
                        if not isinstance(thread, discord.Thread) or thread.parent_id != parent.id:
                            raise ValueError("Challenge thread belongs to another channel")
                        if active_auto_pull_rule(self.store, anchor.guild.id, parent.id):
                            results = pulled or [
                                await pull_selected_members(self.store, thread, invoker=interaction.user.id)
                            ]
                            for outcome in results:
                                if outcome:
                                    counts["joined"] += outcome[0]
                                    counts["member_errors"] += len(outcome[2])
                            continue
                        if roster is None:
                            roster = [member async for member in anchor.guild.fetch_members(limit=None)]
                        if parent.id not in eligible:
                            eligible[parent.id] = [
                                m for m in roster if parent.permissions_for(m).view_channel
                            ]
                        added, failed = await enroll_members(
                            thread,
                            eligible[parent.id],
                            current=lambda key=key: has_challenge_folder(self.archive, key, paths),
                        )
                        counts["joined"] += added
                        counts["member_errors"] += failed
                    except (ValueError, discord.HTTPException) as exc:
                        failures.append(f"Thread enrollment {thread_id} ({type(exc).__name__})")
                        log.exception("Cannot reconcile thread membership")
            self.store.retire_moved(anchor.guild.id, self.archive, result.entries, result.device)
            message = (
                f"Local catalog · {len(result.entries)} challenges, {result.added} added, "
                f"{result.changed} changed.\nDiscord · {counts['posted']} posted, "
                f"{counts['updated']} updated, {counts['unchanged']} unchanged.\n"
                f"Membership · {counts['joined']} added, {counts['member_errors']} failed."
            )
            if self.remote:
                action = "Catalog pushed." if result.github_changed else "Branch unchanged."
                message += (
                    f"\nGit comparison · {result.device_only} device only, "
                    f"{result.from_remote} upstream only, {result.different} different. {action}"
                )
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
        if self.api is not None:
            self.api.should_exit = True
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
