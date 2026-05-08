import random
import asyncio
from datetime import timedelta

import discord

import fun
import globals


async def handle_response(message):
    msg = message.content.lower().strip()
    heat = globals.heat
    print(heat)

    if random.randint(1, 150) == 1:
        await message.channel.send("You're talking a lot today.")
        await message.author.timeout(
            discord.utils.utcnow() + timedelta(minutes=heat),
            reason="Automatic cooldown",
        )
        globals.heat = 1
        await message.channel.send("Cooldown level has been reset.")

    if msg.startswith("flop"):
        if message.mentions:
            mentioned_user = message.mentions[0]
            return f"{fun.flopper_engage(mentioned_user)} is in flop mode."
        await message.channel.send("Mention someone to flop.")

    if msg.startswith("unflop"):
        if message.mentions:
            mentioned_user = message.mentions[0]
            if mentioned_user != message.author:
                return f"{fun.flopper_disengage(mentioned_user)} is out of flop mode."
        else:
            await message.channel.send("Mention someone to unflop.")

    if fun.is_flopped(message):
        await message.add_reaction("\N{UPSIDE-DOWN FACE}")

    hit = random.randint(1, 6)
    if hit > 3:
        return None

    if msg in {"overwatch", "ow"}:
        file = discord.File("videos/overwatch.mp4")
        await message.channel.send(file=file)

    if msg == "swag":
        file = discord.File("images/swag.jpg")
        await message.channel.send(file=file)

    if msg == "bisbol":
        file = discord.File("images/bisbolwoman.png")
        await message.channel.send(file=file)

    if msg in {"fake", "mark"}:
        file = discord.File("images/mark.jpg")
        await message.channel.send(file=file)
        await message.channel.send("Did someone say fake?")

    if "love" in msg or "friendship" in msg:
        file = discord.File("images/loveandfriendship.png")
        await message.channel.send(file=file)

    if "fortnite" in msg or "fort" in msg:
        await message.channel.send("I love Fortnite so much...")

    if "sleepnite" in msg or "bedtime" in msg:
        await message.channel.send("Looks like bedtime.")

    if "chomp" in msg:
        await message.channel.send("\N{SHARK}")

    if "admin" in msg:
        await message.channel.send("Looks like someone is getting their permissions taken away!")

    if msg == "papa":
        for delay, response in (
            (0.776, "tutu"),
            (1.392, "tutu"),
            (1.097, "tu"),
            (0.240, "wawa"),
        ):
            await asyncio.sleep(delay)
            await message.channel.send(response)

    if "brawl" in msg or "melty" in msg:
        await message.channel.send("Hop on Fortnite instead.")

    if "prom" in msg:
        await message.channel.send("Of course!")
        await asyncio.sleep(2)
        await message.channel.send("sike.")

    return None
