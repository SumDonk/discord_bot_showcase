import asyncio
from datetime import datetime, timedelta
from typing import List, Optional

import aiohttp
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

import buddy_system
import config
import fun
import kickmenu
import personalities
import responses
from ai_stuff import (
    ai_gen_text_response_image,
    ai_gen_text_response_video,
    ai_gen_text_response_youtube,
    debug_footer_for_error,
    generate_ai_reply,
    is_reply_to_hailee,
    iter_gemini_model_names,
    register_ai_features,
)

load_dotenv()


def _to_discord_color(color_val) -> discord.Color:
    if isinstance(color_val, discord.Color):
        return color_val
    if isinstance(color_val, int):
        return discord.Color(color_val)
    return discord.Color.default()


async def safe_send(channel, content: str, **kwargs):
    """Send text, splitting past Discord's 2000-character limit and retrying network hiccups."""
    chunks: List[str] = []
    remaining = content or ""
    while len(remaining) > 2000:
        window = remaining[:2000]
        cut = window.rfind("\n\n")
        if cut < 800:
            cut = window.rfind("\n")
        if cut < 800:
            cut = window.rfind(" ")
        if cut < 800:
            cut = 2000
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)

    sent = None
    for chunk in chunks:
        for attempt in range(3):
            try:
                sent = await channel.send(chunk, **kwargs)
                break
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt == 2:
                    print(f"[safe_send] Failed after 3 attempts: {exc}")
                    raise
                await asyncio.sleep(2)
    return sent


async def send_message(message: discord.Message):
    response = await responses.handle_response(message)
    if response:
        await safe_send(message.channel, response)


async def get_or_create_role(guild: discord.Guild, role_key: str) -> Optional[discord.Role]:
    conf = config.BUDDY_ROLES.get(role_key)
    if not conf:
        return None

    role = discord.utils.get(guild.roles, name=conf["name"])
    if not role:
        try:
            role = await guild.create_role(
                name=conf["name"],
                color=_to_discord_color(conf["color"]),
                reason="Auto-created Buddy System Role",
            )
        except discord.Forbidden:
            print(f"[RoleManager] Missing Manage Roles permission in {guild.name}.")
            return None
        except Exception as e:
            print(f"[RoleManager] Error creating role {conf['name']}: {e}")
            return None
    return role


async def update_buddy_roles(guild: discord.Guild):
    if not config.ENABLE_ROLE_SYNC or not config.ENABLE_BUDDY_SYSTEM:
        return
    if not guild or not guild.me.guild_permissions.manage_roles:
        return

    enemy_role = await get_or_create_role(guild, "enemy")
    bestie_role = await get_or_create_role(guild, "bestie")
    favorite_role = await get_or_create_role(guild, "favorite")
    least_role = await get_or_create_role(guild, "least_favorite")

    member_scores = {}
    for member in guild.members:
        if member.bot:
            continue
        member_scores[member] = buddy_system.get_points(str(member.id))

    active_scores = {m: pts for m, pts in member_scores.items() if pts != 0}

    max_pts = max(active_scores.values()) if active_scores else None
    min_pts = min(active_scores.values()) if active_scores else None

    top_members = (
        [m for m, pts in active_scores.items() if pts == max_pts and max_pts > 0]
        if max_pts
        else []
    )
    bottom_members = (
        [m for m, pts in active_scores.items() if pts == min_pts and min_pts < 0]
        if min_pts
        else []
    )

    for member, pts in member_scores.items():
        try:
            if enemy_role:
                if pts <= -300 and enemy_role not in member.roles:
                    await member.add_roles(enemy_role, reason="Buddy points <= -300")
                elif pts > -300 and enemy_role in member.roles:
                    await member.remove_roles(enemy_role, reason="Buddy points > -300")

            if bestie_role:
                if pts >= 286 and bestie_role not in member.roles:
                    await member.add_roles(bestie_role, reason="Buddy points >= 286")
                elif pts < 286 and bestie_role in member.roles:
                    await member.remove_roles(bestie_role, reason="Buddy points < 286")

            if favorite_role:
                if member in top_members and favorite_role not in member.roles:
                    await member.add_roles(favorite_role, reason="Top buddy points leader")
                elif member not in top_members and favorite_role in member.roles:
                    await member.remove_roles(
                        favorite_role, reason="No longer top buddy points leader"
                    )

            if least_role:
                if member in bottom_members and least_role not in member.roles:
                    await member.add_roles(least_role, reason="Lowest active buddy points")
                elif member not in bottom_members and least_role in member.roles:
                    await member.remove_roles(
                        least_role, reason="No longer lowest buddy points"
                    )

        except discord.Forbidden:
            pass
        except Exception as e:
            print(f"[RoleManager] Failed to update roles for {member.display_name}: {e}")


def run_discord_bot():
    intents = discord.Intents.all()
    bot = commands.Bot(command_prefix=config.COMMAND_PREFIX, intents=intents)
    token = config.DISCORD_TOKEN

    @bot.event
    async def on_ready():
        print(f"Logged on as {bot.user}!")
        if not getattr(bot, "_commands_synced", False):
            try:
                synced = await bot.tree.sync()
                print(f"[Commands] Synced {len(synced)} application commands.")
                bot._commands_synced = True
            except Exception as exc:
                print(f"[Commands] Could not sync application commands: {exc}")
        if (
            config.ENABLE_BIRTHDAYS
            and config.BIRTHDAY_CHANNEL_ID
            and not birthday_checker.is_running()
        ):
            birthday_checker.start()
        if config.ENABLE_BUDDY_SYSTEM and not buddy_decay_task.is_running():
            buddy_decay_task.start()

        try:
            for model_name in iter_gemini_model_names():
                print(f"[ModelAvailable] {model_name}")
        except Exception as exc:
            print(f"[ModelAvailable] Could not list Gemini models: {exc}")

    @bot.event
    async def on_message(message: discord.Message):
        if message.author.bot or message.author == bot.user:
            return

        author_id_str = str(message.author.id)
        author_name = message.author.display_name
        is_dm = message.guild is None

        # Prefix and slash commands always win over conversational handling.
        ctx = await bot.get_context(message)
        if ctx.valid:
            await bot.process_commands(message)
            return

        is_designated_channel = (
            message.channel.id in config.AI_CHANNEL_IDS if config.AI_CHANNEL_IDS else False
        )
        can_reply = is_designated_channel or is_dm
        if bot.user and bot.user in message.mentions:
            can_reply = True
        if not can_reply and message.reference:
            try:
                can_reply = await is_reply_to_hailee(
                    message, bot.user.id if bot.user else None
                )
            except Exception as exc:
                print(f"[ReplyCheck] Could not check reply target: {exc}")
        if not can_reply:
            return

        if message.attachments:
            for attachment in message.attachments:
                content_type = attachment.content_type or ""
                if content_type.startswith("image"):
                    async with message.channel.typing():
                        try:
                            response = await ai_gen_text_response_image(
                                attachment,
                                message.content,
                                user_id=author_id_str,
                                author_name=author_name,
                                message=message,
                            )
                            await safe_send(message.channel, response)
                            if message.guild:
                                await update_buddy_roles(message.guild)
                        except Exception as exc:
                            print(f"Error generating image response: {exc}")
                            detail = debug_footer_for_error(exc)
                            await safe_send(
                                message.channel,
                                f"Something went wrong while processing the image.{detail}",
                            )
                    return

                if content_type.startswith("video"):
                    async with message.channel.typing():
                        try:
                            response = await ai_gen_text_response_video(
                                attachment,
                                message.content,
                                user_id=author_id_str,
                                author_name=author_name,
                                message=message,
                            )
                            await safe_send(message.channel, response)
                            if message.guild:
                                await update_buddy_roles(message.guild)
                        except ValueError as exc:
                            await safe_send(message.channel, str(exc))
                        except Exception as exc:
                            print(f"Error generating video response: {exc}")
                            detail = debug_footer_for_error(exc)
                            await safe_send(
                                message.channel,
                                f"Something went wrong while processing the video.{detail}",
                            )
                    return

        if "youtube.com/" in message.content or "youtu.be/" in message.content:
            async with message.channel.typing():
                try:
                    youtube_reply = await ai_gen_text_response_youtube(
                        message.content,
                        user_id=author_id_str,
                        author_name=author_name,
                    )
                    if youtube_reply:
                        await safe_send(message.channel, youtube_reply)
                        if message.guild:
                            await update_buddy_roles(message.guild)
                except Exception as exc:
                    print(f"Error generating YouTube response: {exc}")
                    detail = debug_footer_for_error(exc)
                    await safe_send(
                        message.channel,
                        f"Something went wrong while processing the YouTube link.{detail}",
                    )
            return

        if can_reply:
            async with message.channel.typing():
                try:
                    reply = await generate_ai_reply(message)
                    if reply:
                        await safe_send(message.channel, reply)
                except Exception as exc:
                    print(f"Error generating auto-chat reply: {exc}")
                    detail = debug_footer_for_error(exc)
                    await safe_send(
                        message.channel,
                        f"Something went wrong while processing your message.{detail}",
                    )
            if message.guild:
                await update_buddy_roles(message.guild)
            print(f'{message.author} said: "{message.content}" ({message.channel})')
            await send_message(message)

    @bot.event
    async def on_message_delete(message: discord.Message):
        if not config.ENABLE_MOD_LOGS or not config.DELETION_LOG_CHANNEL_ID:
            return
        log_channel = bot.get_channel(config.DELETION_LOG_CHANNEL_ID)
        if not log_channel:
            return

        if message.attachments:
            for attachment in message.attachments:
                await log_channel.send(
                    f"Message deleted by {message.author} with attachment: {attachment.filename}"
                )
        elif message.content:
            await log_channel.send(f"{message.author} deleted: {message.content}")

    @bot.event
    async def on_message_edit(before: discord.Message, after: discord.Message):
        if not config.ENABLE_MOD_LOGS or not config.MODERATION_LOG_CHANNEL_ID:
            return
        log_channel = bot.get_channel(config.MODERATION_LOG_CHANNEL_ID)
        if log_channel and before.content != after.content:
            await log_channel.send(
                f"{before.author} edited a message: {before.content} -> {after.content}"
            )

    @bot.event
    async def on_member_update(before: discord.Member, after: discord.Member):
        if not config.ENABLE_MOD_LOGS or not config.NICKNAME_ALERT_CHANNEL_ID:
            return
        if before.nick != after.nick:
            channel = bot.get_channel(config.NICKNAME_ALERT_CHANNEL_ID)
            if not channel:
                return
            async for entry in after.guild.audit_logs(
                limit=1, action=discord.AuditLogAction.member_update
            ):
                if (
                    entry.user != after
                    and not entry.user.guild_permissions.administrator
                    and entry.user != after.guild.owner
                ):
                    await channel.send(
                        f"{entry.user.name} tried to change {after.name}'s nickname "
                        f"from {before.nick} to {after.nick}."
                    )
            if after.nick != before.nick:
                try:
                    await after.edit(nick=before.nick)
                except discord.Forbidden:
                    pass

    # ------------------ BUDDY SYSTEM COMMANDS ------------------

    @bot.hybrid_command(
        name="buddypoints",
        description="Check buddy points for the server or a specific member",
    )
    async def check_buddypoints(ctx: commands.Context, member: Optional[discord.User] = None):
        if not config.ENABLE_BUDDY_SYSTEM:
            return await ctx.send("The Buddy System is currently disabled in config.py.")

        if member:
            target_id = str(member.id)
            pts = buddy_system.get_points(target_id)
            confidant_id = buddy_system.get_confidant()
            slot_taken = confidant_id is not None
            is_confidant = slot_taken and confidant_id == target_id
            tier = personalities.get_tier_name(
                pts, is_confidant=is_confidant, slot_taken=slot_taken
            )
            vibe = personalities.get_archetype(
                pts, is_confidant=is_confidant, slot_taken=slot_taken
            )

            embed = discord.Embed(
                title=f"Buddy Status for {member.display_name}",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="Buddy Points", value=f"**{pts}**", inline=True)
            embed.add_field(name="Personality Tier", value=f"{tier}\n{vibe}", inline=True)

            can_view_memories = (
                member.id == ctx.author.id or config.is_admin(ctx.author)
            )
            profile = buddy_system.get_profile(target_id) if can_view_memories else {}
            facts = buddy_system.get_facts(target_id) if can_view_memories else {}
            gap = buddy_system.get_last_seen_gap(target_id)

            if profile or facts:
                parts = []
                if profile:
                    parts.append(
                        "**Profile**\n"
                        + "\n".join(f"`{k}`: {v}" for k, v in profile.items())
                    )
                if facts:
                    parts.append(
                        f"**Facts ({len(facts)}/8)**\n"
                        + "\n".join(
                            f"`{k}`: {entry.get('value', '')}"
                            for k, entry in facts.items()
                        )
                    )
                mem_text = "\n".join(parts)
            elif can_view_memories:
                mem_text = "*No memories stored yet.*"
            else:
                mem_text = "*Private. Only they (or an admin) can view stored memories.*"

            embed.add_field(name="Memories", value=mem_text, inline=False)
            if gap:
                embed.set_footer(text=f"Last spoke {gap}")
            return await ctx.send(embed=embed)

        embed = discord.Embed(
            title="Buddy Points Standings", color=discord.Color.blurple()
        )

        server_scores = []
        confidant_id = buddy_system.get_confidant()
        slot_taken = confidant_id is not None
        if ctx.guild:
            for guild_member in ctx.guild.members:
                if guild_member.bot:
                    continue
                pts = buddy_system.get_points(str(guild_member.id))
                server_scores.append(
                    (guild_member.display_name, pts, str(guild_member.id))
                )
        else:
            for u_id, pts in buddy_system.buddy_points.items():
                user_obj = bot.get_user(int(u_id))
                name = user_obj.display_name if user_obj else f"User {u_id}"
                server_scores.append((name, pts, u_id))

        server_scores.sort(key=lambda x: x[1], reverse=True)

        if not server_scores:
            embed.description = "No buddy points recorded yet."
        else:
            description_lines = []
            for rank, (name, pts, uid) in enumerate(server_scores, start=1):
                is_confidant = slot_taken and confidant_id == uid
                tier = personalities.get_tier_name(
                    pts, is_confidant=is_confidant, slot_taken=slot_taken
                )
                vibe = personalities.get_archetype(
                    pts, is_confidant=is_confidant, slot_taken=slot_taken
                )
                line = f"**{rank}. {name}**: {pts} points *({tier})* {vibe}"
                if len("\n".join(description_lines + [line])) > 3900:
                    description_lines.append("*...and more (list truncated).*")
                    break
                description_lines.append(line)

            embed.description = "\n".join(description_lines)

        await ctx.send(embed=embed)

    @bot.hybrid_command(
        name="setpoints", description="Set buddy points for a member (Admin only)"
    )
    async def set_buddypoints(ctx: commands.Context, member: discord.User, points: int):
        if not config.ENABLE_BUDDY_SYSTEM:
            return await ctx.send("The Buddy System is currently disabled in config.py.")
        if not config.is_admin(ctx.author):
            return await ctx.send("You don't have permission to use this command.")

        buddy_system.set_points(str(member.id), points)
        confidant_id = buddy_system.get_confidant()
        slot_taken = confidant_id is not None
        is_confidant = slot_taken and confidant_id == str(member.id)
        new_tier = personalities.get_tier_name(
            points, is_confidant=is_confidant, slot_taken=slot_taken
        )
        vibe = personalities.get_archetype(
            points, is_confidant=is_confidant, slot_taken=slot_taken
        )
        if ctx.guild:
            await update_buddy_roles(ctx.guild)
        await ctx.send(
            f"Updated **{member.display_name}**'s buddy points to **{points}** "
            f"({new_tier}) - {vibe}"
        )

    @bot.hybrid_command(
        name="clearmemories",
        description="Clear your own memories, or another member's if you are an admin",
    )
    async def clear_member_memories(
        ctx: commands.Context, member: Optional[discord.User] = None
    ):
        if not config.ENABLE_BUDDY_SYSTEM:
            return await ctx.send("The Buddy System is currently disabled in config.py.")

        target = member or ctx.author
        if target.id != ctx.author.id and not config.is_admin(ctx.author):
            return await ctx.send(
                "You can only clear your own memories. Ask a server administrator "
                "to clear another member's."
            )

        buddy_system.clear_memories(str(target.id))
        if target.id == ctx.author.id:
            return await ctx.send("Cleared everything I had stored about you.")
        await ctx.send(f"Cleared all stored memories for **{target.display_name}**.")

    @bot.hybrid_command(
        name="addmemory",
        description="Manually store one keyed fact about a member (Admin only)",
    )
    async def add_member_memory(
        ctx: commands.Context,
        member: discord.User,
        key: str,
        *,
        value: str,
    ):
        if not config.ENABLE_BUDDY_SYSTEM:
            return await ctx.send("The Buddy System is currently disabled in config.py.")
        if not config.is_admin(ctx.author):
            return await ctx.send("You don't have permission to use this command.")

        result = buddy_system.manage_memory(str(member.id), "set", key=key, value=value)
        await ctx.send(f"**{member.display_name}**: {result}")

    # ------------------ HYBRID MINIGAMES / FUN COMMANDS ------------------

    @bot.hybrid_command(
        name="shutup", description="Temporarily timeout a member for 7 seconds"
    )
    async def shutup(ctx: commands.Context, member: discord.Member):
        current_time = discord.utils.utcnow()
        try:
            await member.timeout(
                current_time + timedelta(seconds=7), reason="Short timeout command"
            )
            await ctx.send(f"Timed out {member.name} for 7 seconds.")
        except discord.DiscordException:
            await ctx.send("Unable to timeout member (missing permissions).")

    @bot.hybrid_command(
        name="iwanttoplayagame",
        description="Interactive 50/50 timeout choice game",
    )
    async def iwanttoplayagame(ctx: commands.Context, member: discord.Member):
        await kickmenu.show_timeout_menu(ctx, member)

    @bot.hybrid_command(
        name="heat_riser", description="Increase global cooldown heat level"
    )
    async def heat_riser(ctx: commands.Context):
        config.heat += 1
        await ctx.send(f"Raising the heat.\nThe current heat is now {config.heat}.")

    # ------------------ BACKGROUND TASKS ------------------

    @tasks.loop(hours=24)
    async def buddy_decay_task():
        buddy_system.apply_inactivity_decay(
            days_inactive=config.BUDDY_DECAY_DAYS,
            decay_step=config.BUDDY_DECAY_STEP,
        )
        for guild in bot.guilds:
            await update_buddy_roles(guild)

    @buddy_decay_task.before_loop
    async def before_buddy_decay():
        await bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def birthday_checker():
        channel = bot.get_channel(config.BIRTHDAY_CHANNEL_ID) if config.BIRTHDAY_CHANNEL_ID else None
        if not channel:
            return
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
        await asyncio.sleep((midnight - now).total_seconds())

    register_ai_features(bot, role_update_callback=update_buddy_roles)

    if config.ENABLE_LOCAL_MODEL_PLUGIN:
        try:
            from local_model.plugin import register_local_model_features

            register_local_model_features(bot)
        except Exception as exc:
            print(f"[LocalModel] Plugin not loaded: {exc}")

    bot.run(token)
