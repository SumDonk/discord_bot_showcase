import random
from datetime import timedelta

import discord
from discord.ui import Button, View


class TimeoutMenu(View):
    def __init__(self, target_member: discord.Member, timeout: float = 180.0):
        super().__init__(timeout=timeout)
        self.target_member = target_member
        self.timeout_button = random.randint(0, 1)
        self.clicked = False

        labels = ["Left hand", "Right hand"]
        random.shuffle(labels)

        btn1 = Button(label=labels[0], style=discord.ButtonStyle.primary)
        btn2 = Button(label=labels[1], style=discord.ButtonStyle.primary)

        btn1.callback = self.button_callback(0)
        btn2.callback = self.button_callback(1)

        self.add_item(btn1)
        self.add_item(btn2)

    async def on_timeout(self):
        if not self.clicked:
            try:
                current_time = discord.utils.utcnow()
                await self.target_member.timeout(
                    current_time + timedelta(seconds=7),
                    reason="Timeout game expired",
                )
                if self.message and self.message.channel:
                    await self.message.channel.send(
                        f"{self.target_member.name} took too long and has been timed out for 7 seconds!"
                    )
            except Exception:
                pass

            for item in self.children:
                item.disabled = True
            try:
                if self.message:
                    await self.message.edit(view=self)
            except Exception:
                pass

    def button_callback(self, button_index: int):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.target_member.id:
                await interaction.response.send_message(
                    "Only the tagged member can choose.", ephemeral=True
                )
                return

            if self.clicked:
                await interaction.response.send_message(
                    "The game is already decided.", ephemeral=True
                )
                return

            self.clicked = True
            await interaction.response.defer()

            if button_index == self.timeout_button:
                current_time = discord.utils.utcnow()
                timeout_duration = timedelta(seconds=7)
                try:
                    await self.target_member.timeout(
                        current_time + timeout_duration, reason="Lost the game"
                    )
                except Exception:
                    pass
                await interaction.followup.send(
                    f"UNLUCKY! {self.target_member.name} has been timed out for 7 seconds!"
                )
            else:
                await interaction.followup.send(
                    f"LUCKY! {self.target_member.name} survives!"
                )

            for item in self.children:
                item.disabled = True
            try:
                if interaction.message:
                    await interaction.message.edit(view=self)
            except Exception:
                pass

        return callback


async def show_timeout_menu(ctx, target_member: discord.Member):
    """Show the timeout game menu."""
    menu = TimeoutMenu(target_member)
    await ctx.send(f"{target_member.name}, pick your fate!", view=menu)
