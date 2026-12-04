"""Standalone local bot: LM Studio for text, Kokoro ONNX for voice.

Run it directly (the main bot does not start it):

    python local_model/main.py

Needs its own DISCORD_TOKEN in local_model/.env (copy .env.example). If you would
rather have these in the main bot instead of a second process,
use plugin.py instead of running this file.
"""
import asyncio
import os
import sys

import discord
from discord.ext import commands
from dotenv import load_dotenv

try:  # imported as a package
    from local_model import local_ai, local_tts_engine
except ImportError:  # run directly: python local_model/main.py
    import local_ai
    import local_tts_engine

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
if not DISCORD_TOKEN:
    print("Error: DISCORD_TOKEN not found in local_model/.env")
    print("       Copy local_model/.env.example to local_model/.env and fill it in.")
    sys.exit(1)

# Comma-separated list of channels where the local bot replies without being prompted.
raw_channels = os.getenv("CHAT_CHANNEL_ID", "")
DESIGNATED_CHANNEL_IDS = {
    int(cid.strip()) for cid in raw_channels.split(",") if cid.strip().isdigit()
}

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print("=" * 50)
    print(f"  Local Bot is online as {bot.user}!")
    print("  Prefix: ! (e.g. !h, !join, !speak, !leave)")
    if DESIGNATED_CHANNEL_IDS:
        print(f"  Auto-chat channels: {sorted(DESIGNATED_CHANNEL_IDS)}")
    print("  Auto-chat in DMs: active")
    print("=" * 50)
    try:
        synced = await bot.tree.sync()
        print(f"  Synced {len(synced)} slash command(s).")
    except Exception as e:
        print(f"  Failed to sync slash commands: {e}")


async def get_recent_channel_context(channel, current_message_id=None, limit=8):
    """Recent clean text messages, oldest first, for conversational context."""
    context = []
    try:
        async for msg in channel.history(limit=limit, oldest_first=False):
            if current_message_id and msg.id == current_message_id:
                continue
            if msg.content and not msg.content.startswith(("!", "/")):
                cleaned = local_ai.clean_message_text(msg.content)
                if cleaned:
                    context.append(f"{msg.author.display_name}: {cleaned}")
        context.reverse()
    except Exception as e:
        print(f"[Context] Could not fetch channel history: {e}")
    return context


@bot.event
async def on_message(message: discord.Message):
    if message.author == bot.user or message.author.bot:
        return

    # Commands win over auto-chat.
    ctx = await bot.get_context(message)
    if ctx.valid:
        await bot.process_commands(message)
        return

    is_dm = message.guild is None
    is_designated = message.channel.id in DESIGNATED_CHANNEL_IDS

    if is_dm or is_designated:
        if not message.content.strip():
            return

        async with message.channel.typing():
            context = await get_recent_channel_context(
                message.channel, current_message_id=message.id
            )
            reply = await local_ai.generate_local_reply(
                message.content, message.author.display_name, context
            )
            if is_dm:
                await message.channel.send(reply)
            else:
                await message.reply(reply, mention_author=False)
        return

    await bot.process_commands(message)


# ------------------ TEXT ------------------

@bot.command(name="h", aliases=["hailee", "ask"])
async def hailee_chat(ctx, *, prompt: str = ""):
    """Chat with Hailee using your local model."""
    if not prompt:
        return await ctx.send("What's on your mind? (e.g. `!h what are you doing?`)")

    async with ctx.typing():
        context = await get_recent_channel_context(
            ctx.channel, current_message_id=ctx.message.id
        )
        reply = await local_ai.generate_local_reply(prompt, ctx.author.display_name, context)
        await ctx.reply(reply)


@bot.tree.command(name="hailee", description="Talk to Hailee, powered by your local model")
async def hailee_slash(interaction: discord.Interaction, prompt: str):
    await interaction.response.defer()
    context = await get_recent_channel_context(
        interaction.channel, current_message_id=getattr(interaction, "id", None)
    )
    reply = await local_ai.generate_local_reply(
        prompt, interaction.user.display_name, context
    )
    if len(reply) > 2000:
        reply = reply[:1997] + "..."
    await interaction.followup.send(reply)


# ------------------ VOICE ------------------

@bot.command(name="join", aliases=["j"])
async def voice_join(ctx):
    """Connect to your voice channel."""
    if not ctx.guild:
        return await ctx.send("Voice commands only work inside a server.")
    if not ctx.author.voice:
        return await ctx.send("Join a voice channel first!")

    target = ctx.author.voice.channel

    if ctx.voice_client:
        if ctx.voice_client.channel.id != target.id:
            await ctx.voice_client.move_to(target)
    else:
        try:
            await target.connect(timeout=60.0, reconnect=True)
        except Exception as e:
            return await ctx.send(f"Failed to connect to voice: {e}")

    await ctx.send(
        f"Joined **{target.name}**! Use `!speak <prompt>` or `!s <prompt>` to hear me."
    )


@bot.command(name="speak", aliases=["s", "talk"])
async def voice_speak(ctx, *, prompt: str = ""):
    """Ask the local model, speak the answer with Kokoro, and post the text."""
    if not ctx.guild:
        return await ctx.send("Voice commands only work inside a server.")
    if not prompt:
        return await ctx.send("Say something! Example: `!speak what's your favorite dinosaur?`")

    if not ctx.voice_client:
        if ctx.author.voice:
            try:
                await ctx.author.voice.channel.connect(timeout=60.0, reconnect=True)
            except Exception as e:
                return await ctx.send(f"Failed to connect to voice: {e}")
        else:
            return await ctx.send("I'm not in a voice channel! Use `!join` or hop into a VC first.")

    try:
        await ctx.message.add_reaction("🎙️")
    except Exception:
        pass

    async with ctx.channel.typing():
        context = await get_recent_channel_context(
            ctx.channel, current_message_id=ctx.message.id
        )
        reply_text = await local_ai.generate_local_reply(
            prompt, ctx.author.display_name, context
        )

        try:
            temp_wav = await asyncio.to_thread(
                local_tts_engine.synthesize_to_wav,
                reply_text,
                voice=local_tts_engine.DEFAULT_VOICE,
                speed=local_tts_engine.DEFAULT_SPEED,
            )
        except Exception as e:
            print(f"[LocalTTS] Synthesis error: {e}")
            return await ctx.reply(f"TTS error: {e}")

        def cleanup_after_playback(error):
            if error:
                print(f"[VoicePlayback] {error}")
            try:
                if os.path.exists(temp_wav):
                    os.remove(temp_wav)
            except OSError:
                pass

        if ctx.voice_client.is_playing():
            ctx.voice_client.stop()

        ctx.voice_client.play(discord.FFmpegPCMAudio(temp_wav), after=cleanup_after_playback)
        await ctx.reply(reply_text)


@bot.command(name="leave", aliases=["l", "disconnect"])
async def voice_leave(ctx):
    """Disconnect from voice."""
    if ctx.voice_client:
        await ctx.voice_client.disconnect(force=True)
        await ctx.send("Disconnected from voice.")
    else:
        await ctx.send("I'm not in a voice channel.")


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
