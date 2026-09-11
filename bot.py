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
PROGRESS_INTERVAL = 100
TARGET_USER_IDS = {
    1535469368786292808,
    1171851914795819081,
}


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
SEND_LOCK = asyncio.Lock()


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


async def dm_worker(
    bot: discord.Client, user_ids: list[int], message: str
) -> tuple[int, int]:
    sent = 0
    failed = 0
    start_time = time.monotonic()
    total = len(user_ids)
    
    if total == 0:
        return sent, failed

    bot_label = f"Bot {getattr(bot, 'token_index', 0) + 1} ({bot.user})"
    print(f"[{bot_label}] Assigned {total} members; worker started.")

    for index, uid in enumerate(user_ids):
        if index > 0 and index % BREAK_INTERVAL == 0:
            print(f"[{bot_label}] Break after {index} members for {LONG_BREAK_SECONDS}s.")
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
                    print(f"[{bot_label}] Rate limit persisted for {uid}; giving up after retries.")
                    break
                print(f"[{bot_label}] Rate limited. Waiting {error.retry_after:.1f}s before retrying...")
                await asyncio.sleep(error.retry_after)
            except discord.HTTPException as error:
                failed += 1
                print(f"[{bot_label}] Failed to DM {uid}: {error}")
                break

        if (index + 1) % PROGRESS_INTERVAL == 0 or index + 1 == total:
            elapsed = round(time.monotonic() - start_time)
            print(
                f"[{bot_label}] Progress: {index + 1}/{total} | "
                f"Sent: {sent} | Failed: {failed} | {elapsed}s elapsed"
            )

    print(
        f"[{bot_label}] Finished: sent={sent}, failed={failed}, "
        f"duration={round(time.monotonic() - start_time)}s."
    )
    return sent, failed


async def send_appeal(interaction: discord.Interaction, role: discord.Role, message: str):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Only administrators can use this command.", ephemeral=True
        )
        return

    if SEND_LOCK.locked():
        await interaction.response.send_message(
            "Another DM send is already running. Wait for it to finish before starting another.",
            ephemeral=True,
        )
        return

    ready_bots = [bot for bot in ALL_BOTS if bot.is_ready()]
    if not ready_bots:
        await interaction.response.send_message(
            "No bot accounts are currently ready to send messages.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        members = [member async for member in interaction.guild.fetch_members(limit=None)]
        role_user_ids = [
            member.id for member in members if role in member.roles and not member.bot
        ]
        user_ids = list(dict.fromkeys([*role_user_ids, *TARGET_USER_IDS]))
    except discord.HTTPException:
        await interaction.followup.send("Failed to fetch members.", ephemeral=True)
        return

    total = len(user_ids)
    num_bots = len(ready_bots)

    await interaction.followup.send(
        f"Starting DM send for role '{role.name}'.\n"
        f"Recipients: {total} non-bot member(s).\n"
        f"Includes {len(TARGET_USER_IDS)} explicit user ID(s).\n"
        f"Ready sender(s): {num_bots}.\n"
        f"Each sender will process its own chunk concurrently.\n"
        f"The estimate excludes Discord rate limits and blocked DMs.",
        ephemeral=True,
    )

    if total == 0:
        await interaction.followup.send("No members with that role were found to DM.", ephemeral=True)
        return

    # Round-robin assignment keeps the chunks balanced even if the bot count changes.
    chunks = [user_ids[index::num_bots] for index in range(num_bots)]
    largest_chunk = max(len(chunk) for chunk in chunks)
    estimated_seconds = largest_chunk * (DM_DELAY_SECONDS + JITTER_SECONDS)
    estimated_seconds += max(0, (largest_chunk - 1) // BREAK_INTERVAL) * LONG_BREAK_SECONDS
    estimated_minutes = max(1, round(estimated_seconds / 60))

    assignments = "\n".join(
        f"Bot {bot.token_index + 1}: {len(chunk)} member(s)"
        for bot, chunk in zip(ready_bots, chunks)
    )
    await interaction.followup.send(
        f"Assignments:\n{assignments}\n"
        f"Estimated minimum: about {estimated_minutes} minute(s) "
        f"with {num_bots} concurrent sender(s).",
        ephemeral=True,
    )

    if SEND_LOCK.locked():
        await interaction.followup.send(
            "Another DM send started while this request was being prepared. "
            "Nothing was sent by this request.",
            ephemeral=True,
        )
        return

    start_time = time.monotonic()
    async with SEND_LOCK:
        results = await asyncio.gather(
            *(dm_worker(bot, chunk, message)
              for bot, chunk in zip(ready_bots, chunks))
        )

    sent = sum(r[0] for r in results)
    failed = sum(r[1] for r in results)
    duration = round(time.monotonic() - start_time)
    bot_breakdown = "\n".join(
        f"Bot {bot.token_index + 1}: sent {result[0]}, failed {result[1]}"
        for bot, result in zip(ready_bots, results)
    )
    
    await interaction.followup.send(
        f"DM sending complete!\n"
        f"Sent: {sent}\n"
        f"Failed: {failed}\n"
        f"Time: {round(duration / 60)} mins\n\n"
        f"Per-bot results:\n{bot_breakdown}",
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
