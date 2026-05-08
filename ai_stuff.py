import asyncio
import audioop
import os
import re
from types import SimpleNamespace

import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types

OPUS_PATH = os.getenv("OPUS_PATH")
if OPUS_PATH and os.path.exists(OPUS_PATH):
    discord.opus.load_opus(OPUS_PATH)

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
LIVE_MODEL_ID = "gemini-3.1-flash-live-preview"
GEMINI_SEND_TIMEOUT = 8.0

client = genai.Client(
    http_options={"api_version": "v1beta"},
    api_key=GEMINI_API_KEY,
)


SYSTEM_PROMPT = """
    Your personality:
    - Your name is Hailee, and you are a chatbot for a Discord bot.
    - You are friendly, witty, and concise.
    - You can use light humor and internet slang when it fits naturally.
    - You enjoy games, internet culture, and playful conversation.
    - Do not list these traits unless the user asks about your personality.
    """

TEST_SYSTEM_PROMPT ='''

'''



CONFIG = types.LiveConnectConfig(
    response_modalities=[types.Modality.AUDIO],
    system_instruction=SYSTEM_PROMPT,
    temperature=1.0,
    # top_p = 1.0,
    # top_k = 5,
    speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Sulafat")
        )
    ),
    output_audio_transcription=types.AudioTranscriptionConfig(),
)


def iter_gemini_model_names():
    for model in client.models.list():
        yield model.name


def clean_message(text):
    if not text:
        return ""

    text = text.replace("@everyone", "").replace("@here", "")
    text = re.sub(r"<@!?(\d+)>", "", text)
    text = re.sub(r"<@&(\d+)>", "", text)
    text = re.sub(r"<#(\d+)>", "", text)
    return text.strip()


async def generate_ai_reply(message):
    channel = message.channel
    new_message = message.content
    author_name = message.author.display_name
    message_id = message.id

    prompt_parts = [f'''System: {SYSTEM_PROMPT}
                    Your Behavior:
                    - You receieve messages with a discord username attached for context, respond to the message as if you are talking to that user.
                    - Prioritze responding to the most recent messages in the conversation, but you can use older messages for context. you should not feel obligated to respond to every message, just because it is recent.
                    - Keep it relatively short, no more than 4 sentences per response''']
    messages = []
    async for msg in channel.history(limit=10, oldest_first=False):
        if message_id is not None and msg.id == message_id:
            continue
        messages.append(msg)
    messages.reverse()

    for msg in messages:
        cleaned = clean_message(msg.content)
        if not cleaned:
            continue
        prompt_parts.append(f"{msg.author.display_name}: {cleaned}")

    prompt_parts.append(f"{author_name}: {clean_message(new_message)}")
    prompt = "\n".join(prompt_parts)
    print(prompt)

    response = client.models.generate_content(
        model="models/gemini-3.1-flash-lite-preview",
        contents=prompt,
        config=types.GenerateContentConfig(
        temperature = 0
        #top_p = 1.0,
        #top_k = 5
    ),
    )
    return response.text


async def ai_gen_text_response_image(attachment):
    print(f"Generating AI response for image: {attachment.filename}")
    image_bytes = await attachment.read()

    # Define the rules separately
    system_rules = (
        f"{SYSTEM_PROMPT}\n"
        "Task: Describe this image briefly and give a reaction to it.\n"
        "Exceptions: "
        "- If there is any context depicting sonic the hedgehog do not describe it. and instaed say 'sonic detected'.\n"
        "- "
    )

    response = client.models.generate_content(
        model="gemma-4-26b-a4b-it",
        config=types.GenerateContentConfig(
            system_instruction=system_rules,
            temperature= 0,
            safety_settings=[
                types.SafetySetting(
                    category="HARM_CATEGORY_HATE_SPEECH", threshold="BLOCK_NONE",
                ),
                types.SafetySetting(
                    category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="BLOCK_MEDIUM_AND_ABOVE"
                ),
                types.SafetySetting(
                    category="HARM_CATEGORY_CIVIC_INTEGRITY", threshold="BLOCK_NONE",
                ),
                types.SafetySetting(
                    category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="BLOCK_MEDIUM_AND_ABOVE"
                ),
                types.SafetySetting(
                    category="HARM_CATEGORY_HARASSMENT", threshold="BLOCK_MEDIUM_AND_ABOVE"
                ),
            ]
        ),
        # 3. Use contents only for the "data" (the image)
        contents=[
            types.Part.from_bytes(
                data=image_bytes,
                mime_type=attachment.content_type or "image/png",
            )
        ]
    )
    
    print("success")
    print(response.text)
    return response.text


def register_ai_features(bot: commands.Bot):
    active_bridges = {}

    @bot.tree.command(name="h-ai-lee", description="hAIlee")
    async def h_ai_lee(interaction: discord.Interaction, prompt: str, image: discord.Attachment = None):
        await interaction.response.defer()
        context_message = SimpleNamespace(
            channel=interaction.channel,
            content=prompt,
            author=interaction.user,
            id=interaction.id,
        )
        reply = await generate_ai_reply(
            context_message,
        )
        await interaction.followup.send(reply)

    @bot.command()
    async def join(ctx):
        if not ctx.author.voice:
            return await ctx.send("Join a VC!")

        existing_bridge = active_bridges.pop(ctx.guild.id, None)
        if existing_bridge:
            existing_bridge.cancel()
            if existing_bridge.task:
                try:
                    await asyncio.wait_for(existing_bridge.task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass

        if ctx.voice_client:
            await ctx.voice_client.disconnect(force=True)
            await asyncio.sleep(0.5)

        try:
            vc = await ctx.author.voice.channel.connect(
                timeout=60.0,
                reconnect=True,
            )
        except asyncio.TimeoutError:
            if ctx.voice_client:
                await ctx.voice_client.disconnect(force=True)
            return await ctx.send("Voice connect timed out. Try `!join` again in a second.")
        except discord.ClientException as e:
            return await ctx.send(f"Voice connect failed: {e}")

        bridge = GeminiVoiceBridge(vc, ctx.guild.id, active_bridges)
        bridge.response_channel = ctx.channel
        active_bridges[ctx.guild.id] = bridge

        bridge.task = asyncio.create_task(bridge.start())
        try:
            await asyncio.wait_for(bridge.wait_until_ready(), timeout=20.0)
        except asyncio.TimeoutError:
            bridge.cancel()
            active_bridges.pop(ctx.guild.id, None)
            if ctx.voice_client:
                await ctx.voice_client.disconnect(force=True)
            return await ctx.send("Gemini Live took too long to start. Try `!join` again.")

        if not bridge.running:
            active_bridges.pop(ctx.guild.id, None)
            if ctx.voice_client:
                await ctx.voice_client.disconnect(force=True)
            return await ctx.send("I couldn't start the Gemini Live bridge. Check the console for the error.")

        await ctx.send("Voice bridge active! Use `!speak` or `!s` to talk to Hailee.")

    @bot.command(name="speak", aliases=["s"])
    async def speak(ctx, *, message: str):
        guild_id = ctx.guild.id
        bridge = active_bridges.get(guild_id)

        if bridge and bridge.running:
            bridge.response_channel = ctx.channel
            await bridge.wait_until_ready()
            if not bridge.running:
                return await ctx.send("The Gemini session closed before it was ready. Try `!speak` again.")
            await bridge.text_queue.put(message)
            await ctx.message.add_reaction("\N{SPEECH BALLOON}")
            return

        if ctx.voice_client:
            await ctx.send("Connection was closed. Reconnecting...")
            new_bridge = GeminiVoiceBridge(ctx.voice_client, guild_id, active_bridges)
            active_bridges[guild_id] = new_bridge
            new_bridge.response_channel = ctx.channel
            new_bridge.task = asyncio.create_task(new_bridge.start())

            await new_bridge.wait_until_ready()
            if not new_bridge.running:
                return await ctx.send("I couldn't reconnect to Gemini Live. Check the console for the error.")
            await new_bridge.text_queue.put(message)
            await ctx.message.add_reaction("\N{CLOCKWISE RIGHTWARDS AND LEFTWARDS OPEN CIRCLE ARROWS}")
            return

        await ctx.send("I'm not in a voice channel! Use `!join` first.")

    @bot.command()
    async def leave(ctx):
        bridge = active_bridges.pop(ctx.guild.id, None)
        if bridge:
            bridge.cancel()

        if ctx.voice_client:
            await ctx.voice_client.disconnect(force=True)
            await ctx.send("Disconnected.")

    return active_bridges


class GeminiAudioSource(discord.AudioSource):
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)

    def read(self):
        if len(self.buffer) < 960:
            return b"\x00" * 3840

        chunk = bytes(self.buffer[:960])
        del self.buffer[:960]
        try:
            upsampled, _ = audioop.ratecv(chunk, 2, 1, 24000, 48000, None)
            return audioop.tostereo(upsampled, 2, 1, 1)
        except Exception:
            return b"\x00" * 3840


class GeminiVoiceBridge:
    def __init__(self, vc, guild_id, active_map):
        self.vc = vc
        self.guild_id = guild_id
        self.active_map = active_map
        self.loop = asyncio.get_running_loop()
        self.text_queue = asyncio.Queue()
        self.outbound_queue = asyncio.Queue()
        self.source = GeminiAudioSource()
        self.response_channel = None
        self.ready = asyncio.Event()
        self.turn_ready = asyncio.Event()
        self.turn_ready.set()
        self.transcript_parts = []
        self.running = True
        self.task = None

    async def wait_until_ready(self):
        await self.ready.wait()

    async def wait_for_turn_ready(self):
        await self.turn_ready.wait()

    def reset_response_state(self):
        self.transcript_parts.clear()

    def append_transcript(self, text):
        text = text.strip()
        if not text:
            return

        if not self.transcript_parts:
            self.transcript_parts.append(text)
            return

        if text[0] in ",.!?;:":
            self.transcript_parts[-1] += text
        else:
            self.transcript_parts.append(text)

    def current_transcript(self):
        return " ".join(self.transcript_parts).strip()

    async def flush_transcript_to_channel(self):
        transcript = self.current_transcript()
        if transcript and self.response_channel:
            await self.response_channel.send(transcript)
        self.reset_response_state()

    def shutdown_bridge(self):
        if not self.running:
            return

        self.running = False
        self.ready.set()
        self.turn_ready.set()
        for queue_obj in (self.text_queue, self.outbound_queue):
            try:
                queue_obj.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def cancel(self):
        self.shutdown_bridge()
        if self.vc.is_playing():
            self.vc.stop()
        if self.task and not self.task.done():
            self.task.cancel()

    async def send_with_timeout(self, session, **kwargs):
        await asyncio.wait_for(
            session.send_realtime_input(**kwargs),
            timeout=GEMINI_SEND_TIMEOUT,
        )

    async def start(self):
        try:
            async with client.aio.live.connect(model=LIVE_MODEL_ID, config=CONFIG) as session:
                print(f">>> SUCCESS: Connected to {LIVE_MODEL_ID}")
                if not self.vc.is_playing():
                    self.vc.play(self.source)

                self.ready.set()
                self.turn_ready.set()

                await asyncio.gather(
                    self.send_text_to_gemini(session),
                    self.send_outbound_to_gemini(session),
                    self.receive_from_gemini(session),
                )
        except asyncio.CancelledError:
            print(f">>> Bridge task cancelled for {self.guild_id}")
        except Exception as e:
            print(f">>> Bridge Error in Guild {self.guild_id}: {e}")
        finally:
            self.running = False
            self.ready.set()
            self.turn_ready.set()
            if self.active_map.get(self.guild_id) == self:
                del self.active_map[self.guild_id]
            print(f">>> Bridge for {self.guild_id} has terminated.")

    async def send_text_to_gemini(self, session):
        while self.running:
            try:
                text_msg = await self.text_queue.get()
                if text_msg is None or not self.running:
                    break

                await self.wait_for_turn_ready()
                self.turn_ready.clear()
                self.reset_response_state()
                print(f"Sending text to Gemini: {text_msg}")
                self.outbound_queue.put_nowait(text_msg)
            except asyncio.TimeoutError:
                print("Text Sender Error: timed out waiting for bridge to accept text")
                self.shutdown_bridge()
            except Exception as e:
                print(f"Text Sender Error: {e}")
                self.shutdown_bridge()

    async def send_outbound_to_gemini(self, session):
        while self.running:
            try:
                text_msg = await self.outbound_queue.get()
                if text_msg is None or not self.running:
                    break

                print(f">>> Outbound text: {text_msg}")
                await self.send_with_timeout(session, text=text_msg)
            except asyncio.TimeoutError:
                print("Gemini Send Error: timed out sending text")
                self.shutdown_bridge()
            except Exception as e:
                print(f"Gemini Send Error: {e}")
                self.shutdown_bridge()

    async def receive_from_gemini(self, session):
        try:
            while self.running:
                async for response in session.receive():
                    if not self.running:
                        break

                    content = response.server_content
                    if not content:
                        continue

                    if content.interrupted:
                        print(">>> Gemini response interrupted")
                        self.source.buffer.clear()
                        await self.flush_transcript_to_channel()
                        self.turn_ready.set()

                    if content.model_turn:
                        for part in content.model_turn.parts:
                            if part.inline_data:
                                self.source.feed(part.inline_data.data)

                    if content.output_transcription and content.output_transcription.text:
                        self.append_transcript(content.output_transcription.text)
                        print(f"Hailee: {content.output_transcription.text.strip()}")

                    if content.generation_complete:
                        print(">>> Gemini generation complete")
                        await self.flush_transcript_to_channel()
                        self.turn_ready.set()

                    if content.waiting_for_input:
                        print(">>> Gemini waiting for input")
                        self.turn_ready.set()

                    if content.turn_complete:
                        print(">>> Gemini turn complete")
                        self.turn_ready.set()
        except Exception as e:
            print(f"Receiver Error: {e}")
            self.shutdown_bridge()
