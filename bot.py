import discord
import kickmenu
from discord.ext import commands, tasks
import os
import responses
import fun
from datetime import datetime, timedelta
import asyncio
import globals
from dotenv import load_dotenv
from ai_stuff import (
    ai_gen_text_response_image,
    generate_ai_reply,
    iter_gemini_model_names,
    register_ai_features,
)

load_dotenv()

current_time = datetime.now()


async def send_message(message):
    response = await responses.handle_response(message)
    if response:
        await message.channel.send(response)


def get_int_env(name: str):
    value = os.getenv(name)
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def run_discord_bot():
    intents = discord.Intents.all()
    bot = commands.Bot(command_prefix="!", intents=intents)
    token = os.getenv("DISCORD_TOKEN")
    ai_reply_channel_id = get_int_env("AI_REPLY_CHANNEL_ID")
    deletion_log_channel_id = get_int_env("DELETION_LOG_CHANNEL_ID")
    birthday_channel_id = get_int_env("BIRTHDAY_CHANNEL_ID")
    moderation_log_channel_id = get_int_env("MODERATION_LOG_CHANNEL_ID")
    nickname_alert_channel_id = get_int_env("NICKNAME_ALERT_CHANNEL_ID")


    @bot.event
    async def on_ready():
        print(f'Logged on as {bot.user}!')

        await bot.tree.sync()
        birthday_checker.start()  # Start the background task
        for model_name in iter_gemini_model_names():
            print(model_name)


    @bot.event
    async def on_message(message):
        if message.author == bot.user:
            return

        if ai_reply_channel_id and message.channel.id == ai_reply_channel_id:
            reply = await generate_ai_reply(
                message,
            )
            await message.channel.send(reply)

        if message.attachments:
            for attachment in message.attachments:
                content_type = attachment.content_type or ""
                if content_type.startswith("image"):
                    filename = attachment.filename
                    await attachment.save(filename)
                    print(f"Saved image file: {filename}")
                    os.remove(filename)
                    response = await ai_gen_text_response_image(attachment)
                    await message.channel.send(response)
                elif content_type.startswith("video") and message.content == "hailee":
                    filename = attachment.filename
                    await attachment.save(filename)
                    print(f"Saved video file: {filename}")
                    await fun.violate_resolution(filename, "output.mp4", 36, 36)
                    file = discord.File("output.mp4")
                    await message.channel.send(file=file)
                    os.remove(filename)

        print(f'{message.author} said: "{message.content}" ({message.channel})')
        await send_message(message)
        await bot.process_commands(message)

    #@bot.event
    async def on_message_delete(message):
        folder = "deletions"
        if not os.path.exists(folder):
            os.makedirs(folder)

        log_channel = bot.get_channel(deletion_log_channel_id) if deletion_log_channel_id else None
        if message.attachments:
            for attachment in message.attachments:
                print(f"{message.author} deleted attachment: {attachment}")
                await attachment.save(f"{folder}/{attachment.filename}")
                if log_channel:
                    await log_channel.send(f"Saved deleted attachment from {message.author}.")
        else:
            print(f"{message.author} deleted message: {message.content}")
            if log_channel and message.content:
                await log_channel.send(f"{message.author} deleted: {message.content}")

    @bot.event
    async def on_message_edit(before, after):
        log_channel = bot.get_channel(moderation_log_channel_id) if moderation_log_channel_id else None
        if log_channel and before.content != after.content:
            await log_channel.send(
                f"{before.author} edited a message: {before.content} -> {after.content}"
            )

    @bot.event
    async def on_member_update(before, after):
        if before.nick != after.nick and nickname_alert_channel_id:
            channel = bot.get_channel(nickname_alert_channel_id)
            async for entry in after.guild.audit_logs(limit=1, action=discord.AuditLogAction.member_update):
                if entry.user != after and not entry.user.guild_permissions.administrator and entry.user != after.guild.owner:
                    await channel.send(
                        f"{entry.user.name} tried to change {after.name}'s nickname from {before.nick} to {after.nick}."
                    )
                    if after.nick != before.nick:
                        await after.edit(nick=before.nick)

    # Birthday checking task - runs daily at midnight
    @tasks.loop(hours=24)
    async def birthday_checker():
        if not birthday_channel_id:
            return
        channel = bot.get_channel(birthday_channel_id)
        todays_birthdays = fun.check_today_birthdays()

        if todays_birthdays:
            for user_id, age in todays_birthdays:
                try:
                    user = await bot.fetch_user(user_id)
                    greeting = fun.birthday_greeting(user, age)
                    await channel.send(greeting)
                except Exception as e:
                    print(f"Error sending birthday greeting to user {user_id}: {e}")
    
    @birthday_checker.before_loop
    async def before_birthday_checker():
        await bot.wait_until_ready()
        now = datetime.now()
        tomorrow = now + timedelta(days=1)
        midnight = tomorrow.replace(hour=0, minute=0, second=0, microsecond=0)
        wait_seconds = (midnight - now).total_seconds()
        await asyncio.sleep(wait_seconds)
                        

    @bot.hybrid_command()
    async def shutup(ctx, member: discord.Member):
        current_time = discord.utils.utcnow()
        await member.timeout(current_time + timedelta(seconds=7), reason="Short timeout")

    @bot.hybrid_command()
    async def iwanttoplayagame(ctx, member: discord.Member):
        menu = kickmenu.TimeoutMenu(member)
        await ctx.send(f"{member.name}, pick your fate!", view=menu)

    @bot.hybrid_command()
    async def heat_riser(ctx):
        globals.heat += 1
        await ctx.send(f"Raising the heat.\nThe current heat is now {globals.heat}.")

    register_ai_features(bot)
    bot.run(token)
