import random
from datetime import timedelta

import discord

import config
import fun


async def handle_response(message):
    """Small non-AI easter eggs and community reactions."""
    msg = message.content.lower().strip()

    if msg in {"overwatch", "ow"}:
        try:
            await message.channel.send(file=discord.File("videos/overwatch.mp4"))
        except FileNotFoundError:
            pass
        return None

    if msg == "swag":
        try:
            await message.channel.send(file=discord.File("images/swag.jpg"))
        except FileNotFoundError:
            pass
        return None

    if random.randint(1, 150) == 1:
        await message.channel.send("You're talking a lot today!")
        try:
            await message.author.timeout(
                discord.utils.utcnow() + timedelta(minutes=config.heat),
                reason="Automatic cooldown",
            )
        except discord.DiscordException:
            pass
        config.heat = 1
        await message.channel.send("Cooldown level has been reset.")

    if msg.startswith("flop"):
        if message.mentions:
            return f"{fun.flopper_engage(message.mentions[0])} is in flop mode."
        await message.channel.send("Mention someone to flop.")

    if msg.startswith("unflop"):
        if message.mentions and message.mentions[0] != message.author:
            return f"{fun.flopper_disengage(message.mentions[0])} is out of flop mode."
        await message.channel.send("Mention someone to unflop.")

    if fun.is_flopped(message):
        await message.add_reaction("\N{UPSIDE-DOWN FACE}")

    if random.randint(1, 6) <= 3:
        return None

    if "sleepnite" in msg or "bedtime" in msg:
        await message.channel.send("Looks like bedtime.")

    if "chomp" in msg:
        await message.channel.send("\N{SHARK}")

    if "admin" in msg:
        await message.channel.send(
            "Looks like someone is getting their permissions adjusted!"
        )

    return None
