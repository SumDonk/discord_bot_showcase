"""Optional local-model commands for the main bot.

These commands are inactive unless config.ENABLE_LOCAL_MODEL_PLUGIN is true. They give
you a text-only local LM Studio path and, when kokoro-onnx is installed, a local voice
path that is independent of the Gemini Live bridge.

The persona is shared with the main bot: buddy_system.build_system_prompt() supplies
the same affinity-aware voice as Gemini, just without tool directives because this
path has no function calling wired up.

kokoro-onnx / soundfile load lazily, so importing this module never requires them.
"""
import asyncio
import os

import discord
from discord.ext import commands

import buddy_system
from local_model import local_ai

try:  # only needed for the voice commands; imported lazily so the rest still works
    from local_model import local_tts_engine
except Exception:  # pragma: no cover - kokoro deps absent
    local_tts_engine = None

CONTEXT_LINES = 8


async def _recent_channel_context(channel, current_message_id=None, limit=CONTEXT_LINES):
    """Recent clean messages, oldest first, as 'Name: text' lines."""
    context = []
    if channel is None:
        return context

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
        print(f"[LocalModel] Could not fetch channel history: {e}")

    return context


def _local_persona(user_id: str, display_name: str) -> str:
    """The shared persona for a local model: buddy aware, but no tool directives.

    include_tools=False because a local model has no function calling wired up here, and
    telling it about adjust_buddy_points would only make it talk about the tools.
    """
    return buddy_system.build_system_prompt(
        str(user_id), display_name=display_name, include_tools=False
    )


async def _local_reply(author_id, author_name, prompt, channel, message_id=None) -> str:
    context = await _recent_channel_context(channel, current_message_id=message_id)
    return await local_ai.generate_local_reply(
        prompt,
        author_name=author_name,
        context_lines=context,
        system_prompt=_local_persona(author_id, author_name),
    )


def _clamp(text: str) -> str:
    return text if len(text) <= 2000 else text[:1997] + "..."


def register_local_model_features(bot: commands.Bot):

    # ---------------- text ----------------

    @bot.command(name="hlocal", aliases=["hl"])
    async def hailee_local_prefix(ctx, *, prompt: str = ""):
        """Chat with Hailee using your local LM Studio model."""
        if not prompt:
            return await ctx.send("Ask me something. Example: `!hl what are you doing?`")

        async with ctx.typing():
            reply = await _local_reply(
                ctx.author.id, ctx.author.display_name, prompt, ctx.channel, ctx.message.id
            )
            await ctx.reply(reply)

    @bot.tree.command(
        name="hailee_local",
        description="Talk to Hailee via your local LM Studio model",
    )
    async def hailee_local_slash(interaction: discord.Interaction, prompt: str):
        await interaction.response.defer()
        reply = await _local_reply(
            interaction.user.id,
            interaction.user.display_name,
            prompt,
            interaction.channel,
            getattr(interaction, "id", None),
        )
        await interaction.followup.send(_clamp(reply))

    # ---------------- voice ----------------

    @bot.command(name="localjoin", aliases=["lj", "joinlocal"])
    async def local_join(ctx):
        """Connect to your VC for local (Kokoro) voice replies."""
        if not ctx.guild:
            return await ctx.send("Voice commands only work inside a server VC.")
        if not ctx.author.voice:
            return await ctx.send("Join a VC first!")

        target = ctx.author.voice.channel

        if ctx.voice_client:
            if ctx.voice_client.channel.id != target.id:
                await ctx.voice_client.move_to(target)
        else:
            try:
                await target.connect(timeout=60.0, reconnect=True)
            except Exception as e:
                return await ctx.send(f"Voice connect failed: {e}")

        await ctx.send(
            "🔊 **Local voice mode** (LM Studio + Kokoro). "
            "Use `!localspeak <something>` or `!ls` to hear me.\n"
            "If the Gemini live bridge is running, use `!leave` first."
        )

    @bot.command(name="localspeak", aliases=["ls", "localtalk", "speaklocal"])
    async def local_speak(ctx, *, prompt: str = ""):
        """Local model answers, Kokoro speaks it in the VC, text posted in channel."""
        if not ctx.guild:
            return await ctx.send("Voice commands only work inside a server VC.")
        if not prompt:
            return await ctx.send("Say something! Example: `!ls what are you doing today?`")
        if local_tts_engine is None:
            return await ctx.send(
                "Local voice needs the TTS deps: `pip install -r local_model/requirements.txt`"
            )

        if not ctx.voice_client:
            if ctx.author.voice:
                try:
                    await ctx.author.voice.channel.connect(timeout=60.0, reconnect=True)
                except Exception as e:
                    return await ctx.send(f"Voice connect failed: {e}")
            else:
                return await ctx.send("I'm not in a voice channel! Use `!localjoin` or `!lj` first.")

        try:
            await ctx.message.add_reaction("🎙️")
        except Exception:
            pass

        async with ctx.channel.typing():
            reply_text = await _local_reply(
                ctx.author.id, ctx.author.display_name, prompt, ctx.channel, ctx.message.id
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

            def after_playback(error):
                if error:
                    print(f"[LocalVoice] {error}")
                try:
                    if os.path.exists(temp_wav):
                        os.remove(temp_wav)
                except OSError:
                    pass

            if ctx.voice_client.is_playing():
                ctx.voice_client.stop()

            ctx.voice_client.play(discord.FFmpegPCMAudio(temp_wav), after=after_playback)
            await ctx.reply(reply_text)

    @bot.command(name="localleave", aliases=["ll", "leavelocal"])
    async def local_leave(ctx):
        """Disconnect from voice."""
        if not ctx.guild:
            return await ctx.send("I'm not in a voice channel.")

        if ctx.voice_client:
            await ctx.voice_client.disconnect(force=True)
            await ctx.send("Disconnected from VC.")
        else:
            await ctx.send("I'm not in a voice channel.")
