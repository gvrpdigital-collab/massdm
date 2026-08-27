import asyncio
import os
import random
import time

import discord
from discord import app_commands


DM_DELAY_SECONDS = 10.0
JITTER_SECONDS = 2.0
LONG_BREAK_SECONDS = 120
BREAK_INTERVAL = 20
MAX_RATE_LIMIT_RETRIES = 3
PROGRESS_INTERVAL = 100  # Added: Log progress to console every 100 DMs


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

# Expected format of DISCORD_TOKEN: "token1,token2,token3"
RAW_TOKENS = os.getenv("DISCORD_TOKEN", "")
TOKENS = [t.strip() for t in RAW_TOKENS.split(",") if t.strip()]

GUILD_ID = os.getenv("DISCORD_GUILD_ID")

if len(TOKENS) < 1:
    raise RuntimeError("DISCORD_TOKEN is required and should contain comma-separated tokens.")

intents = discord.Intents.default()
intents.members = True

# Global list to track all bot instances
ALL_BOTS = []


class AppealBot(discord.Client):
    def __init__(self, token_index):
        super().__init__(intents=intents)
        self.token_index = token_index
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        # Only register the /sendappeal command
        command = app_commands.Command(
            name="sendappeal",
            description="Sends a safe, delayed DM to all members with a specific role",
            callback=send_appeal,
        )
        command.default_permissions = discord.Permissions(administrator=True)
        self.tree.add_command(command)

        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            try:
                await self.tree.sync(guild=guild)
            except discord.Forbidden as error:
                raise RuntimeError(
                    f"Bot {self.token_index + 1} cannot access guild {GUILD_ID}. "
                    "Invite this bot to the server with applications.commands, "
                    "or check DISCORD_GUILD_ID."
                ) from error
            print(f"Bot {self.token_index + 1}: Slash commands registered for the configured guild.")
        else:
            await self.tree.sync()
            print(f"Bot {self.token_index + 1}: Global slash commands registered.")

    async def on_ready(self):
        print(f"Bot {self.token_index + 1} is online as {self.user}")


async def dm_worker(bot: discord.Client, user_ids: list[int], message: str) -> tuple[int, int]:
    sent = 0
    failed = 0
    start_time = time.monotonic()
    total = len(user_ids)
    
    if total == 0:
        return sent, failed

    print(f"[Bot {bot.user.name}] Started sending to {total} members.")

    for index, uid in enumerate(user_ids):
        # Interval check for break
        if index > 0 and index % BREAK_INTERVAL == 0:
            print(f"[Bot {bot.user.name}] Interval reached ({index} DMs processed). Taking a 2-minute break...")
            await asyncio.sleep(LONG_BREAK_SECONDS)

        await asyncio.sleep(DM_DELAY_SECONDS + random.uniform(0, JITTER_SECONDS))

        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            try:
                user = await bot.fetch_user(uid)
                await user.send(message)
                sent += 1
                break
            except discord.RateLimited as error:
                if attempt == MAX_RATE_LIMIT_RETRIES:
                    failed += 1
                    print(f"[Bot {bot.user.name}] Rate limit persisted for {uid}; giving up after retries.")
                    break
                print(f"[Bot {bot.user.name}] Rate limited. Waiting {error.retry_after:.1f}s before retrying...")
                await asyncio.sleep(error.retry_after)
            except discord.HTTPException as error:
                failed += 1
                print(f"[Bot {bot.user.name}] Failed to DM {uid}: {error}")
                break

        processed = index + 1
        # Log progress every 100 DMs (or at the very last DM)
        if processed % PROGRESS_INTERVAL == 0 or processed == total:
            elapsed = round(time.monotonic() - start_time)
            avg_sec_per_dm = elapsed / processed
            remaining_dms = total - processed
            eta_seconds = round(remaining_dms * avg_sec_per_dm)
            
            eta_hours, remainder = divmod(eta_seconds, 3600)
            eta_minutes, _ = divmod(remainder, 60)
            
            eta_str = f"{eta_hours}h {eta_minutes}m" if eta_hours > 0 else f"{eta_minutes}m"
            
            print(
                f"[Bot {bot.user.name}] [Progress] {processed}/{total} processed | "
                f"Sent: {sent} | Failed: {failed} | "
                f"Elapsed: {round(elapsed / 60)}m | ETA: ~{eta_str}"
            )

    return sent, failed


async def send_appeal(interaction: discord.Interaction, role: discord.Role, message: str):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Only administrators can use this command.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        members = [member async for member in interaction.guild.fetch_members(limit=None)]
        user_ids = [member.id for member in members if role in member.roles and not member.bot]
    except discord.HTTPException:
        await interaction.followup.send("Failed to fetch members.", ephemeral=True)
        return

    total = len(user_ids)
    num_bots = len(ALL_BOTS)
    
    # Calculate realistic estimated time including LONG_BREAK_SECONDS
    if total:
        dms_per_bot = total / num_bots
        avg_delay_per_dm = DM_DELAY_SECONDS + (JITTER_SECONDS / 2)
        base_dm_time = dms_per_bot * avg_delay_per_dm
        break_time = (dms_per_bot // BREAK_INTERVAL) * LONG_BREAK_SECONDS
        estimated_minutes = round((base_dm_time + break_time) / 60)
    else:
        estimated_minutes = 0
    
    await interaction.followup.send(
        f"Starting multi-bot safe-mode DM send for {role.name} to {total} members.\n"
        f"Splitting the load across {num_bots} bot(s).\n"
        f"Estimated completion time: ~{round(estimated_minutes / 60, 1)} hour(s) ({estimated_minutes} mins).",
        ephemeral=True,
    )

    if total == 0:
        await interaction.followup.send("No members with that role were found to DM.", ephemeral=True)
        return

    # Split members evenly among available bots
    chunk_size = (total + num_bots - 1) // num_bots
    chunks = [user_ids[i * chunk_size : (i + 1) * chunk_size] for i in range(num_bots)]

    tasks = []
    start_time = time.monotonic()
    
    for i, bot in enumerate(ALL_BOTS):
        if i < len(chunks) and chunks[i]:
            tasks.append(dm_worker(bot, chunks[i], message))

    results = await asyncio.gather(*tasks)

    sent = sum(r[0] for r in results)
    failed = sum(r[1] for r in results)
    duration = round(time.monotonic() - start_time)
    
    await interaction.followup.send(
        f"DM sending complete!\nSent: {sent}\nFailed: {failed}\nTime: {round(duration / 3600, 2)} hours",
        ephemeral=True,
    )


async def main():
    global ALL_BOTS

    for i, token in enumerate(TOKENS):
        bot = AppealBot(token_index=i)
        ALL_BOTS.append(bot)

    tasks = []

    # Stagger logins so the bots do not connect simultaneously.
    for bot, token in zip(ALL_BOTS, TOKENS):
        print(f"Logging in Bot {bot.token_index + 1}...")
        tasks.append(asyncio.create_task(bot.start(token)))
        await asyncio.sleep(5.0)

    # Keep the process running while all bots remain online.
    await asyncio.gather(*tasks)


asyncio.run(main())
