"""Flag and write-up intake: modals, review card, thread announcement and archive accept."""

import hashlib
import io
import json
import logging
import re
import shutil
import sqlite3
import time
from pathlib import Path

import discord

from . import crypto
from .archive import atomic_write, challenge_id, has_challenge_folder, release_folder
from .discord_sync import STATES, clip, marker, title
from .menus import claim, drop_components, drop_view

log = logging.getLogger(__name__)

MAX_FLAG = 256
MAX_FILES = 2
MAX_UPLOAD = 20 * 1024 * 1024
MARKDOWN_SUFFIXES = (".md", ".markdown")
EXPAND_CHARS = 1800
EXPAND_MESSAGES = 6


def markdown_text(name, data):
    """Return the text of an attachment that is a Markdown file, else None."""
    if not str(name).lower().endswith(MARKDOWN_SUFFIXES):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = text.replace("\x00", "").strip()
    return text or None


def expand_text(text, limit=EXPAND_CHARS):
    """Split Markdown into Discord-sized pieces, preferring line breaks."""
    pieces, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            pieces.append(current)
            current = ""
        current += line
    if current.strip():
        pieces.append(current)
    return [piece for piece in pieces if piece.strip()]


SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def status_for(bot, key):
    return "solved" if key[0] == bot.publisher.current else "upsolved"


def safe_name(name, fallback="file"):
    stem = SAFE.sub("-", Path(name).name).strip("-.")
    return (stem or fallback)[:80]


def clean_text(value, limit):
    return " ".join(str(value).replace("@", "\u0040").split())[:limit]


class Submissions:
    def __init__(self, bot):
        self.bot = bot
        self.vault = crypto.Vault(bot.settings.runtime / "flag.key")

    def catalog(self):
        from .archive import read_catalog
        from .sync import CATALOG

        return read_catalog(self.bot.settings.runtime / CATALOG, self.bot.first_number)

    def entry(self, text):
        key = tuple(part for part in str(text).split("/") if part)
        if len(key) != 3:
            raise ValueError("Choose a challenge from the list.")
        return self.catalog().get(key)

    async def open_modal(self, interaction, key, flag="", note=""):
        entry = self.entry(key)
        if entry is None:
            await interaction.response.send_message(
                "That challenge is not in the local catalog. Try /ctf refresh.", ephemeral=True
            )
            return
        parent = self.bot.available(interaction).get(entry.key[0])
        if parent is None:
            await interaction.response.send_message(
                "You need access to that competition channel.", ephemeral=True
            )
            return
        await interaction.response.send_modal(FlagModal(self, entry, parent, flag, note))

    async def review(self, interaction, entry, parent, flag, note):
        flag = flag.strip()
        if not flag:
            await interaction.response.send_message("Enter the flag before submitting.", ephemeral=True)
            return
        view = ReviewView(self, entry, parent, flag, note)
        await interaction.response.send_message(view.content(interaction.user), view=view, ephemeral=True)

    async def confirm(self, interaction, entry, parent, flag, note):
        bot = self.bot
        target = status_for(bot, entry.key)
        cipher, nonce = self.vault.seal(flag)
        digest = crypto.digest(flag)
        try:
            ident = bot.store.add_submission(
                parent.id, entry.identifier, interaction.user.id, digest, cipher, nonce, note
            )
        except sqlite3.IntegrityError:
            raise ValueError(
                "This challenge already has a confirmed flag. A manager can run /ctf flag revert first."
            ) from None
        bot.store.audit(interaction.user.id, "flag.confirm", marker(entry), f"submission={ident}")
        async with bot.work:
            link = await bot.publisher.apply_status(parent, entry, target, invoker=interaction.user.id)
        await self.announce(interaction, entry, parent, target, digest, note, flag)
        return link

    async def announce(self, interaction, entry, parent, target, digest, note, flag=None):
        card = self.bot.store.card(parent.id, entry.identifier)
        if not card or not card.message:
            return
        try:
            thread = await self.bot.fetch_channel(card.message)
        except discord.HTTPException:
            log.warning("Cannot announce the solve for %s", entry.key)
            return
        who = getattr(interaction.user, "display_name", interaction.user.name)
        lines = [
            f"{STATES[target][1]} **{clean_text(entry.key[2], 120)}** solved by "
            f"{clean_text(who, 60)} · <t:{int(time.time())}:f>",
            f"Flag · {clean_text(flag, MAX_FLAG)}" if flag else f"Flag sha256 · {digest[:16]}…",
        ]
        if note:
            lines.append(f"> {clean_text(note, 400)}")
        lines.append("Write-up is optional: /ctf writeup opens the form.")
        try:
            await thread.send(content="\n".join(lines)[:2000])
        except discord.HTTPException:
            log.warning("Cannot post the solve message in %s", getattr(thread, "id", "?"))

    async def reveal(self, interaction, key):
        entry = self.entry(key)
        parent = self.bot.available(interaction).get(entry.key[0]) if entry else None
        if entry is None or parent is None:
            await interaction.response.send_message("That challenge is not available to you.", ephemeral=True)
            return
        submission = self.bot.store.active_submission(parent.id, entry.identifier)
        if submission is None:
            await interaction.response.send_message(
                "No confirmed flag is recorded for this challenge.", ephemeral=True
            )
            return
        cipher, nonce, digest = self.bot.store.flag_material(submission.id)
        plain = self.vault.open(cipher, nonce)
        self.bot.store.audit(interaction.user.id, "flag.reveal", marker(entry), f"submission={submission.id}")
        body = f"sha256 {digest}" if plain is None else f"Flag\n||{plain}||"
        await interaction.response.send_message(body[:1900], ephemeral=True)

    async def revert(self, interaction, key, reason):
        entry = self.entry(key)
        parent = self.bot.available(interaction).get(entry.key[0]) if entry else None
        if entry is None or parent is None:
            await interaction.response.send_message("That challenge is not available to you.", ephemeral=True)
            return
        changed = self.bot.store.revert_submission(parent.id, entry.identifier, interaction.user.id, reason)
        if not changed:
            await interaction.response.send_message("No confirmed flag was recorded.", ephemeral=True)
            return
        self.bot.store.audit(interaction.user.id, "flag.revert", marker(entry), clean_text(reason, 300))
        async with self.bot.work:
            link = await self.bot.publisher.apply_status(
                parent, entry, "unfinished", invoker=interaction.user.id
            )
        await interaction.response.send_message(f"Reverted. [Open the thread]({link})", ephemeral=True)

    async def stage_writeup(self, interaction, entry, parent, body, link, visibility, files):
        bot = self.bot
        who = getattr(interaction.user, "display_name", interaction.user.name)
        ident = bot.store.add_writeup(
            parent.id, entry.identifier, interaction.user.id, clean_text(who, 60), body, visibility, link
        )
        folder = bot.settings.runtime / "inbox" / str(ident)
        folder.mkdir(parents=True, exist_ok=True)
        staged = []
        documents = []
        total = 0
        try:
            for attachment in files:
                data = await attachment.read()
                total += len(data)
                if total > MAX_UPLOAD:
                    raise ValueError("Write-up attachments must stay under 20 MB in total.")
                name = safe_name(attachment.filename)
                path = folder / name
                path.write_bytes(data)
                digest = hashlib.sha256(data).hexdigest()
                bot.store.add_writeup_file(ident, name, len(data), digest, str(path.relative_to(bot.repo)))
                staged.append(discord.File(io.BytesIO(data), filename=name))
                text = markdown_text(name, data)
                if text:
                    documents.append((name, text))
        except ValueError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        bot.store.audit(interaction.user.id, "writeup.post", marker(entry), f"writeup={ident}")
        card = bot.store.card(parent.id, entry.identifier)
        if card and card.message:
            try:
                thread = await bot.fetch_channel(card.message)
                head = f"**Write-up** by {clean_text(who, 60)} · {clean_text(entry.key[2], 120)}"
                if link:
                    head += f"\n<{link}>"
                await thread.send(content=(head + "\n\n" + body)[:2000], files=staged[:10])
                pieces = []
                for name, text in documents:
                    for index, chunk in enumerate(expand_text(text)):
                        label = f"**{name}**" if not index else f"**{name}** (continued)"
                        pieces.append(f"{label}\n\n{chunk}")
                for piece in pieces[:EXPAND_MESSAGES]:
                    await thread.send(content=piece[:2000])
                if len(pieces) > EXPAND_MESSAGES:
                    await thread.send(content="*The rest of the attachment is in the file.*")
            except discord.HTTPException:
                log.warning("Cannot post the write-up for %s", entry.key)
        return ident

    def key_for(self, challenge):
        for key in self.catalog():
            if challenge_id(key) == challenge:
                return key
        raise ValueError("The challenge is no longer in the catalog.")

    def accept_writeup(self, writeup_id, actor):
        record = self.bot.store.writeup(writeup_id)
        if record is None:
            raise ValueError("Unknown write-up.")
        if record.state != "posted":
            raise ValueError(f"This write-up is already {record.state}.")
        key = self.key_for(record.challenge)
        folder = release_folder(
            self.bot.archive, key, getattr(getattr(self.bot, "publisher", None), "paths", None)
        )
        if not has_challenge_folder(self.bot.archive, key, getattr(self.bot.publisher, "paths", None)):
            raise ValueError("The challenge folder has moved or disappeared.")
        slug = f"writeup-{writeup_id}"
        target = folder / "writeups" / slug
        target.mkdir(parents=True, exist_ok=True)
        document = target / "writeup.md"
        sections = [record.body.rstrip()]
        files = []
        for name, size, digest, stored in self.bot.store.writeup_files(writeup_id):
            source = self.bot.repo / stored
            if not source.is_file() or source.is_symlink():
                raise ValueError(f"Staged file {name} is missing.")
            shutil.copyfile(source, target / name)
            files.append({"path": f"writeups/{slug}/{name}", "bytes": size, "sha256": digest})
            text = markdown_text(name, source.read_bytes())
            if text:
                sections.append(f"## {name}\n\n{text}")
        document.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
        files.append(
            {
                "path": f"writeups/{slug}/writeup.md",
                "bytes": document.stat().st_size,
                "sha256": hashlib.sha256(document.read_bytes()).hexdigest(),
            }
        )
        self.record_manifest(folder, record, slug, files)
        self.bot.store.settle_writeup(writeup_id, "accepted", str(target.relative_to(self.bot.repo)), actor)
        self.bot.store.audit(actor, "writeup.accept", f"writeup:{writeup_id}", str(target))
        return str(target.relative_to(self.bot.repo))

    def record_manifest(self, folder, record, slug, files):
        path = folder / "manifest.json"
        data = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.is_file()
            else {"schema": "ctf-archive-bot/manifest@1"}
        )
        writeups = [item for item in data.get("writeups", []) if isinstance(item, dict)]
        writeups.append(
            {
                "slug": slug,
                "author": clean_text(record.author_name, 60) or "anonymous",
                "created_at": record.created_at,
                "visibility": record.visibility,
                "link": record.link,
                "files": files,
            }
        )
        data["writeups"] = writeups[-50:]
        atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


class WriteupChoice(discord.ui.View):
    """Pick one posted write-up of a challenge, then accept or reject it."""

    def __init__(self, bot, interaction, key, records, action):
        super().__init__(timeout=600)
        self.bot = bot
        self.owner = interaction.user.id
        self.key = tuple(key)
        self.records = list(records)
        self.action = action
        self.message = None
        select = discord.ui.Select(
            placeholder="Choose a write-up",
            options=[
                discord.SelectOption(
                    label=clip(
                        f"#{record.id} · {record.author_name or 'anonymous'} · {record.visibility}", 100
                    ),
                    value=str(index),
                )
                for index, record in enumerate(self.records)
            ],
        )

        async def choose(interaction):
            self.stop()
            await drop_components(interaction)
            await self.bot.review_writeup(interaction, self.records[int(select.values[0])], self.action)

        select.callback = choose
        self.add_item(select)

    def content(self):
        return f"{len(self.records)} write-up(s) waiting for /ctf writeup {self.action}."

    async def interaction_check(self, interaction):
        self.message = getattr(interaction, "message", None) or self.message
        return await claim(interaction, self.owner)

    async def on_timeout(self):
        await drop_view(self.message)

    async def on_error(self, interaction, error, item):
        await self.bot.report_error(interaction, error)


class FlagModal(discord.ui.Modal):
    def __init__(self, flow, entry, parent, flag="", note=""):
        super().__init__(title=clip("Submit flag · " + entry.key[2], 45), timeout=900)
        self.flow, self.entry, self.parent = flow, entry, parent
        self.flag = discord.ui.TextInput(
            placeholder="flag{...}", max_length=MAX_FLAG, required=True, default=flag
        )
        self.note = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=False, max_length=500, default=note
        )
        self.add_item(
            discord.ui.Label(
                text="Flag",
                component=self.flag,
                description="Only its signature and an encrypted copy are stored.",
            )
        )
        self.add_item(
            discord.ui.Label(
                text="How you got it",
                component=self.note,
                description="Optional. Shown in the challenge thread.",
            )
        )

    async def on_submit(self, interaction):
        await self.flow.review(interaction, self.entry, self.parent, self.flag.value, self.note.value)


class ReviewView(discord.ui.View):
    def __init__(self, flow, entry, parent, flag, note):
        super().__init__(timeout=900)
        self.flow, self.entry, self.parent, self.flag, self.note = flow, entry, parent, flag, note
        self.owner = None

    def content(self, user):
        target = status_for(self.flow.bot, self.entry.key)
        return (
            f"Confirm the flag for **{discord.utils.escape_markdown(self.entry.key[2])}**\n"
            f"sha256 · `{crypto.digest(self.flag)[:16]}…` · {len(self.flag)} characters\n"
            f"Status after confirmation · **{STATES[target][0]}**\n"
            f"The thread is renamed to `{clip(title(self.entry, target), 98)}` "
            f"and you are recorded as the solver.\n"
            f"Write-ups are optional and never change the status. This card expires in 15 minutes."
        )

    async def interaction_check(self, interaction):
        if self.owner is None:
            self.owner = interaction.user.id
        return interaction.user.id == self.owner

    @discord.ui.button(label="Confirm & mark solved", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        await interaction.response.defer()
        try:
            link = await self.flow.confirm(interaction, self.entry, self.parent, self.flag, self.note)
        except ValueError as exc:
            await interaction.edit_original_response(content=str(exc)[:1500], view=None)
            return
        self.stop()
        await interaction.edit_original_response(
            content=f"Recorded. [Open the challenge thread]({link})", view=None
        )

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary)
    async def edit(self, interaction, button):
        await drop_components(interaction)
        await interaction.response.send_modal(
            FlagModal(self.flow, self.entry, self.parent, self.flag, self.note)
        )
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was recorded.", view=None)


class WriteupModal(discord.ui.Modal):
    def __init__(self, flow, entry, parent):
        super().__init__(title=clip("Write-up · " + entry.key[2], 45), timeout=1800)
        self.flow, self.entry, self.parent = flow, entry, parent
        self.body = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=4000,
            placeholder="Approach, dead ends, the script that solved it…",
        )
        self.link = discord.ui.TextInput(required=False, max_length=500, placeholder="https://…")
        self.visibility = discord.ui.Select(
            options=[
                discord.SelectOption(label="Public in the thread", value="public", default=True),
                discord.SelectOption(label="Managers only", value="managers"),
            ]
        )
        self.files = discord.ui.FileUpload(required=False, max_values=MAX_FILES)
        self.add_item(discord.ui.Label(text="Write-up", component=self.body))
        self.add_item(discord.ui.Label(text="Link", component=self.link, description="Optional."))
        self.add_item(discord.ui.Label(text="Visibility", component=self.visibility))
        self.add_item(
            discord.ui.Label(
                text="Attachments", component=self.files, description="Up to 2 files, 20 MB in total."
            )
        )

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        visibility = self.visibility.values[0] if self.visibility.values else "public"
        try:
            ident = await self.flow.stage_writeup(
                interaction,
                self.entry,
                self.parent,
                self.body.value,
                self.link.value or None,
                visibility,
                list(self.files.values or []),
            )
        except ValueError as exc:
            await interaction.followup.send(str(exc)[:1500], ephemeral=True)
            return
        await interaction.followup.send(
            f"Write-up #{ident} posted. A manager can archive it with /ctf writeup accept id:{ident}.",
            ephemeral=True,
        )
