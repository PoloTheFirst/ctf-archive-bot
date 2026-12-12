"""Drill-down chooser shared by every command that picks a challenge."""

import discord

from .archive import competition_order
from .discord_sync import clip
from .menus import claim, drop_components, drop_view
from .state import STATES

LABELS = ("competition", "category", "challenge")
PAGE_SIZE = 25


class Picker(discord.ui.View):
    """Pick a competition, then a category, then a challenge.

    on_pick receives the selected (event, category, name) key; the default opens
    the flag form, which is what /ctf update needs.
    """

    def __init__(self, bot, interaction, entries, on_pick=None, start=()):
        super().__init__(timeout=600)
        self.bot = bot
        self.owner = interaction.user.id
        self.guild = interaction.guild
        self.entries = entries
        self.on_pick = on_pick or self.open_flag_form
        self.path = list(start)
        self.page = 0
        self.message = None
        self.render()

    async def open_flag_form(self, interaction, key):
        await self.bot.submissions.open_modal(interaction, "/".join(key))

    def choices(self):
        depth = len(self.path)
        prefix = tuple(self.path)
        options = {k[depth] for k in self.entries if k[:depth] == prefix}
        return sorted(options, key=competition_order if not depth else lambda n: (n.casefold(), n))

    def content(self):
        parts = [discord.utils.escape_markdown(part) for part in self.path]
        if len(self.path) == 3:
            entry = self.entries[tuple(self.path)]
            channel = self.bot.store.channels(self.guild.id).get(self.path[0])
            card = self.bot.store.card(channel, entry.identifier) if channel else None
            if card:
                parts.append(f"Current status · {STATES[card.status][0]}")
        label = LABELS[min(len(self.path), len(LABELS) - 1)]
        return "\n".join([*parts, f"Choose a {label}."])

    def render(self):
        self.clear_items()
        choices = self.choices()
        start = self.page * PAGE_SIZE
        visible = choices[start : start + PAGE_SIZE]
        select = discord.ui.Select(
            placeholder=f"Choose a {LABELS[min(len(self.path), len(LABELS) - 1)]}",
            options=[
                discord.SelectOption(label=clip(value, 100), value=str(index))
                for index, value in enumerate(visible)
            ],
        )

        async def choose(interaction):
            value = visible[int(select.values[0])]
            if len(self.path) == 2:
                self.stop()
                await drop_components(interaction)
                await self.on_pick(interaction, tuple([*self.path, value]))
                return
            self.path.append(value)
            self.page = 0
            self.render()
            await interaction.response.edit_message(content=self.content(), view=self)

        select.callback = choose
        self.add_item(select)
        for label, step in [("Back", None), ("Previous page", -1), ("Next page", 1)]:
            if step is None and not self.path:
                continue
            if step is not None and len(choices) <= PAGE_SIZE:
                continue
            button = discord.ui.Button(
                label=label,
                row=1,
                disabled=(step == -1 and not self.page) or (step == 1 and start + PAGE_SIZE >= len(choices)),
            )

            async def navigate(interaction, direction=step):
                if direction is None:
                    self.path.pop()
                    self.page = 0
                else:
                    self.page += direction
                self.render()
                await interaction.response.edit_message(content=self.content(), view=self)

            button.callback = navigate
            self.add_item(button)

    async def interaction_check(self, interaction):
        self.message = getattr(interaction, "message", None) or self.message
        return await claim(interaction, self.owner, self.guild.id)

    async def on_timeout(self):
        await drop_view(self.message)

    async def on_error(self, interaction, error, item):
        await self.bot.report_error(interaction, error)
