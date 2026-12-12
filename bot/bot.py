import logging
import os
import sys
import discord
from discord.ext import commands
from dotenv import load_dotenv

# Reconfigure stdout/stderr to use UTF-8 to prevent UnicodeEncodeError on Windows console
if sys.platform == "win32":
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8')

# Configure structured, unbuffered console logging for host/container log viewers (Render/Railway/Docker)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
_cortex_logger = logging.getLogger("cortex")
if not _cortex_logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    _cortex_logger.addHandler(_handler)
_cortex_logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
_cortex_logger.propagate = False
logger = logging.getLogger("cortex.bot")

# Load environment variables from .env file in the bot directory
load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_OWNER_API_KEY = os.getenv("GEMINI_OWNER_API_KEY")
ENABLE_MEMBERS_INTENT = os.getenv("ENABLE_MEMBERS_INTENT", "false").strip().lower() in ("1", "true", "yes")


class NexusBot(commands.Bot):
    """Discord bot with one-time setup_hook cog loading & slash command sync."""

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # Required for on_message and mentions
        if ENABLE_MEMBERS_INTENT:
            intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        # Load TF commands cog once at startup (not on every reconnect)
        try:
            await self.load_extension('cogs.tf_commands')
            print("✓ Loaded TF commands cog")
        except Exception as e:
            print(f"✗ Error loading TF commands: {e}")
            import traceback
            traceback.print_exc()

        try:
            synced = await self.tree.sync()
            print(f"✓ Synced {len(synced)} slash command(s)")
        except Exception as e:
            print(f"✗ Error syncing commands: {e}")

    async def close(self):
        # Cleanly close shared HTTP session in tf_commands and Gemini clients if loaded
        try:
            from cogs.tf_commands import tf_api
            await tf_api.close()
        except Exception:
            pass
        try:
            from ai.gemini_client import close_gemini_clients
            await close_gemini_clients()
        except Exception:
            pass
        await super().close()


bot = NexusBot()


@bot.event
async def on_ready():
    """Called when the bot connects/reconnects to Discord Gateway."""
    print(f"✓ Bot ready as {bot.user}")
    print(f"✓ Message Content Intent: {bot.intents.message_content}")


@bot.event
async def on_message(message):
    await bot.process_commands(message)


@bot.event
async def on_error(event, *args, **kwargs):
    """Global error handler."""
    import traceback
    print(f"Error in {event}: {args} {kwargs}")
    traceback.print_exc()


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        print("❌ ERROR: DISCORD_TOKEN not found in environment variables!")
        exit(1)

    if not GEMINI_API_KEY:
        logger.error("GEMINI_API_KEY not found in environment variables!")
        exit(1)

    from ai.gemini_client import (
        GEMINI_MODEL,
        GEMINI_OWNER_MODEL,
        mask_api_key,
        resolve_thinking_level,
    )

    logger.info(
        "Gemini public config | model=%s thinking=%s key=%s",
        GEMINI_MODEL,
        resolve_thinking_level(GEMINI_MODEL, os.getenv("GEMINI_THINKING_LEVEL")),
        mask_api_key(GEMINI_API_KEY),
    )
    if GEMINI_OWNER_API_KEY:
        logger.info(
            "Gemini owner config | model=%s thinking=%s key=%s (dedicated)",
            GEMINI_OWNER_MODEL,
            resolve_thinking_level(GEMINI_OWNER_MODEL, os.getenv("GEMINI_OWNER_THINKING_LEVEL") or "medium"),
            mask_api_key(GEMINI_OWNER_API_KEY),
        )
    else:
        logger.info(
            "Gemini owner config | model=%s thinking=%s (falling back to GEMINI_API_KEY)",
            GEMINI_OWNER_MODEL,
            resolve_thinking_level(GEMINI_OWNER_MODEL, os.getenv("GEMINI_OWNER_THINKING_LEVEL") or "medium"),
        )

    logger.info("Starting Nexus Bot...")
    bot.run(DISCORD_TOKEN)
