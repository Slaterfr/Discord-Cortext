"""
Owner-Only Discord-Native Inspection & Scanning Tools.

These tool declarations and async executors are ONLY ever exposed to the Owner Agent
(`user_id == OWNER_DISCORD_ID`). All tools are strictly read-only and handle
Discord permissions, rate limits, pagination, and ID/name resolution safely.
"""

from __future__ import annotations

import asyncio
import io
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import discord

from .gemini_client import OWNER_DISCORD_ID, is_owner_user


# Maximum safety bounds to stay responsive and polite to Discord rate limits
MAX_FETCH_LIMIT = 2000
MAX_CHANNEL_SEARCH_SCAN = 3000
MAX_SERVER_PER_CHANNEL_SCAN = 1000
MAX_SERVER_CHANNELS_SCAN = 60
MAX_SEARCH_MATCHES = 200
MAX_CONTEXT_WINDOW = 50
MAX_TRANSCRIPT_CHARS = 240_000  # ~60k tokens, well within Gemini 4 Hydrogen's 1M context


@dataclass
class DiscordToolContext:
    """Ambient Discord context for the active owner request."""
    bot: Any
    guild: Optional[Any]
    channel: Optional[Any]
    user: Any
    handler: Optional[Any] = None


# ---------------------------------------------------------------------------
# Tool JSON Declarations (Gemini Interactions API Function format)
# ---------------------------------------------------------------------------

DISCORD_TOOL_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "name": "list_bot_guilds",
        "description": (
            "List all Discord servers (guilds) that the bot is currently a member of, "
            "with guild IDs, names, and member counts. Useful when operating from DMs "
            "or locating a target server."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "type": "function",
        "name": "list_server_channels",
        "description": (
            "List text, announcement, forum channels, categories, and optionally active threads "
            "in a Discord server, including channel IDs, names, topics, and whether the bot can read history."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "guild_id": {
                    "type": "string",
                    "description": "Optional server ID or server name. Omit to use the current server.",
                },
                "include_threads": {
                    "type": "boolean",
                    "description": "Whether to include active threads (default true).",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "list_channel_threads",
        "description": (
            "List active and optionally archived posts/threads inside a Discord Forum (Posts) channel "
            "or a Text channel, including each post's thread_id, title, applied Forum tags, message count, "
            "and archived status. Use this to browse a Forum channel before scanning a specific post."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Forum channel or text channel ID, <#mention>, or name.",
                },
                "guild_id": {
                    "type": "string",
                    "description": "Optional server ID or name when resolving the channel by name.",
                },
                "include_archived": {
                    "type": "boolean",
                    "description": "Whether to also fetch archived posts/threads (default true).",
                },
                "archived_limit": {
                    "type": "integer",
                    "description": "Max archived posts/threads to fetch (1 to 100, default 30).",
                },
            },
            "required": ["channel_id"],
        },
    },
    {
        "type": "function",
        "name": "fetch_channel_messages",
        "description": (
            "Fetch chronological message history (default 300, up to 2000 messages) from the current "
            "channel/thread/forum post or any accessible channel/thread by ID or name. When scanning a "
            "Thread or Forum Post, automatically includes the post title, parent channel, applied Forum tags, "
            "and original starter post even if the thread has more messages than `limit`."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Channel ID, <#mention>, or channel name. Omit to use the current channel.",
                },
                "guild_id": {
                    "type": "string",
                    "description": "Optional server ID or name if resolving channel by name from DMs or another server.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of recent messages to fetch (1 to 2000, default 300).",
                },
                "before_message_id": {
                    "type": "string",
                    "description": "Optional message ID to fetch messages sent before it (for paging deeper).",
                },
                "after_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC lower bound (e.g. '2026-12-01' or '2026-12-01T14:00:00Z').",
                },
                "before_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC upper bound (e.g. '2026-12-09').",
                },
                "include_bots": {
                    "type": "boolean",
                    "description": "Include messages sent by bots (default false).",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "search_channel_messages",
        "description": (
            "Scan a specific Discord channel or thread for messages matching a user ID/mention, "
            "username/nickname query, keyword, regex pattern, and/or date range. Returns matching "
            "messages with timestamps, author info, attachments, and clickable Discord jump URLs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Target channel ID, <#mention>, or channel name. Omit for current channel.",
                },
                "guild_id": {
                    "type": "string",
                    "description": "Optional server ID or name when resolving channel by name.",
                },
                "user_id": {
                    "type": "string",
                    "description": "Filter by exact Discord user ID or <@mention>.",
                },
                "username_query": {
                    "type": "string",
                    "description": "Filter by partial case-insensitive match against author username or display name.",
                },
                "keyword": {
                    "type": "string",
                    "description": "Case-insensitive substring to match inside message content or embed text.",
                },
                "regex": {
                    "type": "string",
                    "description": "Optional case-insensitive regular expression pattern to match.",
                },
                "after_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC lower bound.",
                },
                "before_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC upper bound.",
                },
                "scan_limit": {
                    "type": "integer",
                    "description": "Max messages to scan in the channel (1 to 3000, default 1000).",
                },
                "max_matches": {
                    "type": "integer",
                    "description": "Max matching messages to return (1 to 200, default 100).",
                },
                "include_bots": {
                    "type": "boolean",
                    "description": "Whether to include bot messages in results (default false unless user_id is specified).",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "search_server_messages",
        "description": (
            "Scan across multiple or all readable text channels (and optionally active threads) "
            "in a Discord server to find messages sent by a specific user ID/name or matching a keyword/topic. "
            "Returns matches annotated with channel name, timestamp, author, and clickable jump URLs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "guild_id": {
                    "type": "string",
                    "description": "Server ID or name. Omit to use the current server.",
                },
                "user_id": {
                    "type": "string",
                    "description": "Filter by exact Discord user ID or <@mention>.",
                },
                "username_query": {
                    "type": "string",
                    "description": "Filter by partial case-insensitive author username/display name.",
                },
                "keyword": {
                    "type": "string",
                    "description": "Case-insensitive keyword or phrase to match.",
                },
                "regex": {
                    "type": "string",
                    "description": "Optional case-insensitive regular expression pattern.",
                },
                "channel_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional subset of channel IDs or channel names to restrict the scan to.",
                },
                "include_threads": {
                    "type": "boolean",
                    "description": "Also scan active threads in the server (default false).",
                },
                "after_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC lower bound.",
                },
                "before_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC upper bound.",
                },
                "per_channel_limit": {
                    "type": "integer",
                    "description": "Max messages scanned per channel (1 to 1000, default 300).",
                },
                "max_matches": {
                    "type": "integer",
                    "description": "Max total matching messages returned across the server (1 to 200, default 100).",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "get_message_context",
        "description": (
            "Fetch a specific Discord message by ID along with surrounding messages sent immediately "
            "before and after it to inspect full conversation context."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Channel ID, <#mention>, or channel name containing the message. Omit for current channel.",
                },
                "message_id": {
                    "type": "string",
                    "description": "The exact Discord message ID to inspect.",
                },
                "before": {
                    "type": "integer",
                    "description": "Number of messages before the target message (0 to 50, default 15).",
                },
                "after": {
                    "type": "integer",
                    "description": "Number of messages after the target message (0 to 50, default 15).",
                },
            },
            "required": ["message_id"],
        },
    },
    {
        "type": "function",
        "name": "get_discord_user_info",
        "description": (
            "Inspect a Discord user's profile and server membership details (ID, username, display name, "
            "roles, top role, join date, account creation date) by user ID, <@mention>, or name."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "user_query": {
                    "type": "string",
                    "description": "Discord user ID, <@mention>, username, or server display name.",
                },
                "guild_id": {
                    "type": "string",
                    "description": "Optional server ID or name. Omit to use the current server.",
                },
            },
            "required": ["user_query"],
        },
    },
    {
        "type": "function",
        "name": "get_channel_activity_stats",
        "description": (
            "Compute quick quantitative activity statistics over recent messages in a channel "
            "(most active users with counts and share %, bot vs human split, attachments, replies, date range)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Channel ID, <#mention>, or channel name. Omit for current channel.",
                },
                "guild_id": {
                    "type": "string",
                    "description": "Optional server ID or name.",
                },
                "scan_limit": {
                    "type": "integer",
                    "description": "Number of recent messages to analyze (1 to 2000, default 500).",
                },
                "after_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC lower bound.",
                },
                "before_date": {
                    "type": "string",
                    "description": "Optional ISO date/timestamp UTC upper bound.",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "send_direct_message",
        "description": (
            "Send a Discord Direct Message (DM) to the owner ('me') or another Discord user "
            "(by user ID, <@mention>, or username). Sending to the owner ('me') delivers immediately "
            "(ideal for private summaries/reports). Sending to any other user automatically displays "
            "an interactive Confirm/Cancel preview button to the owner before delivering."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "user_query": {
                    "type": "string",
                    "description": "Use 'me' to DM the owner, or pass a Discord user ID, <@mention>, or username.",
                },
                "message": {
                    "type": "string",
                    "description": "Full text content to deliver via DM (supports Discord Markdown).",
                },
                "embed_title": {
                    "type": "string",
                    "description": "Optional embed title to format the DM as a Nexus embed instead of plain text.",
                },
                "guild_id": {
                    "type": "string",
                    "description": "Optional server ID or name when resolving a recipient by username.",
                },
            },
            "required": ["user_query", "message"],
        },
    },
]


# ---------------------------------------------------------------------------
# Internal Resolution & Formatting Helpers
# ---------------------------------------------------------------------------

def _extract_snowflake(value: Optional[Any]) -> Optional[int]:
    """Extract a numeric Discord snowflake from raw ID, <@id>, <@!id>, or <#id>."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    m = re.fullmatch(r"(?:<[@#]!?(\d+)>|(\d+))", raw)
    if not m:
        return None
    digits = m.group(1) or m.group(2)
    try:
        return int(digits)
    except ValueError:
        return None


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    """Parse YYYY-MM-DD or full ISO-8601 string into a timezone-aware UTC datetime."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        val = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, val))


def _resolve_guild(ctx: DiscordToolContext, guild_id: Optional[str]) -> Tuple[Optional[Any], Optional[str]]:
    """Resolve a Discord guild from explicit ID/name or ambient context."""
    if not guild_id:
        if ctx.guild is not None:
            return ctx.guild, None
        return None, "No server specified and you are in a DM. Call `list_bot_guilds` or provide `guild_id`."

    gid = _extract_snowflake(guild_id)
    if gid is not None:
        guild = ctx.bot.get_guild(gid)
        if guild is not None:
            return guild, None
        return None, f"Bot is not in a server with ID `{gid}`."

    q = str(guild_id).strip().lower()
    exact = [g for g in getattr(ctx.bot, "guilds", []) if g.name.lower() == q]
    if len(exact) == 1:
        return exact[0], None
    partial = [g for g in getattr(ctx.bot, "guilds", []) if q in g.name.lower()]
    if len(partial) == 1:
        return partial[0], None
    if len(partial) > 1:
        names = ", ".join(f"{g.name} ({g.id})" for g in partial[:6])
        return None, f"Multiple servers match `{guild_id}`: {names}. Please pass an exact `guild_id`."
    return None, f"No server found matching `{guild_id}`."


def _is_thread_like(channel: Any) -> bool:
    """Return True if channel is a Discord Thread or Forum Post."""
    thread_cls = getattr(discord, "Thread", None)
    if thread_cls is not None and isinstance(channel, thread_cls):
        return True
    return hasattr(channel, "parent") and hasattr(channel, "archived")


def _is_forum_like(channel: Any) -> bool:
    """Return True if channel is a Discord Forum (Posts) channel."""
    forum_cls = getattr(discord, "ForumChannel", None)
    if forum_cls is not None and isinstance(channel, forum_cls):
        return True
    return str(getattr(channel, "type", "")).lower() == "forum" or (
        hasattr(channel, "archived_threads") and not hasattr(channel, "history")
    )


async def _resolve_parent_channel(
    ctx: DiscordToolContext,
    channel_id: str,
    guild_id: Optional[str] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    """Resolve a ForumChannel or TextChannel that can host threads/posts."""
    cid = _extract_snowflake(channel_id)
    if cid is not None:
        ch = ctx.bot.get_channel(cid)
        if ch is None:
            try:
                ch = await ctx.bot.fetch_channel(cid)
            except discord.Forbidden:
                return None, f"Bot lacks permission to access channel `{cid}`."
            except discord.NotFound:
                return None, f"Channel `{cid}` was not found."
            except Exception as e:
                return None, f"Failed to fetch channel `{cid}`: {e}"
        if _is_thread_like(ch) and getattr(ch, "parent", None) is not None:
            return ch.parent, None
        return ch, None

    guild, g_err = _resolve_guild(ctx, guild_id)
    if g_err or guild is None:
        return None, g_err or f"Could not resolve channel name `{channel_id}` without a server."

    clean_name = str(channel_id).strip().lstrip("#").lower()
    candidates = list(getattr(guild, "forums", [])) + list(getattr(guild, "text_channels", []))
    exact = [c for c in candidates if getattr(c, "name", "").lower() == clean_name]
    if len(exact) == 1:
        return exact[0], None
    partial = [c for c in candidates if clean_name in getattr(c, "name", "").lower()]
    if len(partial) == 1:
        return partial[0], None
    if len(partial) > 1:
        opts = ", ".join(f"#{c.name} ({c.id})" for c in partial[:6])
        return None, f"Multiple channels match `{channel_id}`: {opts}. Please specify `channel_id`."
    return None, f"No forum or text channel matching `{channel_id}` found in **{guild.name}**."


async def _resolve_channel(
    ctx: DiscordToolContext,
    channel_id: Optional[str],
    guild_id: Optional[str] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    """Resolve a messageable Discord channel, thread, or forum post by ID, <#mention>, or name."""
    if not channel_id:
        if ctx.channel is not None and hasattr(ctx.channel, "history"):
            return ctx.channel, None
        return None, "No target channel specified and current channel does not support history."

    cid = _extract_snowflake(channel_id)
    if cid is not None:
        ch = ctx.bot.get_channel(cid)
        if ch is None:
            try:
                ch = await ctx.bot.fetch_channel(cid)
            except discord.Forbidden:
                return None, f"Bot lacks permission to access channel `{cid}`."
            except discord.NotFound:
                return None, f"Channel `{cid}` was not found."
            except Exception as e:
                return None, f"Failed to fetch channel `{cid}`: {e}"
        if _is_forum_like(ch):
            return None, (
                f"Channel `#{getattr(ch, 'name', cid)}` (`{cid}`) is a Forum/Posts channel, not a single post. "
                f"Call `list_channel_threads(channel_id='{cid}')` to browse its posts, then pass a specific post's `thread_id`."
            )
        if not hasattr(ch, "history"):
            return None, f"Channel `{cid}` (`{getattr(ch, 'name', 'unknown')}`) does not have message history."
        return ch, None

    # Resolve by channel/thread/post name within a guild
    guild, g_err = _resolve_guild(ctx, guild_id)
    if g_err or guild is None:
        return None, g_err or f"Could not resolve channel name `{channel_id}` without a server."

    clean_name = str(channel_id).strip().lstrip("#").lower()
    forum_threads: List[Any] = []
    seen_ids = set()
    for th in list(getattr(guild, "threads", [])):
        seen_ids.add(th.id)
        forum_threads.append(th)
    for fch in getattr(guild, "forums", []):
        for th in getattr(fch, "threads", []):
            if th.id not in seen_ids:
                seen_ids.add(th.id)
                forum_threads.append(th)

    candidates = list(getattr(guild, "text_channels", [])) + forum_threads
    exact = [c for c in candidates if getattr(c, "name", "").lower() == clean_name]
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        opts = ", ".join(f"#{c.name} ({c.id})" for c in exact[:6])
        return None, f"Multiple channels/posts named `{channel_id}`: {opts}. Please specify `channel_id`."

    partial = [c for c in candidates if clean_name in getattr(c, "name", "").lower()]
    if len(partial) == 1:
        return partial[0], None
    if len(partial) > 1:
        opts = ", ".join(f"#{c.name} ({c.id})" for c in partial[:6])
        return None, f"Multiple channels/posts match `{channel_id}`: {opts}. Please specify `channel_id`."

    # Check if the name matches a Forum channel so Gemini knows to call list_channel_threads
    forum_matches = [f for f in getattr(guild, "forums", []) if clean_name in getattr(f, "name", "").lower()]
    if forum_matches:
        fm = forum_matches[0]
        return None, (
            f"`#{fm.name}` (`{fm.id}`) is a Forum/Posts channel. "
            f"Call `list_channel_threads(channel_id='{fm.id}')` to list its posts, then scan a specific `thread_id`."
        )

    return None, f"No text channel, thread, or active post matching `{channel_id}` found in **{guild.name}**."


def _can_read_history(channel: Any) -> bool:
    """Check whether the bot can read message history in a guild channel."""
    guild = getattr(channel, "guild", None)
    if guild is None:
        return True  # DM channel
    me = getattr(guild, "me", None)
    if me is None:
        return True
    try:
        perms = channel.permissions_for(me)
        return bool(perms.view_channel and perms.read_message_history)
    except Exception:
        return True


def _extract_embed_text(msg: Any) -> str:
    """Summarize message embeds concisely for transcript/search matching."""
    embeds = getattr(msg, "embeds", None) or []
    parts: List[str] = []
    for emb in embeds[:3]:
        bits = []
        title = getattr(emb, "title", None)
        desc = getattr(emb, "description", None)
        if title:
            bits.append(str(title))
        if desc:
            snippet = str(desc).replace("\n", " ").strip()
            bits.append(snippet[:200] + ("..." if len(snippet) > 200 else ""))
        if bits:
            parts.append(" | ".join(bits))
    return " ; ".join(parts)


def _format_message_line(msg: Any) -> str:
    """Format a Discord message into a compact, informative single-entry line."""
    created = getattr(msg, "created_at", None)
    ts = created.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M") if created else "unknown-time"

    author = getattr(msg, "author", None)
    author_id = getattr(author, "id", "0")
    display = getattr(author, "display_name", None) or getattr(author, "name", "Unknown")
    uname = getattr(author, "name", "")
    author_tag = f"{display} (@{uname} | id:{author_id})" if uname and uname != display else f"{display} (id:{author_id})"

    ref = getattr(msg, "reference", None)
    reply_tag = f" [reply_to:{ref.message_id}]" if ref and getattr(ref, "message_id", None) else ""

    content = (getattr(msg, "content", None) or "").strip()
    if len(content) > 1200:
        content = content[:1200] + "... [truncated]"

    extras: List[str] = []
    attachments = getattr(msg, "attachments", None) or []
    if attachments:
        att_list = ", ".join(f"{getattr(a, 'filename', 'file')} ({getattr(a, 'url', '')})" for a in attachments[:4])
        extras.append(f"[attachments: {att_list}]")

    embed_txt = _extract_embed_text(msg)
    if embed_txt:
        extras.append(f"[embed: {embed_txt}]")

    body = content
    if extras:
        body = (body + " " if body else "") + " ".join(extras)
    if not body:
        body = "[empty message]"

    return f"[{ts}] {author_tag} [msg:{msg.id}]{reply_tag}: {body}"


def _message_matches_filters(
    msg: Any,
    target_user_id: Optional[int],
    username_query: Optional[str],
    keyword: Optional[str],
    compiled_regex: Optional[re.Pattern],
    include_bots: bool,
) -> bool:
    author = getattr(msg, "author", None)
    if not include_bots and getattr(author, "bot", False):
        return False

    if target_user_id is not None:
        if getattr(author, "id", None) != target_user_id:
            return False

    if username_query:
        q = username_query.lower()
        names = [
            str(getattr(author, "name", "") or "").lower(),
            str(getattr(author, "display_name", "") or "").lower(),
            str(getattr(author, "global_name", "") or "").lower(),
        ]
        if not any(q in n for n in names if n):
            return False

    if keyword or compiled_regex is not None:
        searchable = (getattr(msg, "content", None) or "")
        embed_txt = _extract_embed_text(msg)
        if embed_txt:
            searchable = f"{searchable}\n{embed_txt}"
        if keyword and keyword.lower() not in searchable.lower():
            return False
        if compiled_regex is not None and not compiled_regex.search(searchable):
            return False

    return True


def _serialize_match(msg: Any, channel: Any) -> Dict[str, Any]:
    created = getattr(msg, "created_at", None)
    author = getattr(msg, "author", None)
    content = (getattr(msg, "content", None) or "").strip()
    embed_txt = _extract_embed_text(msg)
    if not content and embed_txt:
        content = f"[embed] {embed_txt}"
    elif embed_txt:
        content = f"{content}\n[embed] {embed_txt}"

    attachments = [
        {"filename": getattr(a, "filename", "file"), "url": getattr(a, "url", "")}
        for a in (getattr(msg, "attachments", None) or [])[:5]
    ]
    return {
        "message_id": str(msg.id),
        "channel_id": str(getattr(channel, "id", "")),
        "channel_name": getattr(channel, "name", "DM"),
        "timestamp_utc": created.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if created else "",
        "author_id": str(getattr(author, "id", "")),
        "author_name": getattr(author, "display_name", None) or getattr(author, "name", "Unknown"),
        "author_username": getattr(author, "name", ""),
        "content": content[:1000] + ("..." if len(content) > 1000 else ""),
        "attachments": attachments,
        "jump_url": getattr(msg, "jump_url", ""),
    }


# ---------------------------------------------------------------------------
# Async Tool Executors
# ---------------------------------------------------------------------------

async def tool_list_bot_guilds(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    guilds = getattr(ctx.bot, "guilds", [])
    return {
        "success": True,
        "count": len(guilds),
        "guilds": [
            {
                "guild_id": str(g.id),
                "name": g.name,
                "member_count": getattr(g, "member_count", None),
                "is_current": bool(ctx.guild and g.id == ctx.guild.id),
            }
            for g in guilds
        ],
    }


async def tool_list_server_channels(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    guild, err = _resolve_guild(ctx, args.get("guild_id"))
    if err or guild is None:
        return {"success": False, "error": err or "Could not resolve server."}

    include_threads = bool(args.get("include_threads", True))
    channels_out: List[Dict[str, Any]] = []

    for ch in getattr(guild, "text_channels", []):
        cat = getattr(ch, "category", None)
        channels_out.append({
            "channel_id": str(ch.id),
            "name": ch.name,
            "type": str(getattr(ch, "type", "text")),
            "category": cat.name if cat else None,
            "topic": (getattr(ch, "topic", None) or "")[:140] or None,
            "can_read_history": _can_read_history(ch),
        })

    forums = getattr(guild, "forums", [])
    for fch in forums:
        cat = getattr(fch, "category", None)
        channels_out.append({
            "channel_id": str(fch.id),
            "name": fch.name,
            "type": "forum",
            "category": cat.name if cat else None,
            "topic": (getattr(fch, "topic", None) or "")[:140] or None,
            "can_read_history": _can_read_history(fch),
        })

    threads_out: List[Dict[str, Any]] = []
    if include_threads:
        for th in getattr(guild, "threads", []):
            parent = getattr(th, "parent", None)
            threads_out.append({
                "thread_id": str(th.id),
                "name": th.name,
                "parent_channel": parent.name if parent else None,
                "parent_id": str(parent.id) if parent else None,
                "archived": bool(getattr(th, "archived", False)),
                "can_read_history": _can_read_history(th),
            })

    return {
        "success": True,
        "guild_id": str(guild.id),
        "guild_name": guild.name,
        "channel_count": len(channels_out),
        "channels": channels_out,
        "active_thread_count": len(threads_out),
        "active_threads": threads_out[:60],
    }


async def tool_list_channel_threads(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    raw_cid = str(args.get("channel_id") or "").strip()
    if not raw_cid:
        return {"success": False, "error": "`channel_id` (Forum or Text channel ID/name) is required."}

    parent, err = await _resolve_parent_channel(ctx, raw_cid, args.get("guild_id"))
    if err or parent is None:
        return {"success": False, "error": err or "Could not resolve parent channel."}

    if not hasattr(parent, "threads") and not hasattr(parent, "archived_threads"):
        return {"success": False, "error": f"Channel `#{getattr(parent, 'name', parent.id)}` does not support threads or forum posts."}

    include_archived = bool(args.get("include_archived", True))
    archived_limit = _clamp_int(args.get("archived_limit"), default=30, minimum=1, maximum=100)

    def _serialize_thread(th: Any) -> Dict[str, Any]:
        created = getattr(th, "created_at", None)
        tags = [getattr(t, "name", str(t)) for t in (getattr(th, "applied_tags", None) or [])]
        return {
            "thread_id": str(th.id),
            "title": getattr(th, "name", "Untitled"),
            "archived": bool(getattr(th, "archived", False)),
            "locked": bool(getattr(th, "locked", False)),
            "tags": tags,
            "message_count": getattr(th, "message_count", None),
            "owner_id": str(th.owner_id) if getattr(th, "owner_id", None) else None,
            "created_utc": created.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if created else None,
            "can_read_history": _can_read_history(th),
        }

    seen_ids = set()
    active_list: List[Dict[str, Any]] = []
    for th in getattr(parent, "threads", []):
        seen_ids.add(th.id)
        active_list.append(_serialize_thread(th))

    archived_list: List[Dict[str, Any]] = []
    archived_note: Optional[str] = None
    if include_archived and hasattr(parent, "archived_threads"):
        try:
            async for th in parent.archived_threads(limit=archived_limit):
                if th.id not in seen_ids:
                    seen_ids.add(th.id)
                    archived_list.append(_serialize_thread(th))
        except discord.Forbidden:
            archived_note = "Bot lacks permission to list archived posts/threads in this channel."
        except Exception as e:
            archived_note = f"Could not fetch archived threads: {e}"

    res: Dict[str, Any] = {
        "success": True,
        "parent_channel_id": str(parent.id),
        "parent_channel_name": getattr(parent, "name", "unknown"),
        "parent_type": "forum" if _is_forum_like(parent) else str(getattr(parent, "type", "text")),
        "active_count": len(active_list),
        "active_threads": active_list,
        "archived_count": len(archived_list),
        "archived_threads": archived_list,
    }
    if archived_note:
        res["archived_note"] = archived_note
    return res


async def tool_fetch_channel_messages(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    channel, err = await _resolve_channel(ctx, args.get("channel_id"), args.get("guild_id"))
    if err or channel is None:
        return {"success": False, "error": err or "Could not resolve channel."}

    if not _can_read_history(channel):
        return {"success": False, "error": f"Bot lacks `Read Message History` permission in #{getattr(channel, 'name', channel.id)}."}

    limit = _clamp_int(args.get("limit"), default=300, minimum=1, maximum=MAX_FETCH_LIMIT)
    include_bots = bool(args.get("include_bots", False))
    after_dt = _parse_iso_datetime(args.get("after_date"))
    before_dt = _parse_iso_datetime(args.get("before_date"))
    before_msg_id = _extract_snowflake(args.get("before_message_id"))

    history_kwargs: Dict[str, Any] = {"limit": limit, "oldest_first": False}
    if after_dt:
        history_kwargs["after"] = after_dt
    if before_msg_id:
        history_kwargs["before"] = discord.Object(id=before_msg_id)
    elif before_dt:
        history_kwargs["before"] = before_dt

    fetched: List[Any] = []
    try:
        async for msg in channel.history(**history_kwargs):
            if not include_bots and getattr(getattr(msg, "author", None), "bot", False):
                continue
            fetched.append(msg)
    except discord.Forbidden:
        return {"success": False, "error": f"Permission denied reading history in channel `{channel.id}`."}
    except Exception as e:
        return {"success": False, "error": f"Failed reading channel history: {e}"}

    # Reverse to chronological order (oldest -> newest)
    fetched.reverse()

    lines: List[str] = []
    total_chars = 0
    truncated = False
    for msg in fetched:
        line = _format_message_line(msg)
        if total_chars + len(line) + 1 > MAX_TRANSCRIPT_CHARS:
            truncated = True
            break
        lines.append(line)
        total_chars += len(line) + 1

    guild = getattr(channel, "guild", None)
    jump_base = f"https://discord.com/channels/{guild.id}/{channel.id}/" if guild else f"https://discord.com/channels/@me/{channel.id}/"

    result: Dict[str, Any] = {
        "success": True,
        "channel_id": str(channel.id),
        "channel_name": getattr(channel, "name", "DM"),
        "guild_name": guild.name if guild else "Direct Message",
        "messages_fetched": len(fetched),
        "messages_included": len(lines),
        "truncated_by_char_budget": truncated,
        "oldest_message_id": str(fetched[0].id) if fetched else None,
        "newest_message_id": str(fetched[-1].id) if fetched else None,
        "jump_url_prefix": jump_base,
        "transcript": "\n".join(lines),
    }

    # For Discord Threads & Forum Posts, always attach thread metadata and original starter post
    if _is_thread_like(channel):
        parent = getattr(channel, "parent", None)
        tags = [getattr(t, "name", str(t)) for t in (getattr(channel, "applied_tags", None) or [])]
        result["is_thread"] = True
        result["thread_title"] = getattr(channel, "name", "")
        result["parent_channel_name"] = getattr(parent, "name", None) if parent else None
        result["parent_channel_id"] = str(parent.id) if parent else None
        result["applied_tags"] = tags
        result["archived"] = bool(getattr(channel, "archived", False))
        result["total_thread_messages"] = getattr(channel, "message_count", None)

        starter_already_in_batch = any(getattr(m, "id", None) == channel.id for m in fetched)
        if starter_already_in_batch:
            result["starter_post_included_in_transcript"] = True
        else:
            starter_msg = getattr(channel, "starter_message", None)
            if starter_msg is None and hasattr(channel, "fetch_message"):
                try:
                    starter_msg = await channel.fetch_message(channel.id)
                except Exception:
                    starter_msg = None
            if starter_msg is None and parent is not None and hasattr(parent, "fetch_message"):
                try:
                    starter_msg = await parent.fetch_message(channel.id)
                except Exception:
                    starter_msg = None
            if starter_msg is not None:
                result["starter_post"] = _format_message_line(starter_msg)
                result["starter_post_included_in_transcript"] = False

    return result


async def tool_search_channel_messages(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    channel, err = await _resolve_channel(ctx, args.get("channel_id"), args.get("guild_id"))
    if err or channel is None:
        return {"success": False, "error": err or "Could not resolve channel."}

    if not _can_read_history(channel):
        return {"success": False, "error": f"Bot lacks `Read Message History` permission in #{getattr(channel, 'name', channel.id)}."}

    target_user_id = _extract_snowflake(args.get("user_id"))
    username_query = (args.get("username_query") or "").strip() or None
    keyword = (args.get("keyword") or "").strip() or None
    regex_raw = (args.get("regex") or "").strip() or None
    after_dt = _parse_iso_datetime(args.get("after_date"))
    before_dt = _parse_iso_datetime(args.get("before_date"))

    if args.get("user_id") and target_user_id is None:
        # If user passed a non-numeric string in user_id, treat as username_query gracefully
        username_query = username_query or str(args.get("user_id")).strip()

    compiled_regex = None
    if regex_raw:
        if len(regex_raw) > 200:
            return {"success": False, "error": "Regex pattern is too long (max 200 characters)."}
        try:
            compiled_regex = re.compile(regex_raw, re.IGNORECASE)
        except re.error as e:
            return {"success": False, "error": f"Invalid regex pattern: {e}"}

    scan_limit = _clamp_int(args.get("scan_limit"), default=1000, minimum=1, maximum=MAX_CHANNEL_SEARCH_SCAN)
    max_matches = _clamp_int(args.get("max_matches"), default=100, minimum=1, maximum=MAX_SEARCH_MATCHES)
    # Default include_bots=True if the caller explicitly searched for a specific user_id (could be a bot)
    include_bots = bool(args.get("include_bots", target_user_id is not None))

    history_kwargs: Dict[str, Any] = {"limit": scan_limit, "oldest_first": False}
    if after_dt:
        history_kwargs["after"] = after_dt
    if before_dt:
        history_kwargs["before"] = before_dt

    matches: List[Dict[str, Any]] = []
    scanned = 0
    try:
        async for msg in channel.history(**history_kwargs):
            scanned += 1
            if _message_matches_filters(msg, target_user_id, username_query, keyword, compiled_regex, include_bots):
                matches.append(_serialize_match(msg, channel))
                if len(matches) >= max_matches:
                    break
    except discord.Forbidden:
        return {"success": False, "error": f"Permission denied reading history in channel `{channel.id}`."}
    except Exception as e:
        return {"success": False, "error": f"Search failed: {e}"}

    matches.reverse()  # Chronological order
    return {
        "success": True,
        "channel_id": str(channel.id),
        "channel_name": getattr(channel, "name", "DM"),
        "scanned_messages": scanned,
        "match_count": len(matches),
        "hit_match_cap": len(matches) >= max_matches,
        "reached_start_of_channel": scanned < scan_limit and len(matches) < max_matches,
        "matches": matches,
    }


async def tool_search_server_messages(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    guild, err = _resolve_guild(ctx, args.get("guild_id"))
    if err or guild is None:
        return {"success": False, "error": err or "Could not resolve server."}

    target_user_id = _extract_snowflake(args.get("user_id"))
    username_query = (args.get("username_query") or "").strip() or None
    if args.get("user_id") and target_user_id is None:
        username_query = username_query or str(args.get("user_id")).strip()

    keyword = (args.get("keyword") or "").strip() or None
    regex_raw = (args.get("regex") or "").strip() or None
    after_dt = _parse_iso_datetime(args.get("after_date"))
    before_dt = _parse_iso_datetime(args.get("before_date"))

    if not any([target_user_id, username_query, keyword, regex_raw]):
        return {
            "success": False,
            "error": "Provide at least one filter (`user_id`, `username_query`, `keyword`, or `regex`) for a server-wide scan.",
        }

    compiled_regex = None
    if regex_raw:
        if len(regex_raw) > 200:
            return {"success": False, "error": "Regex pattern is too long (max 200 characters)."}
        try:
            compiled_regex = re.compile(regex_raw, re.IGNORECASE)
        except re.error as e:
            return {"success": False, "error": f"Invalid regex pattern: {e}"}

    per_channel_limit = _clamp_int(args.get("per_channel_limit"), default=300, minimum=1, maximum=MAX_SERVER_PER_CHANNEL_SCAN)
    max_matches = _clamp_int(args.get("max_matches"), default=100, minimum=1, maximum=MAX_SEARCH_MATCHES)
    include_threads = bool(args.get("include_threads", False))
    include_bots = bool(args.get("include_bots", target_user_id is not None))

    # Build target channel list
    requested_channels = args.get("channel_ids")
    targets: List[Any] = []
    if isinstance(requested_channels, list) and requested_channels:
        for item in requested_channels:
            ch, _ = await _resolve_channel(ctx, str(item), str(guild.id))
            if ch is not None and _can_read_history(ch):
                targets.append(ch)
    else:
        for ch in getattr(guild, "text_channels", []):
            if _can_read_history(ch):
                targets.append(ch)
        if include_threads:
            seen_tids = {c.id for c in targets}
            for th in getattr(guild, "threads", []):
                if th.id not in seen_tids and _can_read_history(th):
                    seen_tids.add(th.id)
                    targets.append(th)
            for fch in getattr(guild, "forums", []):
                for th in getattr(fch, "threads", []):
                    if th.id not in seen_tids and _can_read_history(th):
                        seen_tids.add(th.id)
                        targets.append(th)

    targets = targets[:MAX_SERVER_CHANNELS_SCAN]
    if not targets:
        return {"success": False, "error": f"No readable text channels found in **{guild.name}**."}

    semaphore = asyncio.Semaphore(4)
    all_matches: List[Dict[str, Any]] = []
    channel_summaries: List[Dict[str, Any]] = []
    total_scanned = 0

    async def _scan_one(ch: Any) -> Tuple[int, List[Dict[str, Any]], Optional[str]]:
        async with semaphore:
            if len(all_matches) >= max_matches:
                return 0, [], None
            ch_scanned = 0
            ch_matches: List[Dict[str, Any]] = []
            h_kwargs: Dict[str, Any] = {"limit": per_channel_limit, "oldest_first": False}
            if after_dt:
                h_kwargs["after"] = after_dt
            if before_dt:
                h_kwargs["before"] = before_dt
            try:
                async for msg in ch.history(**h_kwargs):
                    ch_scanned += 1
                    if _message_matches_filters(msg, target_user_id, username_query, keyword, compiled_regex, include_bots):
                        ch_matches.append(_serialize_match(msg, ch))
                        if len(ch_matches) >= max_matches:
                            break
                return ch_scanned, ch_matches, None
            except discord.Forbidden:
                return ch_scanned, ch_matches, "forbidden"
            except Exception as e:
                return ch_scanned, ch_matches, str(e)

    results = await asyncio.gather(*(_scan_one(ch) for ch in targets))
    for ch, (ch_scanned, ch_matches, ch_err) in zip(targets, results):
        total_scanned += ch_scanned
        if ch_matches:
            all_matches.extend(ch_matches)
            channel_summaries.append({
                "channel_id": str(ch.id),
                "channel_name": getattr(ch, "name", "unknown"),
                "scanned": ch_scanned,
                "matches": len(ch_matches),
            })
        elif ch_err:
            channel_summaries.append({
                "channel_id": str(ch.id),
                "channel_name": getattr(ch, "name", "unknown"),
                "error": ch_err,
            })

    # Sort matches chronologically by timestamp_utc and trim to max_matches (most recent if capped)
    all_matches.sort(key=lambda m: m.get("timestamp_utc", ""))
    capped = len(all_matches) > max_matches
    if capped:
        all_matches = all_matches[-max_matches:]

    return {
        "success": True,
        "guild_id": str(guild.id),
        "guild_name": guild.name,
        "channels_scanned": len(targets),
        "total_messages_scanned": total_scanned,
        "match_count": len(all_matches),
        "hit_match_cap": capped,
        "channels_with_matches": channel_summaries,
        "matches": all_matches,
    }


async def tool_get_message_context(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    channel, err = await _resolve_channel(ctx, args.get("channel_id"), args.get("guild_id"))
    if err or channel is None:
        return {"success": False, "error": err or "Could not resolve channel."}

    if not _can_read_history(channel):
        return {"success": False, "error": f"Bot lacks `Read Message History` permission in #{getattr(channel, 'name', channel.id)}."}

    msg_id = _extract_snowflake(args.get("message_id"))
    if msg_id is None:
        return {"success": False, "error": f"Invalid `message_id`: `{args.get('message_id')}`."}

    before_n = _clamp_int(args.get("before"), default=15, minimum=0, maximum=MAX_CONTEXT_WINDOW)
    after_n = _clamp_int(args.get("after"), default=15, minimum=0, maximum=MAX_CONTEXT_WINDOW)

    try:
        target_msg = await channel.fetch_message(msg_id)
    except discord.NotFound:
        return {"success": False, "error": f"Message `{msg_id}` not found in channel `{channel.id}`."}
    except discord.Forbidden:
        return {"success": False, "error": f"Bot cannot read message `{msg_id}` in channel `{channel.id}`."}
    except Exception as e:
        return {"success": False, "error": f"Failed to fetch message `{msg_id}`: {e}"}

    before_msgs: List[Any] = []
    if before_n > 0:
        async for m in channel.history(limit=before_n, before=target_msg, oldest_first=False):
            before_msgs.append(m)
        before_msgs.reverse()

    after_msgs: List[Any] = []
    if after_n > 0:
        async for m in channel.history(limit=after_n, after=target_msg, oldest_first=True):
            after_msgs.append(m)

    lines = [_format_message_line(m) for m in before_msgs]
    lines.append(">>> TARGET MESSAGE >>> " + _format_message_line(target_msg))
    lines.extend(_format_message_line(m) for m in after_msgs)

    return {
        "success": True,
        "channel_id": str(channel.id),
        "channel_name": getattr(channel, "name", "DM"),
        "target_message_id": str(target_msg.id),
        "target_jump_url": getattr(target_msg, "jump_url", ""),
        "messages_before": len(before_msgs),
        "messages_after": len(after_msgs),
        "context": "\n".join(lines),
    }


async def tool_get_discord_user_info(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    raw_query = str(args.get("user_query") or "").strip()
    if not raw_query:
        return {"success": False, "error": "`user_query` is required."}

    guild, _ = _resolve_guild(ctx, args.get("guild_id"))
    uid = _extract_snowflake(raw_query)

    member = None
    user_obj = None

    if uid is not None:
        if guild is not None:
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except Exception:
                    member = None
        if member is None:
            user_obj = ctx.bot.get_user(uid)
            if user_obj is None:
                try:
                    user_obj = await ctx.bot.fetch_user(uid)
                except Exception:
                    user_obj = None
    elif guild is not None:
        q = raw_query.lower()
        for m in getattr(guild, "members", []):
            if q in (getattr(m, "name", "") or "").lower() or q in (getattr(m, "display_name", "") or "").lower():
                member = m
                break
        if member is None and hasattr(guild, "query_members"):
            try:
                queried = await guild.query_members(query=raw_query, limit=5)
                if queried:
                    member = queried[0]
            except Exception:
                pass

    target = member or user_obj
    if target is None:
        return {
            "success": False,
            "error": (
                f"Could not resolve Discord user `{raw_query}`. "
                "If searching by name without Server Members Intent, try passing their numeric Discord User ID."
            ),
        }

    created_at = getattr(target, "created_at", None)
    result: Dict[str, Any] = {
        "success": True,
        "user_id": str(target.id),
        "username": getattr(target, "name", ""),
        "global_name": getattr(target, "global_name", None),
        "display_name": getattr(target, "display_name", None) or getattr(target, "name", ""),
        "is_bot": bool(getattr(target, "bot", False)),
        "account_created_utc": created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if created_at else None,
        "avatar_url": str(target.display_avatar.url) if getattr(target, "display_avatar", None) else None,
    }

    if member is not None:
        joined_at = getattr(member, "joined_at", None)
        roles = [r.name for r in getattr(member, "roles", []) if r.name != "@everyone"]
        top_role = getattr(member, "top_role", None)
        result.update({
            "in_guild": True,
            "guild_name": guild.name if guild else None,
            "server_nickname": getattr(member, "nick", None),
            "joined_server_utc": joined_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if joined_at else None,
            "top_role": top_role.name if top_role and top_role.name != "@everyone" else None,
            "roles": roles,
        })
    else:
        result["in_guild"] = False

    return result


async def tool_get_channel_activity_stats(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    channel, err = await _resolve_channel(ctx, args.get("channel_id"), args.get("guild_id"))
    if err or channel is None:
        return {"success": False, "error": err or "Could not resolve channel."}

    if not _can_read_history(channel):
        return {"success": False, "error": f"Bot lacks `Read Message History` permission in #{getattr(channel, 'name', channel.id)}."}

    scan_limit = _clamp_int(args.get("scan_limit"), default=500, minimum=1, maximum=MAX_FETCH_LIMIT)
    after_dt = _parse_iso_datetime(args.get("after_date"))
    before_dt = _parse_iso_datetime(args.get("before_date"))

    h_kwargs: Dict[str, Any] = {"limit": scan_limit, "oldest_first": False}
    if after_dt:
        h_kwargs["after"] = after_dt
    if before_dt:
        h_kwargs["before"] = before_dt

    author_counts: Counter = Counter()
    author_labels: Dict[str, str] = {}
    bot_count = 0
    human_count = 0
    attachment_msgs = 0
    reply_msgs = 0
    oldest_dt: Optional[datetime] = None
    newest_dt: Optional[datetime] = None

    try:
        async for msg in channel.history(**h_kwargs):
            author = getattr(msg, "author", None)
            if getattr(author, "bot", False):
                bot_count += 1
            else:
                human_count += 1
                aid = str(getattr(author, "id", "0"))
                author_counts[aid] += 1
                if aid not in author_labels:
                    author_labels[aid] = f"{getattr(author, 'display_name', None) or getattr(author, 'name', 'Unknown')} (@{getattr(author, 'name', '')})"

            if getattr(msg, "attachments", None):
                attachment_msgs += 1
            if getattr(msg, "reference", None) and getattr(msg.reference, "message_id", None):
                reply_msgs += 1

            dt = getattr(msg, "created_at", None)
            if dt:
                dt_utc = dt.astimezone(timezone.utc)
                if newest_dt is None or dt_utc > newest_dt:
                    newest_dt = dt_utc
                if oldest_dt is None or dt_utc < oldest_dt:
                    oldest_dt = dt_utc
    except discord.Forbidden:
        return {"success": False, "error": f"Permission denied reading history in channel `{channel.id}`."}
    except Exception as e:
        return {"success": False, "error": f"Stats scan failed: {e}"}

    total = human_count + bot_count
    top_contributors = [
        {
            "user_id": aid,
            "author": author_labels.get(aid, aid),
            "messages": cnt,
            "share_pct": round((cnt / human_count) * 100, 1) if human_count else 0.0,
        }
        for aid, cnt in author_counts.most_common(15)
    ]

    return {
        "success": True,
        "channel_id": str(channel.id),
        "channel_name": getattr(channel, "name", "DM"),
        "total_messages_scanned": total,
        "human_messages": human_count,
        "bot_messages": bot_count,
        "unique_human_authors": len(author_counts),
        "messages_with_attachments": attachment_msgs,
        "reply_messages": reply_msgs,
        "oldest_message_utc": oldest_dt.strftime("%Y-%m-%d %H:%M UTC") if oldest_dt else None,
        "newest_message_utc": newest_dt.strftime("%Y-%m-%d %H:%M UTC") if newest_dt else None,
        "top_contributors": top_contributors,
    }


async def _resolve_user_object(
    ctx: DiscordToolContext,
    raw_query: str,
    guild_id: Optional[str] = None,
) -> Tuple[Optional[Any], Optional[Any]]:
    """
    Resolve a Discord (member_or_None, user_or_member_or_None) from ID, <@mention>, or name.
    Works with or without privileged Server Members Intent.
    """
    guild, _ = _resolve_guild(ctx, guild_id)
    uid = _extract_snowflake(raw_query)

    member = None
    user_obj = None

    if uid is not None:
        if guild is not None:
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except Exception:
                    member = None
        if member is None:
            user_obj = ctx.bot.get_user(uid)
            if user_obj is None:
                try:
                    user_obj = await ctx.bot.fetch_user(uid)
                except Exception:
                    user_obj = None
    elif guild is not None:
        q = raw_query.lower()
        for m in getattr(guild, "members", []):
            if q in (getattr(m, "name", "") or "").lower() or q in (getattr(m, "display_name", "") or "").lower():
                member = m
                break
        if member is None and hasattr(guild, "query_members"):
            try:
                queried = await guild.query_members(query=raw_query, limit=5)
                if queried:
                    member = queried[0]
            except Exception:
                pass

    return member, (member or user_obj)


async def _confirm_outbound_dm(
    handler: Any,
    owner_id: int,
    recipient_label: str,
    recipient_id: int,
    body: str,
    embed_title: Optional[str] = None,
    timeout: float = 60.0,
) -> Optional[bool]:
    """
    Display an interactive Send DM / Cancel confirmation prompt to the owner
    before delivering a DM to another user. Returns True (confirmed), False (cancelled),
    or None (timed out).
    """
    if handler is None or not hasattr(discord, "ui"):
        return False

    class _DMConfirmView(discord.ui.View):
        def __init__(self) -> None:
            super().__init__(timeout=timeout)
            self.confirmed: Optional[bool] = None

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id != owner_id:
                await interaction.response.send_message(
                    "❌ Only the owner who requested this DM can confirm or cancel it.",
                    ephemeral=True,
                )
                return False
            return True

        @discord.ui.button(label="Send DM", style=discord.ButtonStyle.primary, emoji="✉️")
        async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.confirmed = True
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(content="✉️ Sending DM...", view=self)
            self.stop()

        @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️")
        async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.confirmed = False
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(content="🚫 Outbound DM cancelled.", view=self)
            self.stop()

    preview_text = body if len(body) <= 950 else (body[:950].rstrip() + f"\n… *(+{len(body) - 950} more chars)*")
    embed = discord.Embed(
        title="✉️ Confirm Outbound Direct Message",
        description=f"**Recipient:** {recipient_label} (`{recipient_id}`)",
        color=discord.Color.from_rgb(50, 197, 232),
    )
    if embed_title:
        embed.add_field(name="Embed Title", value=embed_title[:256], inline=False)
    embed.add_field(name="Message Preview", value=preview_text or "*[empty]*", inline=False)
    embed.set_footer(text="Click Send DM within 60s to deliver, or Cancel to abort.")

    view = _DMConfirmView()
    await handler.send(embed=embed, view=view)
    await view.wait()
    if view.confirmed is None:
        await handler.send("⏱️ DM confirmation timed out. No message was sent.")
    return view.confirmed


async def _deliver_dm_payload(
    target_user: Any,
    body: str,
    embed_title: Optional[str] = None,
) -> int:
    """Deliver plain text (chunked / .md attachment if huge) or embed DM. Returns chunks sent."""
    clean_title = (embed_title or "").strip()
    if clean_title and hasattr(discord, "Embed"):
        chunks: List[str] = []
        remaining = body
        while len(remaining) > 4000:
            split_at = remaining.rfind("\n", 0, 4000)
            if split_at == -1:
                split_at = 4000
            chunks.append(remaining[:split_at].strip())
            remaining = remaining[split_at:].strip()
        if remaining:
            chunks.append(remaining)

        for idx, chunk in enumerate(chunks):
            emb = discord.Embed(
                title=clean_title if idx == 0 else f"{clean_title} (cont.)",
                description=chunk,
                color=discord.Color.from_rgb(50, 197, 232),
            )
            await target_user.send(embed=emb)
        return len(chunks)

    if len(body) > 8000:
        preview = body[:1500].rstrip()
        last_nl = preview.rfind("\n")
        if last_nl > 600:
            preview = preview[:last_nl]
        summary = f"{preview}\n\n📎 *Full report ({len(body):,} chars) attached as `cortex_report.md`.*"
        file_obj = discord.File(io.BytesIO(body.encode("utf-8")), filename="cortex_report.md")
        await target_user.send(content=summary, file=file_obj)
        return 1

    # Plain text auto-chunking (<1950 chars)
    chunks = []
    remaining = body
    while len(remaining) > 1950:
        split_at = remaining.rfind("\n", 0, 1950)
        if split_at == -1 or split_at < 500:
            split_at = 1950
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)

    for chunk in chunks:
        await target_user.send(content=chunk)
    return len(chunks)


async def tool_send_direct_message(ctx: DiscordToolContext, args: Dict[str, Any]) -> Dict[str, Any]:
    # Hard defense-in-depth guard: only the owner may ever invoke outbound DMs
    if not is_owner_user(getattr(ctx.user, "id", None)):
        return {"success": False, "error": "Unauthorized."}

    raw_query = str(args.get("user_query") or "").strip()
    body = str(args.get("message") or "").replace("\\n", "\n").strip()
    embed_title = (args.get("embed_title") or "").strip() or None

    if not raw_query:
        return {"success": False, "error": "`user_query` is required (use 'me' or a Discord user ID/mention)."}
    if not body:
        return {"success": False, "error": "`message` body cannot be empty."}

    is_self_alias = raw_query.lower() in ("me", "self", "myself", "owner")
    if is_self_alias:
        target = ctx.user
        if target is None or not hasattr(target, "send"):
            target = ctx.bot.get_user(OWNER_DISCORD_ID) or await ctx.bot.fetch_user(OWNER_DISCORD_ID)
    else:
        _, target = await _resolve_user_object(ctx, raw_query, args.get("guild_id"))

    if target is None or not hasattr(target, "send"):
        return {
            "success": False,
            "error": (
                f"Could not resolve Discord user `{raw_query}`. "
                "Try passing their numeric Discord User ID."
            ),
        }

    if getattr(target, "bot", False):
        return {"success": False, "error": "Discord does not allow bots to send DMs to other bot accounts."}

    target_id = getattr(target, "id", None)
    recipient_label = f"{getattr(target, 'display_name', None) or getattr(target, 'name', 'User')} (@{getattr(target, 'name', '')})"
    is_self_target = is_owner_user(target_id)

    # Confirm gate for anyone other than the owner themselves
    if not is_self_target:
        confirmed = await _confirm_outbound_dm(
            handler=ctx.handler,
            owner_id=OWNER_DISCORD_ID,
            recipient_label=recipient_label,
            recipient_id=int(target_id),
            body=body,
            embed_title=embed_title,
        )
        if confirmed is False:
            return {"success": False, "cancelled": True, "message": "Owner cancelled the outbound DM."}
        if confirmed is None:
            return {"success": False, "timed_out": True, "message": "DM confirmation timed out; nothing was sent."}

    try:
        chunks_sent = await _deliver_dm_payload(target, body, embed_title=embed_title)
        return {
            "success": True,
            "delivered_to_self": is_self_target,
            "recipient_id": str(target_id),
            "recipient": recipient_label,
            "messages_sent": chunks_sent,
        }
    except discord.Forbidden:
        return {
            "success": False,
            "error": (
                f"Could not deliver DM to {recipient_label} (`{target_id}`): "
                "they have DMs disabled for server members or do not share a server with Cortex."
            ),
        }
    except Exception as e:
        return {"success": False, "error": f"Failed to send DM to `{target_id}`: {e}"}


DISCORD_TOOL_EXECUTORS = {
    "list_bot_guilds": tool_list_bot_guilds,
    "list_server_channels": tool_list_server_channels,
    "list_channel_threads": tool_list_channel_threads,
    "fetch_channel_messages": tool_fetch_channel_messages,
    "search_channel_messages": tool_search_channel_messages,
    "search_server_messages": tool_search_server_messages,
    "get_message_context": tool_get_message_context,
    "get_discord_user_info": tool_get_discord_user_info,
    "get_channel_activity_stats": tool_get_channel_activity_stats,
    "send_direct_message": tool_send_direct_message,
}
