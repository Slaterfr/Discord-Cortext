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

# Load environment variables from .env file in the bot directory
load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")


class NexusBot(commands.Bot):
    """Discord bot with one-time setup_hook cog loading & slash command sync."""

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # Required for on_message and mentions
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

        # Load Mission Tracker cog if present
        if os.path.exists(os.path.join(os.path.dirname(__file__), 'cogs', 'mission_tracking.py')):
            try:
                await self.load_extension('cogs.mission_tracking')
                print("✓ Loaded Mission Tracker cog")
            except Exception as e:
                print(f"✗ Error loading Mission Tracker cog: {e}")

        try:
            synced = await self.tree.sync()
            print(f"✓ Synced {len(synced)} slash command(s)")
        except Exception as e:
            print(f"✗ Error syncing commands: {e}")

    async def close(self):
        # Cleanly close shared HTTP session in tf_commands if loaded
        try:
            from cogs.tf_commands import tf_api
            await tf_api.close()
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

    if not GROQ_API_KEY:
        print("❌ ERROR: GROQ_API_KEY not found in environment variables!")
        exit(1)

    print("🚀 Starting Nexus Bot...")
    bot.run(DISCORD_TOKEN)
