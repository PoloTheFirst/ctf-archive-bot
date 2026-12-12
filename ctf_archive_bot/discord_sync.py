import asyncio
import hashlib
import io
import json
import logging
import re
from dataclasses import asdict
from urllib.parse import unquote

import discord

from .archive import MEDIA, has_challenge_folder, release_folder
from .state import STATES

CHANNEL_TYPES = (discord.TextChannel, discord.ForumChannel)
log = logging.getLogger(__name__)


async def create_public_thread(parent, name, *, message=None, embed=None, files=None):
    """Create a public thread through the branch production uses for this channel type."""
    if isinstance(parent, discord.ForumChannel):
        post = await parent.create_thread(name=name, embed=embed, files=files)
        return post.thread
    if message is None:
        raise ValueError("a text-channel thread needs its starter message")
    return await message.create_thread(name=name)


def marked_status(name):
    for status, (_, mark) in STATES.items():
        if mark and name.lstrip().startswith(mark.rstrip("\ufe0f")):
            return status
    return None


def clip(text, limit):
    # Discord counts UTF-16 units for text limits.
    return text.encode("utf-16-le")[: 2 * limit].decode("utf-16-le", errors="ignore")


def challenge_embed(*, competition, category, name, prompt, identifier=None):
    """The legacy challenge card embed built from verified input, never from a path."""
    embed = discord.Embed(title=clip(name, 256), description=clip(prompt, 3500) or None)
    embed.add_field(name="Competition", value=clip(competition, 256))
    embed.add_field(name="Category", value=clip(category, 256))
    if identifier:
        embed.set_footer(text="ctf-archive/" + identifier)
    return embed


def prompt_file(prompt, raw, limit):
    """The legacy prompt.md fallback for a starter description Discord would truncate."""
    if prompt != clip(prompt, 3500) and len(raw) <= limit:
        return discord.File(io.BytesIO(raw), filename="prompt.md")
    return None


def thread_title(key, status):
    """The legacy challenge thread title shared by publish and the Control API."""
    _, category, name = key
    return STATES[status][1] + clip(f"{category} - {name}", 98)


def title(entry, status):
    return thread_title(entry.key, status)


def marker(entry):
    return "ctf-archive/" + entry.identifier


def read_handout(archive, key, handout, paths=None):
    """The verified bytes of one archived handout, or None when it is not uploadable."""
    path = release_folder(archive, key, paths).joinpath(handout.name)
    if path.suffix.lower() not in MEDIA or path.is_symlink() or not path.is_file():
        return None
    if path.resolve() != path:
        return None
    with path.open("rb") as stream:
        data = stream.read(handout.size + 1)
    if len(data) == handout.size and hashlib.sha256(data).hexdigest() == handout.sha256:
        return data
    return None


def challenge_card(*, competition, category, name, prompt, raw, handouts, read, limit, identifier=None):
    """The one legacy card assembly, whether the handouts came from disk or an upload."""
    embed = challenge_embed(
        competition=competition, category=category, name=name, prompt=prompt, identifier=identifier
    )
    files, used = [], []
    attachment = prompt_file(prompt, raw, limit)
    if attachment is not None:
        files.append(attachment)
    if handouts:
        inventory = json.dumps([asdict(item) for item in handouts], ensure_ascii=False, indent=2).encode()
        if len(inventory) <= limit:
            files.append(discord.File(io.BytesIO(inventory), filename="handouts.json"))
        embed.add_field(name="Archived handouts", value=str(len(handouts)))
    # Only media explicitly linked in the prompt is eligible for direct upload.
    linked = {unquote(s.removeprefix("./")) for s in re.findall(r"\]\(<?([^)>]+)>?\)", prompt)}
    remaining = limit - sum(f.fp.getbuffer().nbytes for f in files)
    for handout in handouts:
        if (
            handout.name not in linked
            or handout.size > remaining
            or len(files) >= 10
            or not any(handout.name.lower().endswith(suffix) for suffix in MEDIA)
        ):
            continue
        data = read(handout)
        if data is None:
            continue
        files.append(discord.File(io.BytesIO(data), filename=handout.name))
        used.append(handout.name)
        remaining -= len(data)
    return embed, files, used


def card_payload(entry, repo, archive, limit, runtime=None, paths=None):
    event, category, name = entry.key
    doc = (runtime or repo / ".runtime").joinpath("challenges", *entry.key, "README.md")
    raw = doc.read_bytes() if doc.is_file() else b""
    if hashlib.sha256(raw).hexdigest() != entry.prompt_sha256:
        raw = b""
    prompt = raw.decode("utf-8", errors="replace").strip()
    embed, files, _ = challenge_card(
        competition=event,
        category=category,
        name=name,
        prompt=prompt,
        raw=raw,
        handouts=entry.handouts,
        read=lambda item: read_handout(archive, entry.key, item, paths),
        limit=limit,
        identifier=entry.identifier,
    )
    return embed, files


async def enroll_members(thread, eligible, *, current=lambda: True):
    """Reconcile against Discord so an interrupted refresh can safely resume."""
    if marked_status(thread.name) or not current():
        return 0, 0
    joined = {member.id for member in await thread.fetch_members()}
    missing = [member for member in eligible if member.id not in joined]
    if not missing or not current():
        return 0, 0
    was_archived = thread.archived
    if was_archived:
        await thread.edit(archived=False, reason="Update challenge thread membership")
    added = failed = 0
    try:
        for member in missing:
            if not current():
                break
            try:
                await thread.add_user(member)
                added += 1
            except discord.HTTPException:
                # Other additions can still succeed if an account left or lost access.
                failed += 1
    finally:
        if was_archived:
            await thread.edit(archived=True, reason="Restore challenge archive state")
    return added, failed


def _systemic_failure(exc):
    """A 401/429 or a bot-permission 403 would fail every remaining add the same way."""
    if not isinstance(exc, discord.HTTPException):
        return False
    if exc.status in {401, 429}:
        return True
    return exc.status == 403 and getattr(exc, "code", 0) in {0, 50013}


def active_auto_pull_rule(store, guild_id, channel_id):
    """The enabled rule governing a channel, or None when default enrollment applies."""
    try:
        rule = store.thread_pull_rule(int(guild_id), int(channel_id))
    except (TypeError, ValueError):
        return None
    return rule if rule is not None and rule.enabled else None


async def enroll_thread_members(store, thread, member_ids):
    """Add explicit member ids to one thread, with telemetry; never consults a saved rule."""
    guild = getattr(thread, "guild", None)
    parent_id = getattr(thread, "parent_id", None)
    targets = list(dict.fromkeys(int(item) for item in member_ids))
    if guild is None or parent_id is None or not targets:
        return 0, 0, []
    try:
        joined = {member.id for member in await thread.fetch_members()}
    except (discord.HTTPException, discord.ClientException) as exc:
        log.warning("Cannot read the members of thread %s: %s", thread.id, exc)
        store.record_thread_pull(int(guild.id), int(parent_id), int(thread.id), 0, 0, targets)
        return 0, 0, list(targets)
    was_archived = bool(getattr(thread, "archived", False))
    added, skipped, failed, stopped = 0, 0, [], None
    if was_archived:
        try:
            await thread.edit(archived=False, reason="Enroll members into an archived thread")
        except (discord.HTTPException, discord.ClientException) as exc:
            log.warning("Cannot unarchive thread %s for enrollment: %s", thread.id, exc)
            store.record_thread_pull(int(guild.id), int(parent_id), int(thread.id), 0, 0, list(targets))
            return 0, 0, list(targets)
    try:
        for index, member_id in enumerate(targets):
            if member_id in joined:
                skipped += 1
                continue
            member = guild.get_member(member_id)
            if member is None:
                try:
                    member = await guild.fetch_member(member_id)
                except discord.HTTPException as exc:
                    if _systemic_failure(exc):
                        stopped = exc
                        failed.extend(targets[index:])
                        break
                    member = None
            if member is None or getattr(member, "bot", False):
                failed.append(member_id)
                continue
            try:
                await thread.add_user(member)
                added += 1
            except discord.HTTPException as exc:
                if _systemic_failure(exc):
                    stopped = exc
                    failed.extend(targets[index:])
                    break
                log.warning("Cannot add member %s to thread %s: %s", member_id, thread.id, exc)
                failed.append(member_id)
    finally:
        if was_archived:
            try:
                await thread.edit(archived=True, reason="Restore the archived thread")
            except (discord.HTTPException, discord.ClientException) as exc:
                # The adds already happened; keep them and the telemetry rather than lose both.
                log.warning("Thread %s could not be archived again: %s", thread.id, exc)
    if stopped is not None:
        log.warning(
            "Enrollment for thread %s stopped at %s/%s targets: %s", thread.id, added, len(targets), stopped
        )
    store.record_thread_pull(int(guild.id), int(parent_id), int(thread.id), added, skipped, failed)
    if failed:
        log.warning("Thread %s enrollment added=%s skipped=%s failed=%s", thread.id, added, skipped, failed)
    return added, skipped, failed


async def pull_selected_members(store, thread, *, invoker=None):
    """Add a channel's selected members to a thread; never fails the caller."""
    guild = getattr(thread, "guild", None)
    parent_id = getattr(thread, "parent_id", None)
    try:
        if guild is None or parent_id is None:
            return None
        rule = store.thread_pull_rule(int(guild.id), int(parent_id))
        if rule is None or not rule.enabled:
            return None
        targets = [int(item) for item in json.loads(rule.member_ids or "[]")]
        if rule.include_invoker and invoker:
            targets.append(int(invoker))
        targets = list(dict.fromkeys(targets))
        if not targets:
            return None
        return await enroll_thread_members(store, thread, targets)
    except Exception:
        log.exception("Auto-pull for thread %s failed; the thread is kept", getattr(thread, "id", "?"))
        return None


class Publisher:
    def __init__(self, client, store, repo, archive, current, runtime=None):
        self.client, self.store = client, store
        self.repo, self.archive, self.current = repo, archive, current
        self.runtime = runtime or repo / ".runtime"
        self.status_lock = asyncio.Lock()
        self.paths = {}

    def present(self, key):
        """Whether a release folder is still on disk, following a competition that was renamed."""
        return has_challenge_folder(self.archive, key, self.paths)

    async def parent(self, anchor, event, known):
        guild = anchor.guild
        if event == self.current:
            channel = anchor
        elif event in known:
            channel = guild.get_channel(known[event]) or await self.client.fetch_channel(known[event])
        else:
            tag = "ctf-archive/competition/" + hashlib.sha256(event.encode()).hexdigest()
            try:
                channels = await guild.fetch_channels()
            except discord.InvalidData:
                log.warning(
                    "Discord returned a channel type this client does not know; using the cached channel list"
                )
                channels = list(getattr(guild, "channels", None) or [])
            channel = discord.utils.find(lambda c: getattr(c, "topic", None) == tag, channels)
            if channel is None:
                name = re.sub(r"[^\w-]+", "-", event.casefold()).strip("-")[:90] or "competition"
                create = (
                    guild.create_forum
                    if isinstance(anchor, discord.ForumChannel)
                    else guild.create_text_channel
                )
                channel = await create(
                    name,
                    category=anchor.category,
                    overwrites=anchor.overwrites,
                    topic=tag,
                    reason="CTF archive refresh",
                )
        if not isinstance(channel, CHANNEL_TYPES) or channel.guild.id != guild.id:
            raise ValueError("Competition channel is unavailable or has the wrong type")
        self.store.bind(guild.id, event, channel.id)
        return channel

    async def recover(self, parent, entry):
        # Called only after an interrupted send, before repeating it.
        def matches(msg):
            return (
                msg.author.id == self.client.user.id
                and any(e.footer.text == marker(entry) for e in msg.embeds)
                and not self.store.was_retired(parent.id, msg.id)
            )

        if isinstance(parent, discord.TextChannel):
            async for msg in parent.history(limit=None):
                if matches(msg):
                    return msg.id
        else:

            async def match_thread(thread):
                try:
                    msg = await thread.fetch_message(thread.id)
                except discord.NotFound:
                    return None
                return msg.id if matches(msg) else None

            for thread in await parent.guild.active_threads():
                if thread.parent_id == parent.id and await match_thread(thread):
                    return thread.id
            async for thread in parent.archived_threads(limit=None):
                if await match_thread(thread):
                    return thread.id
        return None

    async def apply_rule(self, thread, *, invoker=None, enrollment=None):
        result = await pull_selected_members(self.store, thread, invoker=invoker)
        if enrollment is not None:
            enrollment.append(result)
        return result

    async def create_and_apply_rule(
        self,
        parent,
        name,
        *,
        message=None,
        embed=None,
        files=None,
        invoker=None,
        auto_pull=True,
        enrollment=None,
    ):
        """Create one public thread and apply its parent channel's saved auto-pull rule."""
        thread = await create_public_thread(parent, name, message=message, embed=embed, files=files)
        if auto_pull:
            await self.apply_rule(thread, invoker=invoker, enrollment=enrollment)
        return thread

    async def thread(
        self, parent, message_id, entry, status, *, invoker=None, auto_pull=True, enrollment=None
    ):
        try:
            thread = await self.client.fetch_channel(message_id)
        except discord.NotFound:
            if not isinstance(parent, discord.TextChannel):
                raise
            msg = await parent.fetch_message(message_id)
            if not self.present(entry.key):
                raise ValueError("Challenge folder moved before thread creation") from None
            thread = await self.create_and_apply_rule(
                parent,
                title(entry, status),
                message=msg,
                invoker=invoker,
                auto_pull=auto_pull,
                enrollment=enrollment,
            )
        if not isinstance(thread, discord.Thread) or thread.parent_id != parent.id:
            raise ValueError("Stored challenge thread belongs to another channel")
        return thread

    async def apply_status(self, parent, entry, status, *, invoker=None):
        async with self.status_lock:
            return await self.apply_status_locked(parent, entry, status, invoker=invoker)

    async def apply_status_locked(self, parent, entry, status, *, invoker=None):
        ident = entry.identifier
        if True:
            if not self.present(entry.key):
                raise ValueError("This challenge folder has moved or disappeared. Open /ctf update again.")
            card = self.store.card(parent.id, ident)
            if not card or not card.message:
                raise ValueError("Run /ctf refresh to publish this challenge first")
            self.store.checkpoint(parent.id, ident, status=status)
            thread = await self.thread(parent, card.message, entry, status, invoker=invoker)
            wanted = title(entry, status)
            closed = status != "unfinished"
            if thread.name != wanted or thread.archived != closed or thread.locked:
                if not self.present(entry.key):
                    raise ValueError("Challenge folder moved during the status update")
                await thread.edit(
                    name=wanted, archived=closed, locked=False, reason="Challenge status update"
                )
            self.store.checkpoint(parent.id, ident, applied=status)
        return thread.jump_url

    async def publish(self, parent, entry, *, invoker=None, auto_pull=True, enrollment=None):
        if not self.present(entry.key):
            raise ValueError("Challenge folder has moved or disappeared")
        ident = entry.identifier
        card = self.store.card(parent.id, ident)
        signature = hashlib.sha256(json.dumps(asdict(entry), sort_keys=True).encode()).hexdigest()
        # A device arriving after a catalog-only import should fill in the prompt.
        if self.runtime.joinpath("challenges", *entry.key, "README.md").is_file():
            signature += "/local"
        if card and card.signature == signature and card.applied == card.status:
            return "unchanged"
        new = not card or not card.signature
        if not card:
            self.store.reserve(parent.id, ident)
        elif not card.message:
            recovered = await self.recover(parent, entry)
            if recovered:
                self.store.checkpoint(parent.id, ident, message=recovered)
        card = self.store.card(parent.id, ident)
        if card.signature != signature:
            embed, files = await asyncio.to_thread(
                card_payload,
                entry,
                self.repo,
                self.archive,
                parent.guild.filesize_limit,
                self.runtime,
                self.paths,
            )
            try:
                if not self.present(entry.key):
                    raise ValueError("Challenge folder moved during publication")
                if not card.message:
                    if isinstance(parent, discord.ForumChannel):
                        thread = await self.create_and_apply_rule(
                            parent,
                            title(entry, card.status),
                            embed=embed,
                            files=files,
                            invoker=invoker,
                            auto_pull=auto_pull,
                            enrollment=enrollment,
                        )
                        message_id = thread.id
                    else:
                        msg = await parent.send(embed=embed, files=files)
                        message_id = msg.id
                    self.store.checkpoint(parent.id, ident, message=message_id)
                else:
                    message_id = card.message
                    channel = parent
                    was_archived = False
                    if isinstance(parent, discord.ForumChannel):
                        channel = await self.thread(
                            parent,
                            message_id,
                            entry,
                            card.status,
                            invoker=invoker,
                            auto_pull=auto_pull,
                            enrollment=enrollment,
                        )
                        was_archived = channel.archived
                        if was_archived:
                            await channel.edit(archived=False)
                    try:
                        msg = channel.get_partial_message(message_id)
                        await msg.edit(embed=embed, attachments=files)
                    finally:
                        if was_archived:
                            await channel.edit(archived=True)
                await self.thread(
                    parent,
                    message_id,
                    entry,
                    card.status,
                    invoker=invoker,
                    auto_pull=auto_pull,
                    enrollment=enrollment,
                )
                self.store.checkpoint(parent.id, ident, signature=signature)
            finally:
                for file in files:
                    file.close()
        if card.status != card.applied:
            await self.apply_status(parent, entry, card.status)
        return "posted" if new else "updated"
