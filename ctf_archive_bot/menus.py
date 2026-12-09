"""Shared behaviour for every interactive menu."""
import discord


async def drop_view(message) -> None:
    """Remove the controls from a menu that is no longer listening."""
    if message is None:
        return
    try:
        await message.edit(view=None)
    except discord.HTTPException:
        pass


async def drop_components(interaction) -> None:
    """Clear the menu behind an interaction that has handed off.

    A stopped view keeps looking clickable, and the next click there answers
    "didn't respond in time", so each hand-off removes the dead controls.
    """
    await drop_view(getattr(interaction, "message", None))


async def claim(interaction, owner, guild_id=None) -> bool:
    """Accept the click when it belongs to the menu owner."""
    if interaction.user.id == owner and (guild_id is None or interaction.guild_id == guild_id):
        return True
    await interaction.response.send_message("This menu belongs to someone else. Run the command yourself.",
                                            ephemeral=True)
    return False
