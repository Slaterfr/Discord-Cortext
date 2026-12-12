"""
Discord Bot Commands for TF System Integration

"""

import discord
from discord.ext import commands
from discord import app_commands
import os
import re
from typing import Optional, List
import json
import asyncio
from dotenv import load_dotenv

# Load .env from parent bot directory
env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')
load_dotenv(env_path)
print(f"[TF Commands] Loaded .env from: {env_path}")

# Import the TF API client and Gemini AI package (from parent directory)
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tf_api_client import TFSystemAPI
from ai import (
    GEMINI_MODEL,
    GEMINI_OWNER_MODEL,
    OWNER_DISCORD_ID,
    OwnerAgent,
    has_dedicated_owner_key,
    is_owner_user,
    parse_intent_with_gemini as _gemini_parse_intent,
)

ALLOWED_GUILD_ID = os.getenv('ALLOWED_GUILD_ID')

# Debug: Show which Gemini models & key isolation mode are active (never print keys)
print(f"[TF Commands] Using Gemini public model: {GEMINI_MODEL}")
print(
    f"[TF Commands] Using Gemini owner model: {GEMINI_OWNER_MODEL} "
    f"({'dedicated owner key' if has_dedicated_owner_key() else 'shared key fallback'})"
)

# Initialize TF System API
tf_api = TFSystemAPI(
    api_url=os.getenv('TF_SYSTEM_API_URL'),
    api_key=os.getenv('TF_SYSTEM_API_KEY')
)

# Define allowed roles (Commander, Marshal, General)
ALLOWED_ROLES = ['Staff Team', 'Prospect', 'Commander', 'Marshal', 'General']
GENERAL_ROLE_ID = 729817672585314305
DEVELOPER_DISCORD_ID = OWNER_DISCORD_ID


def is_developer():
    """Decorator to restrict diagnostic commands to the platform developer."""
    async def predicate(interaction: discord.Interaction):
        if interaction.user.id != DEVELOPER_DISCORD_ID:
            await interaction.response.send_message(
                "❌ This command is restricted to the platform developer.",
                ephemeral=True
            )
            return False
        return True

    return app_commands.check(predicate)



def has_tf_permissions():
    """Decorator to check if user has permission to manage sector commands"""
    async def predicate(interaction: discord.Interaction):
        # Developer and Server Admins / Owners always have permission
        if interaction.user.id == DEVELOPER_DISCORD_ID:
            return True
        guild = interaction.guild
        if guild and getattr(interaction.user, 'guild_permissions', None) and interaction.user.guild_permissions.administrator:
            return True
        if guild and guild.owner_id == interaction.user.id:
            return True

        if not hasattr(interaction.user, 'roles'):
            await interaction.response.send_message("❌ You don't have permission to use this command.", ephemeral=True)
            return False

        user_roles = [role.name.lower() for role in interaction.user.roles]
        # Check predefined list or common leadership keywords
        has_permission = any(role in [r.lower() for r in ALLOWED_ROLES] for role in user_roles) or \
                         any(any(k in r for k in ['general', 'commander', 'marshal', 'hct', 'high command', 'admin', 'staff', 'lead']) for r in user_roles)
        
        if not has_permission:
            await interaction.response.send_message(
                "❌ You don't have permission to use this command. Requires staff or sector leadership role.",
                ephemeral=True
            )
            return False
        return True

    return app_commands.check(predicate)


def has_general_role():
    """Decorator to check if user has sector leadership / General role"""
    async def predicate(interaction: discord.Interaction):
        if interaction.user.id == DEVELOPER_DISCORD_ID:
            return True
        guild = interaction.guild
        if guild and getattr(interaction.user, 'guild_permissions', None) and interaction.user.guild_permissions.administrator:
            return True
        if guild and guild.owner_id == interaction.user.id:
            return True

        if not hasattr(interaction.user, 'roles'):
            await interaction.response.send_message("❌ You don't have permission to use this command.", ephemeral=True)
            return False

        has_role = any(
            role.id == GENERAL_ROLE_ID or any(k in role.name.lower() for k in ['general', 'marshal', 'commander', 'hct', 'high command', 'admin', 'leader'])
            for role in interaction.user.roles
        )
        if not has_role:
            await interaction.response.send_message(
                "❌ This command is restricted to sector leadership.",
                ephemeral=True
            )
            return False
        return True

    return app_commands.check(predicate)


async def build_dynamic_system_prompt() -> str:
    """Build system prompt dynamically by consulting the TF System API for activities and ranks."""
    # 1. Fetch dynamic activities from API
    try:
        activity_types = await tf_api.get_activity_types()
    except Exception:
        activity_types = []

    if activity_types:
        act_lines = []
        valid_act_names = []
        for act in activity_types:
            name = act.get("name", "")
            pts = act.get("points", 0.0)
            pts_str = f"{int(pts)}" if pts == int(pts) else f"{pts}"
            limited_str = " (only 1 per cycle)" if act.get("is_limited") else ""
            act_lines.append(f"- {name}: {pts_str} points{limited_str}")
            valid_act_names.append(name)
        activities_text = "\n".join(act_lines)
        valid_activities_text = ", ".join(valid_act_names)
    else:
        activities_text = (
            "- Mission: 0.5 points\n"
            "- Supervision: 1 point\n"
            "- Training: 1 point\n"
            "- Raid or Patrol: 1.5 points\n"
            "- Tryout: 1.5 points\n"
            "- Tryout Certification: 1 point (host only)\n"
            "- Cancelled Training: 0.5 points (only 1 per cycle)\n"
            "- Cancelled Tryout: 0.5 points (only 1 per cycle)\n"
            "- Tryout Grading: 0.5 points (only 1 per cycle)\n"
            "- Dueling Supervision/Evaluation: 0.5 points (only 1 per cycle)\n"
            "- Joint Combat Training (JCT): 1.5 points"
        )
        valid_activities_text = "Raid, Patrol, Training, Mission, Supervision, Tryout, Tryout Certification, Cancelled Training, Cancelled Tryout, Tryout Grading, Dueling Supervision/Evaluation, Joint Combat Training"

    # 2. Fetch dynamic ranks/quotas from API
    try:
        quotas = await tf_api.get_rank_quotas()
    except Exception:
        quotas = []

    try:
        ranks_res = await tf_api.get_ranks()
    except Exception:
        ranks_res = {}

    rank_names = []
    if ranks_res and ranks_res.get("success"):
        rank_names = [r.get("rank_name") for r in ranks_res.get("ranks", []) if r.get("rank_name")]
    if not rank_names and quotas:
        rank_names = [q.get("rank_name") for q in quotas if q.get("rank_name")]
    if not rank_names:
        rank_names = ["Aspirant", "Novice", "Adept", "Crusader", "Paladin", "Exemplar", "Prospect", "Commander", "Marshal", "General", "Chief General"]

    valid_ranks_text = ", ".join(rank_names)

    return f"""You are a command parser for a Taskforce Management System.
Parse user commands and extract the intent and entities.

Valid actions:
- change_rank: Change a member's rank (omit member_name if user refers to themselves)
- get_member_info: Get information about a member (omit member_name if user asks about themselves, e.g. "what is my rank")
- list_members: List all members or filter by rank
- add_member: Add a new member
- remove_member: Remove a member
- log_activity: Log one activity for a member (omit member_name if user says "for me" / "log a training")
- bulk_log_activity: Log multiple activities for one member (quantity > 1; omit member_name for self) OR log an activity for multiple members at once (provide member_names array; include "me" if user includes themselves, e.g. ["me", "Alice"])
- remove_activity: Remove the most-recent activity of a given type for a member (quantity = 1; omit member_name if user says "remove my training" / "from me")
- bulk_remove_activity: Remove multiple activities of the same type for a member (quantity > 1; omit member_name for self)
- count_activities: Count how many activities of a type a member has (omit member_name if user asks about themselves)
- check_points: Check AC points and quota progress (omit member_name if user asks "my points" / "how many points do I have")
- list_activities: List all valid activity types and their point values
- list_quotas: List all rank quota requirements
- list_titles: Show monthly and cycle title standings (optional "month" in YYYY-MM)
- cycle_summary: Show the active AC cycle compliance summary, days left, and top leaders
- check_tenant: Identify which Nexus sector/tenant this Discord server is linked to (e.g., "check tenant", "what sector is this", "identify sector", "tenant status")

Activity Types and Points (live from system):
{activities_text}

Valid ranks: {valid_ranks_text}
Valid activity types: {valid_activities_text}

IMPORTANT: Recognize these variations for listing members:
- "show all members" -> list_members with no rank filter
- "list all members" -> list_members with no rank filter
- "show all [rank]" -> list_members with rank filter (e.g., "show all generals" -> rank: "General")
- "list all [rank]s" -> list_members with rank filter (e.g., "list all commanders" -> rank: "Commander")
- "show [rank]s" -> list_members with rank filter
- "list generals" -> list_members with rank: "General"
- "show commanders" -> list_members with rank: "Commander"
- "what rank is [member name]" -> get_member_info with member name
- "what rank is [member name]" -> get_member_info, look up for members with similar letters, people may use nicknames, if i say "slater" i refer to slaterjl2006 for example

IMPORTANT: Activity & Quota Queries
- "what activities can I log?", "list activities", "show activity points", "what are the activities?" -> list_activities
- "what are the quotas?", "list quotas", "show quota requirements", "how many points do ranks need?" -> list_quotas

Note: Always use SINGULAR form of rank names (General, not Generals; Commander, not Commanders)

CRITICAL: Activity Type Spelling
- Match user speech to the closest valid activity type name listed above.
- "cancelled training" or "canceled training" -> MUST map to "Cancelled Training"
- "cancelled tryout" or "canceled tryout" -> MUST map to "Cancelled Tryout"
- "tryout grading" -> MUST map to "Tryout Grading"
- "dueling supervision" or "evaluation" or "dueling evaluation" -> MUST map to "Dueling Supervision/Evaluation"
- "tryout certification" or "tryout cert" -> MUST map to "Tryout Certification"
- "supervision" -> MUST map to "Supervision"
- "jct" or "joint combat" -> MUST map to "Joint Combat Training"
- This is extremely important for the database to recognize the activity.

IMPORTANT: Self-Reference & Single vs Bulk Activity Logging
- When the user refers to themselves ("for me", "my", "from me", "I") on ANY action (log_activity, bulk_log_activity, remove_activity, bulk_remove_activity, check_points, count_activities, get_member_info, change_rank), OMIT member_name (or set it to "me").
- "log a training for me" or "log a patrol" -> log_activity, member_name omitted
- "log 3 raids for me" -> bulk_log_activity, member_name omitted, activity_type: "Raid", quantity: 3
- "remove my last training" or "undo a patrol for me" -> remove_activity, member_name omitted
- "remove 2 raids from me" -> bulk_remove_activity, member_name omitted, activity_type: "Raid", quantity: 2
- "log a patrol for me, Alice, and Bob" -> bulk_log_activity, member_names: ["me", "Alice", "Bob"], activity_type: "Patrol", quantity: 1
- "log a training for John" -> log_activity, member_name: "John"
- "log 4 trainings for John" -> bulk_log_activity, member_name: "John", quantity: 4
- Rule: if multiple members are named OR quantity > 1, use bulk_log_activity.
- The "quantity" field is always an integer >= 1.

IMPORTANT: Activity Removal Recognition
- "remove training for John" -> remove_activity, activity_type: "Training", quantity: 1
- "undo raid for Sarah" -> remove_activity, activity_type: "Raid", quantity: 1
- "remove 3 trainings for John" or "undo 3 trainings from John" -> bulk_remove_activity, activity_type: "Training", quantity: 3
- "delete 5 missions from Bob" -> bulk_remove_activity, activity_type: "Mission", quantity: 5
- "remove activity from [member]" with no type -> remove_activity with activity_type omitted
- Rule: if a number > 1 is mentioned, use bulk_remove_activity.

IMPORTANT: Count Activity Recognition
- "how many trainings does John have" -> count_activities, member_name: "John", activity_type: "Training"
- "how many missions has Sarah done" -> count_activities, member_name: "Sarah", activity_type: "Mission"
- "count raids for Bob" -> count_activities, member_name: "Bob", activity_type: "Raid"
- "how many activities does X have" -> count_activities, member_name: "X" (no activity_type = show all)
- Optional: "this period" or "this cycle" -> period_only: true

IMPORTANT: Check Points Recognition
- "how many points do I have" -> check_points with no member name
- "what are my points" -> check_points with no member name
- "check my progress" -> check_points with no member name
- "how many points does [member] have" -> check_points with member name
- "what are [member]'s points" -> check_points with member name
- "check points for [member]" -> check_points with member name

Examples of correct parsing:
1.  "show all generals" -> {{"action": "list_members", "parameters": {{"rank": "General"}}}}
2.  "change John to Commander" -> {{"action": "change_rank", "parameters": {{"member_name": "John", "new_rank": "Commander"}}}}
3.  "log a cancelled training for Clicky" -> {{"action": "log_activity", "parameters": {{"member_name": "Clicky", "activity_type": "Cancelled Training"}}}}
4.  "log 4 trainings for John" -> {{"action": "bulk_log_activity", "parameters": {{"member_name": "John", "activity_type": "Training", "quantity": 4}}}}
5.  "log 8 missions for Sarah" -> {{"action": "bulk_log_activity", "parameters": {{"member_name": "Sarah", "activity_type": "Mission", "quantity": 8}}}}
6.  "remove training for John" -> {{"action": "remove_activity", "parameters": {{"member_name": "John", "activity_type": "Training"}}}}
7.  "undo raid for Sarah" -> {{"action": "remove_activity", "parameters": {{"member_name": "Sarah", "activity_type": "Raid"}}}}
8.  "remove 3 trainings from John" -> {{"action": "bulk_remove_activity", "parameters": {{"member_name": "John", "activity_type": "Training", "quantity": 3}}}}
9.  "delete 5 missions from Bob" -> {{"action": "bulk_remove_activity", "parameters": {{"member_name": "Bob", "activity_type": "Mission", "quantity": 5}}}}
10. "how many trainings does John have" -> {{"action": "count_activities", "parameters": {{"member_name": "John", "activity_type": "Training"}}}}
11. "count raids for Sarah this cycle" -> {{"action": "count_activities", "parameters": {{"member_name": "Sarah", "activity_type": "Raid", "period_only": true}}}}
12. "how many activities does Bob have" -> {{"action": "count_activities", "parameters": {{"member_name": "Bob"}}}}
13. "how many points does John have" -> {{"action": "check_points", "parameters": {{"member_name": "John"}}}}
14. "what activities can I log?" -> {{"action": "list_activities", "parameters": {{}}}}
15. "what are the quotas?" -> {{"action": "list_quotas", "parameters": {{}}}}

Respond ONLY with a JSON object in this format:
{{
  "action": "action_name",
  "parameters": {{
    "member_name": "extracted name or omit for self",
    "member_names": ["optional list when logging for multiple operatives"],
    "new_rank": "rank name",
    "rank": "rank filter",
    "activity_type": "activity type",
    "quantity": 1,
    "description": "optional notes",
    "month": "optional YYYY-MM for list_titles",
    "period_only": false
  }},
  "confidence": 0.0-1.0
}}

If you can't parse the command, set action to "unknown" and explain in a "reason" field."""


async def parse_intent_with_gemini(user_message: str) -> dict:
    """
    Use Google AI Studio Gemini (public API key, stateless, strict TF-only JSON schema)
    to parse standard member TF commands without blocking the event loop.
    """
    system_prompt = await build_dynamic_system_prompt()
    return await _gemini_parse_intent(user_message=user_message, system_prompt=system_prompt)


async def _deliver_bot_message(
    bot: commands.Bot,
    interaction: discord.Interaction,
    target_channel_id: Optional[str],
    body: str,
    embed_title: Optional[str] = None,
) -> tuple[bool, str]:
    """Resolve channel, enforce guild boundary, and deliver a plain or embed message through Cortex."""
    clean_body = (body or "").replace("\\n", "\n").strip()
    if not clean_body:
        return False, "Message body cannot be empty."

    # Resolve target channel
    target_channel = None
    if target_channel_id:
        digits = re.sub(r"\D", "", str(target_channel_id))
        if not digits:
            return False, f"Invalid channel ID: `{target_channel_id}`."
        cid_int = int(digits)
        target_channel = bot.get_channel(cid_int)
        if target_channel is None:
            try:
                target_channel = await bot.fetch_channel(cid_int)
            except Exception as e:
                return False, f"Could not access channel `{cid_int}`: {e}"
    else:
        target_channel = interaction.channel

    if not target_channel or not hasattr(target_channel, "send"):
        return False, "Target channel is not a text-capable channel."

    # Security: non-developers may only send to channels inside the same Discord server
    target_guild = getattr(target_channel, "guild", None)
    if interaction.user.id != DEVELOPER_DISCORD_ID:
        if not target_guild or target_guild.id != interaction.guild_id:
            return False, "You can only send messages to channels within this Discord server."

    # Verify bot permissions in target channel
    if target_guild:
        bot_perms = target_channel.permissions_for(target_guild.me)
        if not bot_perms.send_messages:
            return False, f"Cortex lacks `Send Messages` permission in <#{target_channel.id}>."
        if embed_title and not bot_perms.embed_links:
            return False, f"Cortex lacks `Embed Links` permission in <#{target_channel.id}>."

    try:
        clean_title = (embed_title or "").strip()
        if clean_title:
            # Send as clean Nexus Electric Cyan embed (up to 4096 chars per embed)
            chunks = []
            remaining = clean_body
            while len(remaining) > 4000:
                split_at = remaining.rfind("\n", 0, 4000)
                if split_at == -1:
                    split_at = 4000
                chunks.append(remaining[:split_at].strip())
                remaining = remaining[split_at:].strip()
            if remaining:
                chunks.append(remaining)

            first_msg = None
            for idx, chunk in enumerate(chunks):
                embed = discord.Embed(
                    title=clean_title if idx == 0 else f"{clean_title} (cont.)",
                    description=chunk,
                    color=discord.Color.from_rgb(50, 197, 232),
                    timestamp=discord.utils.utcnow(),
                )
                embed.set_footer(text="Nexus Operations // Official Broadcast")
                sent = await target_channel.send(embed=embed)
                if first_msg is None:
                    first_msg = sent
            return True, f"Broadcast delivered to <#{target_channel.id}> ([Jump to message]({first_msg.jump_url}))."

        # Plain text message: auto-chunk cleanly on newlines if > 2000 chars
        chunks = []
        remaining = clean_body
        while len(remaining) > 1950:
            split_at = remaining.rfind("\n", 0, 1950)
            if split_at == -1:
                split_at = 1950
            chunks.append(remaining[:split_at].strip())
            remaining = remaining[split_at:].strip()
        if remaining:
            chunks.append(remaining)

        first_msg = None
        for chunk in chunks:
            sent = await target_channel.send(chunk)
            if first_msg is None:
                first_msg = sent
        return True, f"Message delivered to <#{target_channel.id}> ([Jump to message]({first_msg.jump_url}))."
    except Exception as e:
        return False, f"Failed to send message: {e}"


class MessageComposerModal(discord.ui.Modal, title="Send Message via Cortex"):
    """Multi-line modal composer so officers/HCT can paste full changelogs with line breaks."""

    embed_title = discord.ui.TextInput(
        label="Optional Embed Title (leave blank for plain text)",
        placeholder="e.g. NEXUS PLATFORM UPDATE — STAFF BRIEFING",
        required=False,
        max_length=200,
    )
    body = discord.ui.TextInput(
        label="Message Content",
        style=discord.TextStyle.paragraph,
        placeholder="Paste your announcement or changelog here (full line breaks supported)...",
        required=True,
        max_length=4000,
    )

    def __init__(self, bot: commands.Bot, target_channel_id: Optional[str] = None, default_title: Optional[str] = None):
        super().__init__()
        self.bot = bot
        self.target_channel_id = target_channel_id
        if default_title:
            self.embed_title.default = default_title

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != DEVELOPER_DISCORD_ID:
            await interaction.response.send_message("This command is restricted to the platform developer.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        ok, status_msg = await _deliver_bot_message(
            bot=self.bot,
            interaction=interaction,
            target_channel_id=self.target_channel_id,
            body=self.body.value,
            embed_title=self.embed_title.value,
        )
        prefix = "Done: " if ok else "Error: "
        await interaction.followup.send(f"{prefix}{status_msg}", ephemeral=True)


async def _deliver_bot_message(
    bot: commands.Bot,
    interaction: discord.Interaction,
    target_channel_id: Optional[str],
    body: str,
    embed_title: Optional[str] = None,
) -> tuple[bool, str]:
    """Resolve channel, enforce guild boundary, and deliver a plain or embed message through Cortex."""
    clean_body = (body or "").replace("\\n", "\n").strip()
    if not clean_body:
        return False, "Message body cannot be empty."

    # Resolve target channel
    target_channel = None
    if target_channel_id:
        digits = re.sub(r"\D", "", str(target_channel_id))
        if not digits:
            return False, f"Invalid channel ID: `{target_channel_id}`."
        cid_int = int(digits)
        target_channel = bot.get_channel(cid_int)
        if target_channel is None:
            try:
                target_channel = await bot.fetch_channel(cid_int)
            except Exception as e:
                return False, f"Could not access channel `{cid_int}`: {e}"
    else:
        target_channel = interaction.channel

    if not target_channel or not hasattr(target_channel, "send"):
        return False, "Target channel is not a text-capable channel."

    # Security: non-developers may only send to channels inside the same Discord server
    target_guild = getattr(target_channel, "guild", None)
    if interaction.user.id != DEVELOPER_DISCORD_ID:
        if not target_guild or target_guild.id != interaction.guild_id:
            return False, "You can only send messages to channels within this Discord server."

    # Verify bot permissions in target channel
    if target_guild:
        bot_perms = target_channel.permissions_for(target_guild.me)
        if not bot_perms.send_messages:
            return False, f"Cortex lacks `Send Messages` permission in <#{target_channel.id}>."
        if embed_title and not bot_perms.embed_links:
            return False, f"Cortex lacks `Embed Links` permission in <#{target_channel.id}>."

    try:
        clean_title = (embed_title or "").strip()
        if clean_title:
            # Send as clean Nexus Electric Cyan embed (up to 4096 chars per embed)
            chunks = []
            remaining = clean_body
            while len(remaining) > 4000:
                split_at = remaining.rfind("\n", 0, 4000)
                if split_at == -1:
                    split_at = 4000
                chunks.append(remaining[:split_at].strip())
                remaining = remaining[split_at:].strip()
            if remaining:
                chunks.append(remaining)

            first_msg = None
            for idx, chunk in enumerate(chunks):
                embed = discord.Embed(
                    title=clean_title if idx == 0 else f"{clean_title} (cont.)",
                    description=chunk,
                    color=discord.Color.from_rgb(50, 197, 232),
                    timestamp=discord.utils.utcnow(),
                )
                embed.set_footer(text="Nexus Operations // Official Broadcast")
                sent = await target_channel.send(embed=embed)
                if first_msg is None:
                    first_msg = sent
            return True, f"Broadcast delivered to <#{target_channel.id}> ([Jump to message]({first_msg.jump_url}))."

        # Plain text message: auto-chunk cleanly on newlines if > 2000 chars
        chunks = []
        remaining = clean_body
        while len(remaining) > 1950:
            split_at = remaining.rfind("\n", 0, 1950)
            if split_at == -1:
                split_at = 1950
            chunks.append(remaining[:split_at].strip())
            remaining = remaining[split_at:].strip()
        if remaining:
            chunks.append(remaining)

        first_msg = None
        for chunk in chunks:
            sent = await target_channel.send(chunk)
            if first_msg is None:
                first_msg = sent
        return True, f"Message delivered to <#{target_channel.id}> ([Jump to message]({first_msg.jump_url}))."
    except Exception as e:
        return False, f"Failed to send message: {e}"


class MessageComposerModal(discord.ui.Modal, title="Send Message via Cortex"):
    """Multi-line modal composer so officers/HCT can paste full changelogs with line breaks."""

    embed_title = discord.ui.TextInput(
        label="Optional Embed Title (leave blank for plain text)",
        placeholder="e.g. NEXUS PLATFORM UPDATE — STAFF BRIEFING",
        required=False,
        max_length=200,
    )
    body = discord.ui.TextInput(
        label="Message Content",
        style=discord.TextStyle.paragraph,
        placeholder="Paste your announcement or changelog here (full line breaks supported)...",
        required=True,
        max_length=4000,
    )

    def __init__(self, bot: commands.Bot, target_channel_id: Optional[str] = None, default_title: Optional[str] = None):
        super().__init__()
        self.bot = bot
        self.target_channel_id = target_channel_id
        if default_title:
            self.embed_title.default = default_title

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        ok, status_msg = await _deliver_bot_message(
            bot=self.bot,
            interaction=interaction,
            target_channel_id=self.target_channel_id,
            body=self.body.value,
            embed_title=self.embed_title.value,
        )
        prefix = "Done: " if ok else "Error: "
        await interaction.followup.send(f"{prefix}{status_msg}", ephemeral=True)


class ConfirmActionView(discord.ui.View):
    """Interactive Confirm / Cancel button gate for destructive Discord operations."""

    def __init__(self, author_id: int, timeout: float = 30.0):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.confirmed: Optional[bool] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ Only the officer who initiated this action can confirm or cancel it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger, emoji="✅")
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = True
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = False
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="🚫 Action cancelled.", view=self)
        self.stop()


class ResponseHandler:
    """Abstracts the difference between Interaction and Message responses"""
    def __init__(self, context, is_interaction=True):
        self.context = context
        self.is_interaction = is_interaction

    async def send(self, content=None, embed=None, view=None, file=None):
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        if file is not None:
            kwargs["file"] = file

        if self.is_interaction:
            return await self.context.followup.send(**kwargs)
        return await self.context.channel.send(**kwargs)

    @property
    def user(self):
        return self.context.user if self.is_interaction else self.context.author

    @property
    def guild_id(self):
        if self.is_interaction:
            return str(self.context.guild_id or (self.context.guild.id if self.context.guild else ''))
        return str(self.context.guild.id if self.context.guild else '')

    @property
    def channel_id(self):
        if self.is_interaction:
            return str(self.context.channel_id or (self.context.channel.id if self.context.channel else ''))
        return str(self.context.channel.id if self.context.channel else '')

    @property
    def channel(self):
        return self.context.channel

    @property
    def guild(self):
        return self.context.guild


class PassthroughCapturingHandler:
    """
    Wraps a ResponseHandler for owner tool calls: delivers native Discord embeds/views
    while capturing a structured text summary so the Owner Agent sees what was posted.
    """
    def __init__(self, real_handler: ResponseHandler):
        self._real = real_handler
        self.captured: List[str] = []

    async def send(self, content=None, embed=None, view=None, file=None):
        parts = []
        if content:
            parts.append(str(content))
        if embed is not None:
            if getattr(embed, "title", None):
                parts.append(f"[Embed] {embed.title}")
            if getattr(embed, "description", None):
                parts.append(str(embed.description))
            for f in getattr(embed, "fields", []):
                parts.append(f"- {f.name}: {f.value}")
        if parts:
            self.captured.append("\n".join(parts))
        return await self._real.send(content=content, embed=embed, view=view, file=file)

    @property
    def context(self):
        return self._real.context

    @property
    def is_interaction(self):
        return self._real.is_interaction

    @property
    def user(self):
        return self._real.user

    @property
    def guild_id(self):
        return self._real.guild_id

    @property
    def channel_id(self):
        return self._real.channel_id

    @property
    def channel(self):
        return self._real.channel

    @property
    def guild(self):
        return self._real.guild


class TFSystemCog(commands.Cog):
    """Cog for TF System management commands"""
    
    def __init__(self, bot):
        self.bot = bot
        self.owner_agent = OwnerAgent(bot=bot, tf_cog=self)
    
    # Helper to check permissions synchronously for message events
    def check_permissions(self, user):
        if not hasattr(user, 'roles'):
            return False
        user_roles = [role.name for role in user.roles]
        return any(role in ALLOWED_ROLES for role in user_roles)

    def check_general_permissions(self, user):
        """Check if user has General role (ID: 729817672585314305 or name 'General')"""
        if not hasattr(user, 'roles'):
            return False
        return any(
            role.id == GENERAL_ROLE_ID or role.name.lower() == "general"
            for role in user.roles
        )

    async def check_action_permission(self, handler: ResponseHandler, action: str) -> bool:
        """Check caller authorization dynamically using their Discord server roles and sector rank permissions."""
        user = handler.user
        if getattr(user, 'id', None) == DEVELOPER_DISCORD_ID:
            return True
        guild = getattr(handler.context, 'guild', None)
        if guild and getattr(user, 'guild_permissions', None) and user.guild_permissions.administrator:
            return True
        if guild and guild.owner_id == user.id:
            return True

        user_roles = [role.name for role in getattr(user, 'roles', []) if role.name != '@everyone']
        guild_id = handler.guild_id

        if guild_id:
            try:
                res = await tf_api.check_permission(
                    discord_user_id=str(user.id),
                    action=action,
                    guild_id=guild_id,
                    roles=user_roles
                )
                if res.get('success'):
                    if res.get('allowed'):
                        return True
                    else:
                        reason = res.get('reason') or f"You do not have permission for '{action}' in this sector."
                        await handler.send(f"❌ {reason}")
                        return False
            except Exception as e:
                print(f"[TF Commands] Error checking dynamic permissions: {e}")

        # Fallback to local role names (e.g. if API is unreachable)
        if action == 'view_data':
            return True
        if action in ['promote', 'delete_activity', 'manage_ac'] and any(getattr(r, 'name', '').lower() in ['general', 'marshal', 'commander'] or getattr(r, 'id', 0) == GENERAL_ROLE_ID for r in getattr(user, 'roles', [])):
            return True
        if action == 'log_activity' and any(role in ALLOWED_ROLES for role in user_roles):
            return True

        await handler.send(f"❌ You do not have permission to perform this action in this sector.")
        return False

    async def _resolve_guild_access(self, guild_id) -> bool:
        """Verify guild access and bind tf_api tenant scope strictly to this async task."""
        # Reject Direct Messages to prevent cross-tenant/default-tenant bypass
        if not guild_id:
            return False
        guild_id_str = str(guild_id)
        if ALLOWED_GUILD_ID and guild_id_str == str(ALLOWED_GUILD_ID):
            tf_api.bind_guild(guild_id_str)
            return True
        try:
            grp_res = await tf_api.get_group_by_discord_id(guild_id_str)
            if grp_res.get('success'):
                tf_api.bind_guild(guild_id_str)
                return True
        except Exception as e:
            print(f"[TF Commands] Error resolving guild tenant for {guild_id_str}: {e}")
        return False

    async def _build_owner_tf_context_summary(self) -> str:
        """Fetch a compact list of live TF activities and ranks for the Owner Agent."""
        lines = []
        try:
            activities = await tf_api.get_activity_types()
            if activities:
                act_str = ", ".join(f"{a.get('name')} ({a.get('points')} pts)" for a in activities if a.get('name'))
                lines.append(f"Valid activity types: {act_str}")
        except Exception:
            pass
        try:
            ranks_res = await tf_api.get_ranks()
            if ranks_res and ranks_res.get("success"):
                rank_names = [r.get("rank_name") for r in ranks_res.get("ranks", []) if r.get("rank_name")]
                if rank_names:
                    lines.append(f"Valid ranks: {', '.join(rank_names)}")
        except Exception:
            pass
        return "\n".join(lines)

    async def _run_owner_request(self, handler: ResponseHandler, content: str, is_tf_guild: bool):
        """Route an authenticated owner request into the Owner Agent (separate owner API key)."""
        tf_summary = await self._build_owner_tf_context_summary() if is_tf_guild else ""
        await self.owner_agent.handle_message(
            handler=handler,
            user_message=content,
            is_tf_guild=is_tf_guild,
            tf_context_summary=tf_summary,
        )

    @commands.Cog.listener()
    async def on_message(self, message):
        # Ignore messages from self or other bots
        if message.author == self.bot.user or getattr(message.author, "bot", False):
            return

        owner_caller = is_owner_user(message.author.id)
        mentioned = self.bot.user.mentioned_in(message) and not message.mention_everyone

        # Direct Messages: Owner gets full conversational Owner Agent without needing a mention;
        # non-owners retain the exact existing DM block behavior.
        if not message.guild:
            if owner_caller:
                content = message.content.replace(f'<@{self.bot.user.id}>', '').replace(f'<@!{self.bot.user.id}>', '').strip()
                if not content:
                    return
                handler = ResponseHandler(message, is_interaction=False)
                try:
                    async with message.channel.typing():
                        await self._run_owner_request(handler, content, is_tf_guild=False)
                except Exception as e:
                    import traceback
                    print(f"Error in owner DM handler: {e}")
                    traceback.print_exc()
                return

            if mentioned:
                await message.channel.send("⚠️ Please run Nexus commands inside a registered Discord server.")
            return

        # Guild messages require an explicit @Cortex mention
        if not mentioned:
            return

        permissions = message.channel.permissions_for(message.guild.me)
        can_send = (
            permissions.send_messages_in_threads
            if isinstance(message.channel, discord.Thread)
            else permissions.send_messages
        )
        if not can_send:
            return

        # Clean content: remove mention (standard and nickname formats)
        content = message.content.replace(f'<@{self.bot.user.id}>', '').strip()
        content = content.replace(f'<@!{self.bot.user.id}>', '').strip()

        if owner_caller:
            # Owner can invoke Cortex in ANY server the bot belongs to.
            # If the server is a registered TF sector, bind tenant scope so TF actions are also available.
            is_tf_guild = await self._resolve_guild_access(message.guild.id)
            if not content:
                await message.channel.send("👋 Hello! How can I help you with the Taskforce System?")
                return

            handler = ResponseHandler(message, is_interaction=False)
            command_executed = False
            try:
                async with message.channel.typing():
                    command_executed = True
                    await self._run_owner_request(handler, content, is_tf_guild=is_tf_guild)
            except discord.Forbidden:
                print(f"Permission error: Cannot type/send messages in channel {message.channel.id}")
            except Exception as e:
                if not command_executed:
                    try:
                        await self._run_owner_request(handler, content, is_tf_guild=is_tf_guild)
                    except Exception as inner_e:
                        import traceback
                        print(f"Error in owner on_message handler (without typing): {inner_e}")
                        traceback.print_exc()
                else:
                    import traceback
                    print(f"Error in owner on_message handler: {e}")
                    traceback.print_exc()
            return

        # Standard non-owner path: require registered sector guild and TF-only parser
        if not await self._resolve_guild_access(message.guild.id):
            return

        if not content:
            await message.channel.send("👋 Hello! How can I help you with the Taskforce System?")
            return

        # Show typing indicator (with fallback if typing fails)
        handler = ResponseHandler(message, is_interaction=False)
        command_executed = False
        try:
            async with message.channel.typing():
                command_executed = True
                await self.process_command(handler, content)
        except discord.Forbidden:
            print(f"Permission error: Cannot type/send messages in channel {message.channel.id} ({message.channel.name if hasattr(message.channel, 'name') else 'DM'})")
        except Exception as e:
            if not command_executed:
                print(f"Typing indicator failed ({e}). Attempting to run command without typing...")
                try:
                    await self.process_command(handler, content)
                except Exception as inner_e:
                    import traceback
                    print(f"Error in on_message handler (without typing): {inner_e}")
                    traceback.print_exc()
            else:
                import traceback
                print(f"Error in on_message handler: {e}")
                traceback.print_exc()

    async def _resolve_member(self, handler: ResponseHandler, member_name: Optional[str] = None, allow_self: bool = True):
        """
        Resolve a member dict from:
        1. Explicit Discord mention (<@123456> / <@!123456>) via /members/by-discord-id or guild nickname
        2. Self query (None, '', 'me', 'my', 'self', 'myself') via linked Discord ID -> nickname/username fallback
        3. Standard username search via tf_api.find_member_by_name
        Returns (member_dict_or_None, error_message_or_None, tip_note_or_None)
        """
        raw = (member_name or "").strip()
        is_self = (not raw) or (raw.lower() in ("me", "my", "self", "myself", "i"))

        # A. Discord mention resolution (<@12345> or <@!12345>)
        mention_match = re.fullmatch(r"<@!?(\d+)>", raw)
        if mention_match:
            mentioned_id = mention_match.group(1)
            res = await tf_api.get_member_by_discord_id(mentioned_id, guild_id=handler.guild_id)
            if res.get("success") and res.get("member"):
                return res["member"], None, None
            # Fallback to guild member nickname/username if available
            guild = handler.guild
            if guild:
                g_mem = guild.get_member(int(mentioned_id))
                if g_mem:
                    for cand in [re.sub(r"^\[[^\]]+\]\s*", "", g_mem.display_name or "").strip(), g_mem.name]:
                        if cand:
                            found = await tf_api.find_member_by_name(cand)
                            if found:
                                return found, None, None
            return None, f"❌ Could not resolve <@{mentioned_id}> on this sector roster. Have them run `/link <roblox_username>`.", None

        # B. Self-query resolution
        if is_self:
            if not allow_self:
                return None, "❌ Please specify an operative username.", None
            res = await tf_api.get_member_by_discord_id(str(handler.user.id), guild_id=handler.guild_id)
            if res.get("success") and res.get("member"):
                return res["member"], None, None

            # Fallback: try stripping [Rank] prefix from server nickname, then Discord username
            candidates = []
            disp = getattr(handler.user, "display_name", "") or ""
            stripped_disp = re.sub(r"^\[[^\]]+\]\s*", "", disp).strip()
            if stripped_disp:
                candidates.append(stripped_disp)
            if getattr(handler.user, "name", None):
                candidates.append(handler.user.name)

            for cand in candidates:
                search_res = await tf_api.search_member(cand)
                if search_res.get("success"):
                    exact = [
                        m for m in search_res.get("matches", [])
                        if (m.get("roblox_username") or "").lower() == cand.lower()
                        or (m.get("discord_username") or "").lower() == cand.lower()
                    ]
                    if len(exact) == 1:
                        tip = f"💡 *Matched via nickname `{cand}` — run `/link {exact[0].get('roblox_username') or exact[0].get('discord_username')}` to save permanently.*"
                        return exact[0], None, tip

            return (
                None,
                "❌ Your Discord account isn't linked to a sector operative yet. Run `/link <your_roblox_username>` to enable self-queries like `/points` and \"how many points do I have\"!",
                None,
            )

        # C. Standard username lookup
        member = await tf_api.find_member_by_name(raw)
        if not member:
            return None, f"❌ Could not find operative **{raw}** on this sector roster.", None
        return member, None, None

    async def _activity_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        """Autocomplete active sector activity types dynamically for /log and /bulk_log."""
        try:
            guild_id_str = str(interaction.guild_id) if interaction.guild_id else None
            if not guild_id_str:
                return []
            acts = await tf_api.get_activity_types(guild_id=guild_id_str)
            q = (current or "").lower()
            choices = []
            for a in acts:
                name = a.get("name", "")
                if q in name.lower():
                    pts = a.get("points", 0)
                    pts_str = f"{int(pts)}" if pts == int(pts) else f"{pts}"
                    choices.append(app_commands.Choice(name=f"{name} ({pts_str} pts)", value=name))
                if len(choices) >= 25:
                    break
            return choices
        except Exception:
            return []

    @app_commands.command(name="link", description="Link your Discord ID permanently to your operative record in the database")
    @app_commands.describe(roblox_username="Your Roblox username or Roblox User ID in this sector")
    async def slash_link(self, interaction: discord.Interaction, roblox_username: str):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        res = await tf_api.link_discord_account(
            discord_id=str(interaction.user.id),
            roblox_username=roblox_username,
            guild_id=str(interaction.guild_id),
        )
        if res.get("success") and res.get("member"):
            m = res["member"]
            rid_part = f" · Roblox ID `{m.get('roblox_id')}`" if m.get("roblox_id") else ""
            await interaction.followup.send(
                f"✅ Linked your Discord ID permanently to **{m.get('roblox_username') or m.get('discord_username')}** "
                f"(`{m.get('current_rank')}` · DB Record `#{m.get('id')}`{rid_part}).\n"
                f"Even if you change your Roblox username, your link stays intact! You can now omit your username on `/points`, `/log`, `/whoami`, and `@Cortex` commands.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(f"❌ {res.get('message', 'Could not link account.')}", ephemeral=True)

    @app_commands.command(name="unlink", description="Unlink your Discord account from this sector")
    async def slash_unlink(self, interaction: discord.Interaction):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        res = await tf_api.unlink_discord_account(str(interaction.user.id), guild_id=str(interaction.guild_id))
        if res.get("success"):
            await interaction.followup.send("✅ Your Discord account has been unlinked from this sector.", ephemeral=True)
        else:
            await interaction.followup.send(f"ℹ️ {res.get('message', 'Account is not linked.')}", ephemeral=True)

    @app_commands.command(name="whoami", description="View your linked operative profile, rank, and earned titles")
    async def slash_whoami(self, interaction: discord.Interaction):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        await self._handle_get_member_info(handler, {"member_name": None})

    @app_commands.command(name="points", description="Check AC points and quota progress (defaults to yourself)")
    @app_commands.describe(member="Optional operative username or @mention (leave blank for your own points)")
    async def slash_points(self, interaction: discord.Interaction, member: Optional[str] = None):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'view_data'):
            return
        await self._handle_check_points(handler, {"member_name": member})

    @app_commands.command(name="log", description="Log an operational activity (defaults to yourself if member is omitted)")
    @app_commands.describe(
        activity="Activity type configured for this sector",
        member="Optional operative username or @mention (leave blank to log for yourself)",
        quantity="Number of entries to log (default 1)",
        notes="Optional notes or citation",
    )
    @app_commands.autocomplete(activity=_activity_autocomplete)
    async def slash_log(
        self,
        interaction: discord.Interaction,
        activity: str,
        member: Optional[str] = None,
        quantity: int = 1,
        notes: Optional[str] = None,
    ):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'log_activity'):
            return
        await self._handle_log_activity(handler, {
            "member_name": member,
            "activity_type": activity,
            "quantity": quantity,
            "description": notes,
        })

    @app_commands.command(name="bulk_log", description="Log an activity for multiple operatives at once (comma or space separated)")
    @app_commands.describe(
        activity="Activity type configured for this sector",
        members="Comma- or space-separated usernames or @mentions (e.g. Alice, Bob, Charlie)",
        quantity="Entries per operative (default 1)",
        notes="Optional event notes",
    )
    @app_commands.autocomplete(activity=_activity_autocomplete)
    async def slash_bulk_log(
        self,
        interaction: discord.Interaction,
        activity: str,
        members: str,
        quantity: int = 1,
        notes: Optional[str] = None,
    ):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'log_activity'):
            return
        raw_names = [tok.strip() for tok in re.split(r"[,\n;]+|\s+", members) if tok.strip()]
        await self._handle_multi_member_bulk_log(handler, raw_names, activity, quantity=quantity, description=notes)

    @app_commands.command(name="cycle", description="View the active AC cycle compliance summary and top 5 leaders")
    async def slash_cycle(self, interaction: discord.Interaction):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'view_data'):
            return
        await self._handle_cycle_summary(handler)

    @app_commands.command(name="ia", description="Toggle Inactivity Notice (IA) protection (defaults to yourself if member is omitted)")
    @app_commands.describe(member="Optional operative username or @mention (leave blank for yourself)", reason="Optional IA reason")
    async def slash_ia(self, interaction: discord.Interaction, member: Optional[str] = None, reason: Optional[str] = None):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'manage_ac'):
            return
        mem, err, _ = await self._resolve_member(handler, member, allow_self=True)
        if err:
            await handler.send(err)
            return
        res = await tf_api.toggle_ia(
            member_id=mem["id"],
            reason=reason or f"IA toggled via Discord by {handler.user.name}",
            approved_by=handler.user.name,
            discord_user_id=str(handler.user.id),
            guild_id=handler.guild_id,
        )
        if res.get("success"):
            state = "🛡️ **IA Protection ENABLED**" if res.get("is_ia") else "🔓 **IA Protection REMOVED**"
            await handler.send(f"{state} for **{mem.get('discord_username') or mem.get('roblox_username')}**.")
        else:
            await handler.send(f"❌ {res.get('message', 'Failed to toggle IA status.')}")

    @app_commands.command(name="exempt", description="Toggle AC Exemption (defaults to yourself if member is omitted)")
    @app_commands.describe(member="Optional operative username or @mention (leave blank for yourself)", reason="Optional exemption reason")
    async def slash_exempt(self, interaction: discord.Interaction, member: Optional[str] = None, reason: Optional[str] = None):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message("❌ This bot is restricted to configured sector servers.", ephemeral=True)
            return
        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'manage_ac'):
            return
        mem, err, _ = await self._resolve_member(handler, member, allow_self=True)
        if err:
            await handler.send(err)
            return
        res = await tf_api.toggle_exempt(
            member_id=mem["id"],
            reason=reason or f"Exemption toggled via Discord by {handler.user.name}",
            approved_by=handler.user.name,
            discord_user_id=str(handler.user.id),
            guild_id=handler.guild_id,
        )
        if res.get("success"):
            state = "⭐ **AC Exemption ENABLED**" if res.get("is_exempt") else "🔓 **AC Exemption REMOVED**"
            await handler.send(f"{state} for **{mem.get('discord_username') or mem.get('roblox_username')}**.")
        else:
            await handler.send(f"❌ {res.get('message', 'Failed to toggle exemption.')}")

    @app_commands.command(name="tf", description="Natural language sector management command")
    async def tf_command(self, interaction: discord.Interaction, command: str):
        if is_owner_user(interaction.user.id):
            is_tf_guild = await self._resolve_guild_access(interaction.guild_id) if interaction.guild_id else False
            await interaction.response.defer()
            handler = ResponseHandler(interaction, is_interaction=True)
            await self._run_owner_request(handler, command, is_tf_guild=is_tf_guild)
            return

        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message(
                "❌ This bot is restricted to configured sector servers.",
                ephemeral=True
            )
            return

        await interaction.response.defer()  # Processing may take a moment
        handler = ResponseHandler(interaction, is_interaction=True)
        await self.process_command(handler, command)

    @app_commands.command(name="activities", description="Consult active sector activities and point values")
    async def slash_activities(self, interaction: discord.Interaction):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message(
                "❌ This bot is restricted to configured sector servers.",
                ephemeral=True
            )
            return

        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'view_data'):
            return
        await self._handle_list_activities(handler)

    @app_commands.command(name="quotas", description="Consult sector rank quota requirements")
    async def slash_quotas(self, interaction: discord.Interaction):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message(
                "❌ This bot is restricted to configured sector servers.",
                ephemeral=True
            )
            return

        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'view_data'):
            return
        await self._handle_list_quotas(handler)

    @app_commands.command(name="titles", description="View monthly & cycle title accolade standings")
    @app_commands.describe(month="Optional calendar month in YYYY-MM format (defaults to current month)")
    async def slash_titles(self, interaction: discord.Interaction, month: Optional[str] = None):
        if not await self._resolve_guild_access(interaction.guild_id):
            await interaction.response.send_message(
                "❌ This bot is restricted to configured sector servers.",
                ephemeral=True
            )
            return

        await interaction.response.defer()
        handler = ResponseHandler(interaction, is_interaction=True)
        if not await self.check_action_permission(handler, 'view_data'):
            return
        await self._handle_list_titles(handler, month=month)

    @app_commands.command(name="message", description="Send a message or changelog through Cortex to a target channel (Developer only)")
    @is_developer()
    @app_commands.describe(
        message="Message text (leave blank to open a multi-line composer modal for pasting changelogs)",
        channel_id="Target channel ID or #channel mention (leave blank for current channel)",
        embed_title="Optional title to format the message as a Nexus embed (up to 4096 chars)",
    )
    async def slash_message(
        self,
        interaction: discord.Interaction,
        message: Optional[str] = None,
        channel_id: Optional[str] = None,
        embed_title: Optional[str] = None,
    ):
        if interaction.user.id != DEVELOPER_DISCORD_ID:
            await interaction.response.send_message("This command is restricted to the platform developer.", ephemeral=True)
            return

        # If message text is omitted, open the multi-line Modal composer (ideal for changelogs)
        if not message:
            modal = MessageComposerModal(
                bot=self.bot,
                target_channel_id=channel_id,
                default_title=embed_title,
            )
            await interaction.response.send_modal(modal)
            return

        await interaction.response.defer(ephemeral=True)
        ok, status_msg = await _deliver_bot_message(
            bot=self.bot,
            interaction=interaction,
            target_channel_id=channel_id,
            body=message,
            embed_title=embed_title,
        )
        prefix = "Done: " if ok else "Error: "
        await interaction.followup.send(f"{prefix}{status_msg}", ephemeral=True)

    @app_commands.command(name="message", description="Send a message or changelog through Cortex to a target channel (Developer only)")
    @is_developer()
    @app_commands.describe(
        message="Message text (leave blank to open a multi-line composer modal for pasting changelogs)",
        channel_id="Target channel ID or #channel mention (leave blank for current channel)",
        embed_title="Optional title to format the message as a Nexus embed (up to 4096 chars)",
    )
    async def slash_message(
        self,
        interaction: discord.Interaction,
        message: Optional[str] = None,
        channel_id: Optional[str] = None,
        embed_title: Optional[str] = None,
    ):
        if interaction.user.id != DEVELOPER_DISCORD_ID:
            await interaction.response.send_message("This command is restricted to the platform developer.", ephemeral=True)
            return

        # If message text is omitted, open the multi-line Modal composer (ideal for changelogs)
        if not message:
            modal = MessageComposerModal(
                bot=self.bot,
                target_channel_id=channel_id,
                default_title=embed_title,
            )
            await interaction.response.send_modal(modal)
            return

        await interaction.response.defer(ephemeral=True)
        ok, status_msg = await _deliver_bot_message(
            bot=self.bot,
            interaction=interaction,
            target_channel_id=channel_id,
            body=message,
            embed_title=embed_title,
        )
        prefix = "Done: " if ok else "Error: "
        await interaction.followup.send(f"{prefix}{status_msg}", ephemeral=True)

    @app_commands.command(name="tenant", description="Verify the Nexus sector/tenant identified for this Discord server")
    @is_developer()
    async def slash_tenant(self, interaction: discord.Interaction):
        """Slash command to verify the active multi-tenant sector mapped to this Discord server (visible to channel)."""
        await interaction.response.defer(ephemeral=False)
        handler = ResponseHandler(interaction, is_interaction=True)
        await self._handle_check_tenant(handler)

    @app_commands.command(name="sector", description="Verify the Nexus sector/tenant identified for this Discord server")
    @is_developer()
    async def slash_sector(self, interaction: discord.Interaction):
        """Alias for /tenant command (visible to channel)."""
        await interaction.response.defer(ephemeral=False)
        handler = ResponseHandler(interaction, is_interaction=True)
        await self._handle_check_tenant(handler)

    async def _handle_check_tenant(self, handler: ResponseHandler):
        """Build and send a diagnostic embed showing the identified tenant/sector for the guild."""
        if getattr(handler.user, 'id', None) != DEVELOPER_DISCORD_ID:
            await handler.send("❌ This diagnostic command is restricted to the platform developer.")
            return

        guild = getattr(handler.context, 'guild', None)
        guild_id_str = handler.guild_id
        guild_name = guild.name if guild else "Direct Message / Unknown"

        try:
            grp_res = await tf_api.get_group_by_discord_id(guild_id_str)
            status_res = await tf_api.get_status(guild_id=guild_id_str)
        except Exception as e:
            await handler.send(f"❌ Failed to query Nexus API: {e}")
            return

        if grp_res.get('success') and grp_res.get('group'):
            group = grp_res.get('group')
            group_id = group.get('id')
            group_name = group.get('name')
            roblox_group_id = group.get('roblox_group_id') or 'Not Configured'
            discord_group_id = group.get('discord_group_id') or 'Not Configured'
            description = group.get('description') or 'No description provided.'
            member_count = status_res.get('total_members', 'N/A')
            db_status = status_res.get('database', 'unknown')
            roblox_sync = status_res.get('roblox_sync', 'unknown')

            embed = discord.Embed(
                title=f"🛡️ Nexus Sector Identified: {group_name}",
                description=f"This Discord server is officially registered and routed to **Sector {group_id}**.",
                color=discord.Color.from_rgb(50, 197, 232),
                timestamp=discord.utils.utcnow()
            )
            embed.add_field(name="🏛️ Sector Name", value=f"**{group_name}**", inline=True)
            embed.add_field(name="🆔 System Tenant ID", value=f"`{group_id}`", inline=True)
            embed.add_field(name="👥 Active Personnel", value=f"`{member_count}` registered", inline=True)
            embed.add_field(name="🟥 Roblox Group ID", value=f"`{roblox_group_id}`", inline=True)
            embed.add_field(name="💬 Discord Server ID", value=f"`{discord_group_id}`", inline=True)
            embed.add_field(name="⚡ API Database", value=f"`{db_status.upper()}`", inline=True)
            embed.add_field(name="🔄 Roblox Sync", value=f"`{roblox_sync.upper()}`", inline=True)

            webhook_chan = group.get('webhook_channel_id')
            activity_chan = group.get('activity_channel_id')
            ranks_chan = group.get('ranks_channel_id')
            embed.add_field(name="📢 Notifications", value=f"<#{webhook_chan}>" if webhook_chan else "`Not Configured`", inline=True)
            embed.add_field(name="📊 Activity Channel", value=f"<#{activity_chan}>" if activity_chan else "`All Permitted Channels`", inline=True)
            embed.add_field(name="📋 Ranks Channel", value=f"<#{ranks_chan}>" if ranks_chan else "`All Permitted Channels`", inline=True)

            embed.add_field(name="📝 Description", value=description, inline=False)
            embed.set_footer(text=f"Nexus Multi-Tenant System • Guild: {guild_name} ({guild_id_str})")
            await handler.send(embed=embed)
        else:
            is_legacy_default = (ALLOWED_GUILD_ID and str(ALLOWED_GUILD_ID) == guild_id_str)
            if is_legacy_default:
                embed = discord.Embed(
                    title="🛡️ Nexus Default Tenant (Fallback)",
                    description=f"This server matches the default `ALLOWED_GUILD_ID` and is mapped to **Tenant 1 (Taskforce)**.",
                    color=discord.Color.from_rgb(56, 189, 248),
                    timestamp=discord.utils.utcnow()
                )
                embed.add_field(name="🏛️ Sector Name", value="**Taskforce (Default)**", inline=True)
                embed.add_field(name="🆔 System Tenant ID", value="`1`", inline=True)
                embed.add_field(name="💬 Discord Server ID", value=f"`{guild_id_str}`", inline=True)
                embed.set_footer(text=f"Nexus System • Guild: {guild_name}")
                await handler.send(embed=embed)
            else:
                embed = discord.Embed(
                    title="⚠️ Unregistered Discord Server",
                    description=f"No sector in the Nexus database is configured for Discord Server ID: `{guild_id_str}`.",
                    color=discord.Color.from_rgb(239, 68, 68),
                    timestamp=discord.utils.utcnow()
                )
                embed.add_field(name="💬 Current Server", value=f"**{guild_name}** (`{guild_id_str}`)", inline=False)
                embed.add_field(
                    name="🔧 How to Link this Server",
                    value=(
                        "1. Open the **Nexus Web Portal**.\n"
                        "2. Go to **Sector Settings** (`/group/settings`).\n"
                        f"3. In the **Discord Server ID** field, enter `{guild_id_str}` and save.\n"
                        "4. Run `/tenant` again to confirm identification."
                    ),
                    inline=False
                )
                embed.set_footer(text="Nexus Multi-Tenant System • Unmapped Guild")
                await handler.send(embed=embed)

    async def _dispatch_tf_action(self, handler: ResponseHandler, action: str, params: dict) -> bool:
        """Dispatch a validated TF System action to its handler. Returns True if recognized."""
        if action == 'change_rank':
            await self._handle_change_rank(handler, params)
        elif action == 'get_member_info':
            await self._handle_get_member_info(handler, params)
        elif action == 'list_members':
            await self._handle_list_members(handler, params)
        elif action == 'add_member':
            await self._handle_add_member(handler, params)
        elif action == 'remove_member':
            await self._handle_remove_member(handler, params)
        elif action == 'log_activity':
            await self._handle_log_activity(handler, params)
        elif action == 'bulk_log_activity':
            await self._handle_bulk_log_activity(handler, params)
        elif action == 'remove_activity':
            await self._handle_remove_activity(handler, params)
        elif action == 'bulk_remove_activity':
            await self._handle_bulk_remove_activity(handler, params)
        elif action == 'count_activities':
            await self._handle_count_activities(handler, params)
        elif action == 'check_points':
            await self._handle_check_points(handler, params)
        elif action == 'list_activities':
            await self._handle_list_activities(handler)
        elif action == 'list_quotas':
            await self._handle_list_quotas(handler)
        elif action in ['list_titles', 'titles', 'title_standings']:
            await self._handle_list_titles(handler, month=params.get('month'))
        elif action in ['cycle_summary', 'cycle']:
            await self._handle_cycle_summary(handler)
        elif action in ['check_tenant', 'tenant', 'sector']:
            await self._handle_check_tenant(handler)
        else:
            return False
        return True

    async def execute_tf_action_for_owner(self, handler: ResponseHandler, action: str, params: dict) -> dict:
        """
        Bridge used by the Owner Agent's `execute_tf_system_action` tool.
        Posts native Nexus embeds/views to Discord while returning captured outputs to Gemini.
        """
        if not is_owner_user(getattr(handler.user, 'id', None)):
            return {"success": False, "error": "Unauthorized."}

        capturing = PassthroughCapturingHandler(handler)
        ok = await self._dispatch_tf_action(capturing, action, params or {})
        if not ok:
            return {"success": False, "error": f"Unknown TF action: `{action}`"}
        return {
            "success": True,
            "action": action,
            "already_posted_to_discord": len(capturing.captured) > 0,
            "outputs": capturing.captured,
        }

    async def process_command(self, handler: ResponseHandler, command_text: str):
        """Unified command processing logic for standard (non-owner) TF requests."""
        try:
            # Parse intent using Gemini (public API key, TF-only schema)
            intent = await parse_intent_with_gemini(command_text)
            
            if intent.get('action') == 'parser_error':
                await handler.send(f"⚠️ {intent.get('reason', 'The command parser is temporarily unavailable.')}")
                return

            if intent.get('action') == 'unknown':
                # Just return a simple error message instead of chatting (silent capability boundary)
                await handler.send("❌ I didn't understand that command. Try rephrasing your request, or use `/points`, `/log`, `/bulk_log`, `/titles`, or `/cycle`.")
                return
            
            # Execute based on action using dynamic sector rank permissions
            action_perm_map = {
                'change_rank': 'promote',
                'add_member': 'promote',
                'remove_member': 'promote',
                'log_activity': 'log_activity',
                'bulk_log_activity': 'log_activity',
                'remove_activity': 'delete_activity',
                'bulk_remove_activity': 'delete_activity',
                'get_member_info': 'view_data',
                'list_members': 'view_data',
                'count_activities': 'view_data',
                'check_points': 'view_data',
                'list_activities': 'view_data',
                'list_quotas': 'view_data',
                'list_titles': 'view_data',
                'cycle_summary': 'view_data',
            }

            required_perm = action_perm_map.get(intent['action'])
            if required_perm:
                if not await self.check_action_permission(handler, required_perm):
                    return

            # Channel restriction check (optional per tenant)
            guild_id_str = handler.guild_id
            channel_id_str = handler.channel_id
            if guild_id_str and channel_id_str:
                try:
                    grp_res = await tf_api.get_group_by_discord_id(guild_id_str)
                    if grp_res.get('success') and grp_res.get('group'):
                        grp_data = grp_res['group']
                        ranks_chan = grp_data.get('ranks_channel_id')
                        act_chan = grp_data.get('activity_channel_id')

                        if intent['action'] in ['change_rank'] and ranks_chan:
                            if str(channel_id_str).strip() != str(ranks_chan).strip():
                                await handler.send(f"⚠️ Rank changes for this sector are restricted to <#{ranks_chan}>.")
                                return

                        if intent['action'] in ['log_activity', 'bulk_log_activity', 'remove_activity', 'bulk_remove_activity'] and act_chan:
                            if str(channel_id_str).strip() != str(act_chan).strip():
                                await handler.send(f"⚠️ Quota & activity logging for this sector is restricted to <#{act_chan}>.")
                                return
                except Exception as e:
                    print(f"[TF Commands] Channel restriction check note: {e}")

            dispatched = await self._dispatch_tf_action(handler, intent['action'], intent.get('parameters', {}))
            if not dispatched:
                # Should not happen if unknown is handled
                await handler.send("❌ Unknown action returned from parser.")
        
        except Exception as e:
            print(f"Error executing TF command: {e}")
            try:
                await handler.send(
                    f"❌ An error occurred: {str(e)}"
                )
            except Exception as send_error:
                print(f"Could not send error response: {send_error}")


    
    async def _handle_change_rank(self, handler: ResponseHandler, params: dict):
        """Handle rank change requests (supports self via /link, @mentions, and usernames)."""
        member_name = params.get('member_name')
        new_rank = params.get('new_rank')

        if not new_rank:
            await handler.send("❌ I need a target rank to promote/demote to.")
            return

        target_member, err, _ = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return

        # Call API directly by immutable DB member_id
        result = await tf_api.change_member_rank(
            member_id=target_member['id'],
            new_rank=new_rank,
            reason=f"Promoted via Discord by {handler.user.name}",
            discord_user_id=str(handler.user.id)
        )
        
        if result.get('success'):
            member = result['member']
            if result.get('unchanged'):
                current_rank = member.get('current_rank') or new_rank
                await handler.send(
                    f"ℹ️ **{member['discord_username']}** already holds the rank **{current_rank}**."
                )
                return

            roblox_sync = result.get('roblox_sync', {})
            old_rank = member.get('old_rank') or member.get('current_rank') or 'Unknown'
            updated_rank = member.get('new_rank') or member.get('current_rank') or new_rank

            embed = discord.Embed(
                title="✅ Rank Updated",
                description=f"Successfully updated **{member['discord_username']}**'s rank",
                color=discord.Color.green()
            )
            embed.add_field(name="Old Rank", value=old_rank, inline=True)
            embed.add_field(name="New Rank", value=updated_rank, inline=True)
            embed.add_field(name="Roblox Sync", 
                          value="✅ Success" if roblox_sync.get('success') else "❌ Failed",
                          inline=False)
            embed.set_footer(text=f"Changed by {handler.user.name}")
            
            await handler.send(embed=embed)
        else:
            await handler.send(
                f"❌ Failed to change rank: {result.get('message', 'Unknown error')}"
            )
    
    async def _handle_get_member_info(self, handler: ResponseHandler, params: dict):
        """Handle member info requests (supports self-queries via /link and @mentions)."""
        member_name = params.get('member_name')
        member, err, tip = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return

        # Get detailed info
        detailed_info = await tf_api.get_member(member['id'])

        if detailed_info.get('success'):
            member_data = detailed_info['member']

            embed = discord.Embed(
                title=f"📊 Operative Profile: {member_data['discord_username']}",
                color=discord.Color.from_rgb(50, 197, 232),
            )
            embed.add_field(name="Discord", value=member_data['discord_username'], inline=True)
            embed.add_field(name="Roblox", value=member_data.get('roblox_username') or 'Not set', inline=True)
            embed.add_field(name="Current Rank", value=member_data['current_rank'], inline=True)
            embed.add_field(
                name="Join Date",
                value=member_data.get('join_date', 'Unknown')[:10] if member_data.get('join_date') else 'Unknown',
                inline=True,
            )
            embed.add_field(
                name="Discord Link",
                value=f"<@{member_data['discord_id']}>" if member_data.get('discord_id') else "Unlinked (`/link`)",
                inline=True,
            )

            earned_titles = member_data.get('earned_titles') or []
            if earned_titles:
                titles_str = ", ".join(f"**@{t['title_name']}** ({t['month_key']})" for t in earned_titles[:6])
                embed.add_field(name="🏆 Earned Title Accolades", value=titles_str, inline=False)

            if member_data.get('recent_activities'):
                activities_text = "\n".join([
                    f"• {a['type']} ({a['points']} pts) - {a['date'][:10] if a.get('date') else 'N/A'}"
                    for a in member_data['recent_activities'][:5]
                ])
                embed.add_field(name="Recent Activities", value=activities_text or "None", inline=False)

            await handler.send(content=tip, embed=embed)
        else:
            await handler.send(
                f"❌ Failed to get member info: {detailed_info.get('message')}"
            )
    
    async def _handle_list_members(self, handler: ResponseHandler, params: dict):
        """Handle list members requests"""
        rank_filter = params.get('rank')
        
        # Get members
        result = await tf_api.get_members(rank=rank_filter)
        
        if result.get('success'):
            members = result['members']
            
            if not members:
                await handler.send(
                    f"No members found" + (f" with rank **{rank_filter}**" if rank_filter else "")
                )
                return
            
            # Create embeds (Discord has limits, so paginate if needed)
            embed = discord.Embed(
                title=f"📋 Members" + (f" - Rank: {rank_filter}" if rank_filter else ""),
                description=f"Total: {len(members)} members",
                color=discord.Color.blue()
            )
            
            # Group by rank
            members_by_rank = {}
            for member in members:
                rank = member['current_rank']
                if rank not in members_by_rank:
                    members_by_rank[rank] = []
                members_by_rank[rank].append(member['discord_username'])
            
            # Add fields for each rank
            for rank, member_list in sorted(members_by_rank.items()):
                members_text = ", ".join(member_list[:10])  # Limit to avoid overflow
                if len(member_list) > 10:
                    members_text += f" ... +{len(member_list) - 10} more"
                embed.add_field(name=f"{rank} ({len(member_list)})", value=members_text, inline=False)
            
            await handler.send(embed=embed)
        else:
            await handler.send(
                f"❌ Failed to get members: {result.get('message')}"
            )
    
    async def _handle_add_member(self, handler: ResponseHandler, params: dict):
        """Handle add member requests"""
        discord_username = params.get('discord_username') or params.get('member_name')
        roblox_username = params.get('roblox_username') or params.get('member_name')
        rank = params.get('rank') or params.get('new_rank') or 'Aspirant'
        
        if not discord_username:
            await handler.send("❌ I need a Discord username.")
            return
        
        # Add member
        result = await tf_api.add_member(
            discord_username=discord_username,
            roblox_username=roblox_username,
            current_rank=rank,
            discord_user_id=str(handler.user.id)
        )
        
        if result.get('success'):
            member = result['member']
            
            embed = discord.Embed(
                title="✅ Member Added",
                description=f"Successfully added **{member['discord_username']}**",
                color=discord.Color.green()
            )
            embed.add_field(name="Discord", value=member['discord_username'], inline=True)
            embed.add_field(name="Roblox", value=member.get('roblox_username') or 'Not set', inline=True)
            embed.add_field(name="Rank", value=member['current_rank'], inline=True)
            embed.set_footer(text=f"Added by {handler.user.name}")
            
            await handler.send(embed=embed)
        else:
            await handler.send(
                f"❌ Failed to add member: {result.get('message')}"
            )
    
    async def _handle_remove_member(self, handler: ResponseHandler, params: dict):
        """Handle remove member requests with interactive Confirm/Cancel safety gate."""
        member_name = params.get('member_name')
        member, err, _ = await self._resolve_member(handler, member_name, allow_self=False)
        if err:
            await handler.send(err)
            return

        display = member.get('discord_username') or member.get('roblox_username') or member_name
        view = ConfirmActionView(author_id=handler.user.id, timeout=30.0)
        await handler.send(
            f"⚠️ Confirm removal of **{display}** (`{member.get('current_rank', 'Unknown')}`) from the active sector roster?",
            view=view,
        )
        await view.wait()
        if not view.confirmed:
            if view.confirmed is None:
                await handler.send("⏱️ Confirmation timed out. No changes were made.")
            return

        result = await tf_api.remove_member(
            member_id=member['id'],
            discord_user_id=str(handler.user.id)
        )

        if result.get('success'):
            await handler.send(f"✅ Successfully removed **{display}** from the sector roster.")
        else:
            await handler.send(f"❌ Failed to remove member: {result.get('message')}")

    async def _handle_log_activity(self, handler: ResponseHandler, params: dict):
        """Handle single activity log requests (supports self via /link and @mentions)."""
        member_name = params.get('member_name')
        activity_type = params.get('activity_type')
        description = params.get('description')
        quantity = int(params.get('quantity') or 1)

        if not activity_type:
            await handler.send("❌ I need an activity type to log.")
            return

        if quantity > 200:
            await handler.send(
                f"❌ You can't log more than **200 entries at once** (you requested {quantity}). "
                f"Please split them into smaller batches."
            )
            return
        member, err, _ = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return
        display_name = member.get('discord_username') or member.get('roblox_username') or member_name or 'Operative'
        
        # Log activity
        try:
            result = await tf_api.log_activity(
                member_id=member['id'],
                activity_type=activity_type,
                description=description or f"{activity_type} logged via Discord",
                discord_user_id=str(handler.user.id),
                quantity=quantity,
            )
            
            if result.get('success'):
                activity = result.get('activity', {})
                points = activity.get('points', 0)
                # Format points (remove .0 if integer)
                points_str = f"{int(points)}" if isinstance(points, (int, float)) and points == int(points) else f"{points}"
                
                # Get quota progress information
                quota_progress = result.get('quota_progress', {})
                total_points = quota_progress.get('total_points', 0)
                quota = quota_progress.get('quota', 0)
                
                total_str = f"{int(total_points)}" if isinstance(total_points, (int, float)) and total_points == int(total_points) else f"{total_points}"
                quota_str = f"{int(quota)}" if isinstance(quota, (int, float)) and quota == int(quota) else f"{quota}"

                qty_str = f" (x{quantity})" if quantity > 1 else ""
                await handler.send(
                    f"✅ Logged {activity_type}{qty_str} ({points_str} pts) for **{display_name}**, "
                    f"they now have {total_str}/{quota_str} points."
                )
            else:
                await handler.send(
                    f"❌ Failed to log activity: {result.get('message', 'Unknown API error')}"
                )
        except Exception as e:
            await handler.send(f"❌ Error processing log response: {str(e)}")
            print(f"Full result: {locals().get('result', 'No result')}")

    async def _handle_multi_member_bulk_log(
        self,
        handler: ResponseHandler,
        raw_names: List[str],
        activity_type: str,
        quantity: int = 1,
        description: Optional[str] = None,
    ):
        """Log an activity across multiple operatives in a single consolidated API call."""
        if not raw_names or not activity_type:
            await handler.send("❌ Provide an activity type and at least one operative username.")
            return

        # Pre-resolve "me"/"self" and <@user_id> Discord mentions via DB discord_id
        resolved_names = []
        for token in raw_names:
            clean_tok = token.strip()
            if clean_tok.lower() in ("me", "my", "self", "myself", "i"):
                self_mem, _, _ = await self._resolve_member(handler, None, allow_self=True)
                if self_mem:
                    resolved_names.append(self_mem.get("roblox_username") or self_mem.get("discord_username"))
                    continue
            m_match = re.fullmatch(r"<@!?(\d+)>", clean_tok)
            if m_match:
                uid = m_match.group(1)
                lk = await tf_api.get_member_by_discord_id(uid, guild_id=handler.guild_id)
                if lk.get("success") and lk.get("member"):
                    resolved_names.append(lk["member"].get("roblox_username") or lk["member"].get("discord_username"))
                    continue
                if handler.guild:
                    gm = handler.guild.get_member(int(uid))
                    if gm:
                        resolved_names.append(re.sub(r"^\[[^\]]+\]\s*", "", gm.display_name or "").strip() or gm.name)
                        continue
            resolved_names.append(clean_tok)

        res = await tf_api.bulk_log_members(
            member_names=resolved_names,
            activity_type=activity_type,
            quantity=max(1, min(50, int(quantity or 1))),
            description=description or f"{activity_type} bulk-logged via Discord",
            discord_user_id=str(handler.user.id),
            logged_by=handler.user.name,
            guild_id=handler.guild_id,
        )

        if not res.get("success"):
            await handler.send(f"❌ Bulk log failed: {res.get('message', 'Unknown API error')}")
            return

        succeeded = res.get("succeeded", [])
        failed = res.get("failed", [])
        act_name = res.get("activity_type", activity_type)
        qty_tag = f" (x{res.get('quantity', quantity)})" if res.get("quantity", quantity) > 1 else ""

        embed = discord.Embed(
            title=f"✅ Bulk Activity Logged: {act_name}{qty_tag}",
            color=discord.Color.from_rgb(56, 201, 138) if succeeded else discord.Color.orange(),
        )
        if succeeded:
            ok_lines = "\n".join(
                f"• **{s['name']}** (+{s['points_added']} pts → `{s['total_points']}/{s['quota']}`)"
                for s in succeeded[:20]
            )
            if len(succeeded) > 20:
                ok_lines += f"\n*...and {len(succeeded) - 20} more*"
            embed.add_field(name=f"Logged ({len(succeeded)})", value=ok_lines, inline=False)

        if failed:
            fail_lines = "\n".join(f"• `{f['query']}` — {f['reason']}" for f in failed[:10])
            embed.add_field(name=f"Skipped / Not Found ({len(failed)})", value=fail_lines, inline=False)

        embed.set_footer(text=f"Logged by {handler.user.name}")
        await handler.send(embed=embed)

    async def _handle_cycle_summary(self, handler: ResponseHandler):
        """Display active AC cycle telemetry, compliance stats, and top 5 leaders."""
        res = await tf_api.get_cycle_summary(guild_id=handler.guild_id)
        if not res.get("success"):
            await handler.send(f"ℹ️ {res.get('message', 'No active AC cycle found.')}")
            return

        period = res.get("period", {})
        summary = res.get("summary", {})
        leaders = res.get("top_leaders", [])

        embed = discord.Embed(
            title=f"📡 AC Cycle Telemetry — {period.get('name', 'Active Cycle')}",
            description=(
                f"Window: `{period.get('start_date')}` → `{period.get('end_date')}` "
                f"(**{period.get('days_remaining', 0)}d** remaining)"
            ),
            color=discord.Color.from_rgb(50, 197, 232),
        )
        embed.add_field(name="Pass Rate", value=f"**{summary.get('pass_rate', 0)}%**", inline=True)
        embed.add_field(name="Passed", value=f"✅ `{summary.get('passed', 0)}`", inline=True)
        embed.add_field(name="Protected (IA/Ex)", value=f"🛡️ `{summary.get('protected', 0)}`", inline=True)
        embed.add_field(name="In Progress", value=f"⏳ `{summary.get('in_progress', 0)}`", inline=True)
        embed.add_field(name="At Risk (<50%)", value=f"⚠️ `{summary.get('at_risk', 0)}`", inline=True)
        embed.add_field(name="Tracked", value=f"👥 `{summary.get('total', 0)}`", inline=True)

        if leaders:
            lb_text = "\n".join(
                f"`#{i}` **{l['name']}** ({l['rank']}) — `{l['points']}/{l['quota']} pts` ({l['percentage']}%)"
                for i, l in enumerate(leaders, start=1)
            )
            embed.add_field(name="Top 5 Cycle Leaders", value=lb_text, inline=False)

        await handler.send(embed=embed)

    async def _handle_bulk_log_activity(self, handler: ResponseHandler, params: dict):
        """Handle bulk activity log requests (multi-member list OR single-member quantity > 1)."""
        member_names = params.get('member_names')
        activity_type = params.get('activity_type')
        description = params.get('description')

        # Multi-member event logging (e.g. "log patrol for Alice, Bob, Charlie")
        if isinstance(member_names, list) and len(member_names) > 0:
            qty = max(1, int(params.get('quantity') or 1))
            await self._handle_multi_member_bulk_log(handler, member_names, activity_type, quantity=qty, description=description)
            return

        member_name = params.get('member_name')
        quantity = max(1, int(params.get('quantity') or 2))

        if not activity_type:
            await handler.send("❌ I need an activity type to log.")
            return

        if quantity > 200:
            await handler.send(
                f"❌ You can't log more than **200 entries at once** (you requested {quantity}). "
                f"Please split them into smaller batches."
            )
            return

        member, err, _ = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return
        member_name = member.get('discord_username') or member.get('roblox_username') or member_name or 'Operative'

        try:
            result = await tf_api.log_activity(
                member_id=member['id'],
                activity_type=activity_type,
                description=description or f"{quantity}x {activity_type} logged via Discord",
                discord_user_id=str(handler.user.id),
                quantity=quantity,
            )

            if result.get('success'):
                activity = result.get('activity', {})
                total_pts = activity.get('points', 0)
                points_str = f"{int(total_pts)}" if isinstance(total_pts, (int, float)) and total_pts == int(total_pts) else f"{total_pts}"

                quota_progress = result.get('quota_progress', {})
                total_points = quota_progress.get('total_points', 0)
                quota = quota_progress.get('quota', 0)
                total_str = f"{int(total_points)}" if isinstance(total_points, (int, float)) and total_points == int(total_points) else f"{total_points}"
                quota_str = f"{int(quota)}" if isinstance(quota, (int, float)) and quota == int(quota) else f"{quota}"

                await handler.send(
                    f"✅ Logged **{quantity}x {activity_type}** ({points_str} pts total) for **{member_name}**, "
                    f"they now have {total_str}/{quota_str} points."
                )
            else:
                await handler.send(
                    f"❌ Failed to log activities: {result.get('message', 'Unknown API error')}"
                )
        except Exception as e:
            await handler.send(f"❌ Error logging activities: {str(e)}")
            print(f"Full result: {locals().get('result', 'No result')}")

    async def _handle_remove_activity(self, handler: ResponseHandler, params: dict):
        """Handle activity removal (supports quantity >= 1, self via /link, and @mentions)."""
        member_name = params.get('member_name')
        activity_type = params.get('activity_type')
        quantity = max(1, int(params.get('quantity') or 1))

        member, err, _ = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return
        member_name = member.get('discord_username') or member.get('roblox_username') or member_name or 'Operative'

        # If no activity type, fall back to removing the single most-recent entry
        # by fetching the latest activity and passing its type.
        if not activity_type:
            activities_result = await tf_api.get_member_activities(member['id'], limit=1)
            activities = activities_result.get('activities', [])
            if not activities:
                await handler.send(f"❌ No activities found for **{member_name}**")
                return
            activity_type = activities[0]['activity_type']

        try:
            result = await tf_api.remove_activities_by_type(
                member_id=member['id'],
                activity_type=activity_type,
                quantity=quantity,
                discord_user_id=str(handler.user.id),
            )

            if result.get('success'):
                deleted = result.get('deleted', quantity)
                quota_progress = result.get('quota_progress', {})
                total_points = quota_progress.get('total_points', 0)
                quota = quota_progress.get('quota', 0)
                total_str = f"{int(total_points)}" if isinstance(total_points, (int, float)) and total_points == int(total_points) else f"{total_points}"
                quota_str = f"{int(quota)}" if isinstance(quota, (int, float)) and quota == int(quota) else f"{quota}"

                qty_prefix = f"{deleted}x " if deleted > 1 else ""
                await handler.send(
                    f"✅ Removed **{qty_prefix}{activity_type}** from **{member_name}**, "
                    f"they now have {total_str}/{quota_str} points."
                )
            else:
                await handler.send(
                    f"❌ Failed to remove activity: {result.get('message', 'Unknown API error')}"
                )
        except Exception as e:
            await handler.send(f"❌ Error removing activity: {str(e)}")
            print(f"Full result: {locals().get('result', 'No result')}")

    async def _handle_bulk_remove_activity(self, handler: ResponseHandler, params: dict):
        """Handle bulk activity removal (quantity > 1; supports self via /link and @mentions)."""
        member_name = params.get('member_name')
        activity_type = params.get('activity_type')
        quantity = max(1, int(params.get('quantity') or 2))

        if not activity_type:
            await handler.send("❌ I need an activity type to remove in bulk.")
            return

        member, err, _ = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return
        member_name = member.get('discord_username') or member.get('roblox_username') or member_name or 'Operative'

        try:
            result = await tf_api.remove_activities_by_type(
                member_id=member['id'],
                activity_type=activity_type,
                quantity=quantity,
                discord_user_id=str(handler.user.id),
            )

            if result.get('success'):
                deleted = result.get('deleted', quantity)
                quota_progress = result.get('quota_progress', {})
                total_points = quota_progress.get('total_points', 0)
                quota = quota_progress.get('quota', 0)
                total_str = f"{int(total_points)}" if isinstance(total_points, (int, float)) and total_points == int(total_points) else f"{total_points}"
                quota_str = f"{int(quota)}" if isinstance(quota, (int, float)) and quota == int(quota) else f"{quota}"

                await handler.send(
                    f"✅ Removed **{deleted}x {activity_type}** from **{member_name}**, "
                    f"they now have {total_str}/{quota_str} points."
                )
            else:
                await handler.send(
                    f"❌ Failed to remove activities: {result.get('message', 'Unknown API error')}"
                )
        except Exception as e:
            await handler.send(f"❌ Error removing activities: {str(e)}")
            print(f"Full result: {locals().get('result', 'No result')}")

    async def _handle_count_activities(self, handler: ResponseHandler, params: dict):
        """Handle count activities by type requests (supports self-queries via /link and @mentions)."""
        member_name = params.get('member_name')
        activity_type = params.get('activity_type')  # None = show all types
        period_only = bool(params.get('period_only', False))

        member, err, _ = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return
        member_name = member.get('discord_username') or member.get('roblox_username') or member_name or 'Operative'

        try:
            result = await tf_api.count_activities_by_type(
                member_id=member['id'],
                activity_type=activity_type,
                period_only=period_only,
            )

            if result.get('success'):
                count = result.get('count', 0)
                breakdown = result.get('breakdown', {})
                period_label = " (this period)" if period_only else ""

                if activity_type:
                    # Single-type response
                    await handler.send(
                        f"📊 **{member_name}** has **{count}** {activity_type} "
                        f"entr{'y' if count == 1 else 'ies'}{period_label}."
                    )
                else:
                    # Full breakdown embed
                    embed = discord.Embed(
                        title=f"📊 Activity Count: {member_name}{period_label}",
                        description=f"**Total: {count} entries**",
                        color=discord.Color.blue(),
                    )
                    for atype, cnt in sorted(breakdown.items(), key=lambda x: -x[1]):
                        embed.add_field(name=atype, value=str(cnt), inline=True)
                    if not breakdown:
                        embed.description = "No activities found."
                    await handler.send(embed=embed)
            else:
                await handler.send(
                    f"❌ Failed to count activities: {result.get('message', 'Unknown error')}"
                )
        except Exception as e:
            await handler.send(f"❌ Error counting activities: {str(e)}")


    async def _handle_check_points(self, handler: ResponseHandler, params: dict):
        """Handle check points requests (supports self-queries via /link and @mentions)."""
        member_name = params.get('member_name')
        member, err, tip = await self._resolve_member(handler, member_name, allow_self=True)
        if err:
            await handler.send(err)
            return

        display_name = member.get('discord_username') or member.get('roblox_username') or member_name or 'Operative'

        # Get member's current points
        try:
            result = await tf_api.get_member_points(member['id'])

            if result.get('success'):
                points_data = result.get('points', {})
                total_points = points_data.get('total_points', 0)
                quota = points_data.get('quota', 0)
                percentage = points_data.get('percentage', 0)
                period_name = points_data.get('period_name') or 'Active Cycle'
                status_label = points_data.get('status')
                is_protected = points_data.get('is_protected', False)
                is_exempt = points_data.get('is_exempt', False)

                total_str = f"{int(total_points)}" if isinstance(total_points, (int, float)) and total_points == int(total_points) else f"{total_points}"
                quota_str = f"{int(quota)}" if isinstance(quota, (int, float)) and quota == int(quota) else f"{quota}"

                embed = discord.Embed(
                    title=f"📊 AC Points: {display_name}",
                    description=f"Cycle: **{period_name}**",
                    color=discord.Color.from_rgb(56, 201, 138) if (percentage >= 100 or is_exempt or is_protected) else discord.Color.from_rgb(50, 197, 232),
                )
                embed.add_field(name="Current Points", value=total_str, inline=True)
                embed.add_field(name="Quota Required", value=quota_str, inline=True)
                embed.add_field(name="Progress", value=f"{percentage}%", inline=True)

                if is_exempt:
                    embed.add_field(name="Standing", value="⭐ **Exempt** from current cycle quota", inline=False)
                elif is_protected:
                    embed.add_field(name="Standing", value="🛡️ **Protected (Inactivity Notice)**", inline=False)
                elif quota > 0:
                    progress_value = min(int(percentage / 10), 10)
                    bar = "█" * progress_value + "░" * (10 - progress_value)
                    embed.add_field(name="Progress Bar", value=f"`{bar}`", inline=False)

                    if percentage >= 100:
                        embed.add_field(name="Standing", value="✅ Quota complete!", inline=False)
                    else:
                        points_needed = round(quota - total_points, 2)
                        embed.add_field(name="Standing", value=f"⏳ {points_needed} more points needed", inline=False)
                elif status_label:
                    embed.add_field(name="Standing", value=status_label, inline=False)

                await handler.send(content=tip, embed=embed)
            else:
                await handler.send(
                    f"❌ Could not retrieve points: {result.get('message', 'Unknown error')}"
                )
        except Exception as e:
            await handler.send(f"❌ Error checking points: {str(e)}")

    async def _handle_list_titles(self, handler: ResponseHandler, month: Optional[str] = None):
        """Display live monthly & cycle title standings and awarded winners."""
        try:
            res = await tf_api.get_titles(month=month, guild_id=handler.guild_id)
            if not res.get('success'):
                await handler.send(f"❌ Could not retrieve title standings: {res.get('message', 'Unknown error')}")
                return

            titles = res.get('titles', {})
            month_key = res.get('month_key', 'Current Month')
            period_name = res.get('period_name')

            if not titles:
                await handler.send(f"ℹ️ No titles are configured for this sector yet (month: `{month_key}`).")
                return

            desc = f"Monthly standings for **{month_key}**"
            if period_name:
                desc += f" · Active cycle: **{period_name}**"

            embed = discord.Embed(
                title="🏆 Sector Title Accolades & Monthly Standings",
                description=desc,
                color=discord.Color.from_rgb(50, 197, 232),  # Nexus Electric Cyan
            )

            for idx, (title_name, info) in enumerate(titles.items()):
                if idx >= 24:
                    break
                cadence = "Monthly" if info.get("is_monthly") else "Cycle"
                status_tag = (
                    "🏅 Awarded" if info.get("is_awarded")
                    else ("✅ Qualified" if info.get("qualified") else ("📈 Leading" if info.get("has_participants") else "⚪ Uncontested"))
                )
                tie_str = " (Tie)" if info.get("is_tie") else ""
                leader_line = (
                    f"👑 **{info.get('winner')}**{tie_str} — `{info.get('count', 0)}/{info.get('quantity_required', 0)}+`"
                    if info.get("has_participants")
                    else "No participants yet"
                )

                top_rows = info.get("leaderboard", [])[:3]
                lb_lines = ""
                if len(top_rows) > 1:
                    lb_lines = "\n" + " · ".join(
                        f"#{r['position']} {r['member_name']} (`{r['count']}`)" for r in top_rows
                    )

                embed.add_field(
                    name=f"@{title_name} ({cadence}) — {status_tag}",
                    value=f"{leader_line}\n*{info.get('activity_required', '')}*{lb_lines}",
                    inline=False,
                )

            embed.set_footer(text=f"Nexus Tactical Operations · Use /titles month:YYYY-MM to view past months")
            await handler.send(embed=embed)
        except Exception as e:
            await handler.send(f"❌ Error retrieving title standings: {str(e)}")

    async def _handle_list_activities(self, handler: ResponseHandler):
        """Display all currently configured active activity types and their point values."""
        try:
            activities = await tf_api.get_activity_types(force_refresh=True)
            if not activities:
                await handler.send("❌ Could not retrieve activity types from the system.")
                return

            embed = discord.Embed(
                title="📋 Taskforce Activity Point Values",
                description="Current point values and cycle limits configured in the system:",
                color=discord.Color.purple()
            )
            for act in activities:
                name = act.get('name', 'Unknown')
                pts = act.get('points', 0.0)
                pts_str = f"{int(pts)}" if pts == int(pts) else f"{pts}"
                limit_info = "⚠️ *Max 1 per cycle*" if act.get('is_limited') else "✅ *Unlimited*"
                desc = f"\n> {act.get('description')}" if act.get('description') else ""
                embed.add_field(
                    name=f"{name} — {pts_str} pts",
                    value=f"{limit_info}{desc}",
                    inline=False
                )
            await handler.send(embed=embed)
        except Exception as e:
            await handler.send(f"❌ Error listing activities: {e}")

    async def _handle_list_quotas(self, handler: ResponseHandler):
        """Display all currently configured rank quota requirements."""
        try:
            quotas = await tf_api.get_rank_quotas(force_refresh=True)
            if not quotas:
                await handler.send("❌ Could not retrieve rank quotas from the system.")
                return

            embed = discord.Embed(
                title="🎖️ Rank Quota Requirements",
                description="Current AC quota point requirements by rank:",
                color=discord.Color.gold()
            )
            for q in quotas:
                rank_name = q.get('rank_name', 'Unknown')
                pts = q.get('required_points', 0.0)
                pts_str = f"{int(pts)}" if pts == int(pts) else f"{pts}"
                embed.add_field(
                    name=rank_name,
                    value=f"**{pts_str}** points required",
                    inline=True
                )
            await handler.send(embed=embed)
        except Exception as e:
            await handler.send(f"❌ Error listing quotas: {e}")

# Setup function for adding the cog to your bot
async def setup(bot):
    await bot.add_cog(TFSystemCog(bot))


# Example: Add this to your main bot file
"""
# In your main bot.py file:

import discord
from discord.ext import commands
import os
from dotenv import load_dotenv

load_dotenv()

# Create bot
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    print(f'Bot is ready! Logged in as {bot.user}')
    # Sync commands
    await bot.tree.sync()

# Load TF System cog
async def main():
    async with bot:
        await bot.load_extension('tf_commands')  # Load this file
        await bot.start(os.getenv('DISCORD_TOKEN'))

if __name__ == '__main__':
    import asyncio
    asyncio.run(main())
"""
