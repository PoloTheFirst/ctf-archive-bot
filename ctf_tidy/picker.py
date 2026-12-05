import discord

from .archive import competition_order
from .discord_sync import clip
from .state import STATES

LABELS = ("competition", "category", "challenge", "status")
PAGE_SIZE = 25


class Picker(discord.ui.View):
    def __init__(self, bot, interaction, entries):
        super().__init__(timeout=600)
        self.bot = bot
        self.owner = interaction.user.id
        self.guild = interaction.guild
        self.entries = entries
        self.path = []
        self.page = 0
        self.render()

    def choices(self):
        depth = len(self.path)
        if depth == 3:
            return list(STATES)
        prefix = tuple(self.path)
        options = {k[depth] for k in self.entries if k[:depth] == prefix}
        return sorted(options, key=competition_order if not depth else lambda n: (n.casefold(), n))

    def content(self):
        parts = [discord.utils.escape_markdown(part) for part in self.path]
        if len(parts) == 3:
            entry = self.entries[tuple(self.path)]
            channel_id = self.bot.store.channels(self.guild.id)[self.path[0]]
            card = self.bot.store.card(channel_id, entry.identifier)
            if card:
                parts.append(f"Current status · {STATES[card.status][0]}")
        return "\n".join(parts + [f"Choose a {LABELS[len(self.path)]}."])

    def render(self):
        self.clear_items()
        choices = self.choices()
        start = self.page * PAGE_SIZE
        visible = choices[start:start + PAGE_SIZE]
        status = len(self.path) == 3
        select = discord.ui.Select(placeholder=f"Choose a {LABELS[len(self.path)]}",
                                   options=[discord.SelectOption(label=clip(STATES[v][0] if status else v, 100),
                                                                 value=str(i)) for i, v in enumerate(visible)])
        async def choose(interaction):
            value = visible[int(select.values[0])]
            if status:
                await interaction.response.defer()
                entry = self.entries[tuple(self.path)]
                channel = self.bot.available(interaction).get(self.path[0])
                if not channel:
                    await interaction.edit_original_response(content="You need access to this competition.", view=None)
                    return
                async with self.bot.work:
                    link = await self.bot.publisher.apply_status(channel, entry, value)
                await interaction.edit_original_response(
                    content=f"[{discord.utils.escape_markdown(entry.key[2])}]({link}) · {STATES[value][0]}", view=None)
                self.stop()
            else:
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
            button = discord.ui.Button(label=label, row=1,
                                       disabled=(step == -1 and not self.page) or
                                                (step == 1 and start + PAGE_SIZE >= len(choices)))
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
        return interaction.user.id == self.owner and interaction.guild_id == self.guild.id

    async def on_error(self, interaction, error, item):
        await self.bot.report_error(interaction, error)
