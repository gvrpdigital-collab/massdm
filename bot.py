import asyncio
import os
import random
import time

import discord
from discord import app_commands


DM_DELAY_SECONDS = 3.5
LONG_BREAK_SECONDS = 60
BREAK_INTERVAL = 40
PROGRESS_INTERVAL = 50


def load_env_file(path=".env"):
    """Load simple KEY=VALUE entries without requiring python-dotenv."""
    if not os.path.exists(path):
        return

    with open(path, encoding="utf-8") as env_file:
        for line in env_file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


load_env_file()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("DISCORD_GUILD_ID")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from .env or the environment")

intents = discord.Intents.default()
intents.members = True
intents.dm_messages = True


class AppealBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print("Slash commands registered for the configured guild.")
        else:
            await self.tree.sync()
            print("Global slash commands registered.")

    async def on_ready(self):
        print(f"Bot is online as {self.user}")


bot = AppealBot()


@bot.tree.command(
    name="sendappeal",
    description="Sends a safe, delayed DM to all members with a specific role",
)
@app_commands.describe(role="The role to DM", message="The message to send")
@app_commands.default_permissions(administrator=True)
async def send_appeal(interaction: discord.Interaction, role: discord.Role, message: str):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Only administrators can use this command.", ephemeral=True
        )
        return

    estimated_minutes = round((len(role.members) * 5) / 60)
    await interaction.response.send_message(
        f"Starting safe-mode DM send for {role.name}.\n"
        f"This will take approximately {estimated_minutes} minutes.",
        ephemeral=True,
    )

    try:
        members = [member async for member in interaction.guild.fetch_members(limit=None)]
        members = [member for member in members if role in member.roles]
    except discord.HTTPException:
        await interaction.followup.send("Failed to fetch members.", ephemeral=True)
        return

    total = len(members)
    sent = 0
    failed = 0
    start_time = time.monotonic()

    print(f"Sending DMs to {total} members. Safe-mode active...")

    for index, member in enumerate(members):
        if member.bot:
            continue

        if index > 0 and index % BREAK_INTERVAL == 0:
            print("Interval reached. Taking a 1-minute break...")
            await asyncio.sleep(LONG_BREAK_SECONDS)

        await asyncio.sleep(DM_DELAY_SECONDS + random.uniform(0, 2))

        try:
            await member.send(message)
            sent += 1
        except discord.HTTPException as error:
            failed += 1
            if error.status == 429 or error.code == 50035:
                print("Rate limit detected. Pausing for 5 minutes...")
                await asyncio.sleep(300)
            else:
                print(f"Failed to DM {member}: {error}")

        if (index + 1) % PROGRESS_INTERVAL == 0 or index + 1 == total:
            elapsed = round(time.monotonic() - start_time)
            print(f"[Progress] {index + 1}/{total} | Sent: {sent} | Failed: {failed} | {elapsed}s elapsed")

    duration = round(time.monotonic() - start_time)
    await interaction.followup.send(
        f"Finished!\nSent: {sent}\nFailed: {failed}\nTime: {round(duration / 60)} mins",
        ephemeral=True,
    )


bot.run(TOKEN)