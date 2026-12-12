"""
Owner-Only Conversational Gemini Agent & 20-Turn Rolling Session Manager.

Strictly invoked ONLY when `user_id == OWNER_DISCORD_ID`.
Uses the dedicated `GEMINI_OWNER_API_KEY` / `GEMINI_OWNER_MODEL` client,
chains server-side state via `previous_interaction_id` for lossless follow-ups
over large Discord scans, and maintains a local 20-turn rolling buffer for
seamless rollover and expired-interaction recovery.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

import discord

from .discord_tools import (
    DISCORD_TOOL_DECLARATIONS,
    DISCORD_TOOL_EXECUTORS,
    DiscordToolContext,
)
from .gemini_client import (
    GEMINI_API_KEY,
    GEMINI_OWNER_API_KEY,
    GEMINI_OWNER_MODEL,
    OWNER_CONTEXT_TURNS,
    TF_VALID_ACTIONS,
    get_owner_gemini_client,
    mask_api_key,
    resolve_thinking_level,
)

logger = logging.getLogger("cortex.owner_agent")

MAX_TOOL_ITERATIONS = 8
OWNER_CALL_TIMEOUT_SECONDS = 75.0
SESSION_TTL_SECONDS = 23 * 3600  # 23h safety margin before free-tier 24h retention expiry
MAX_INLINE_RESPONSE_CHARS = 8000
DISCORD_CHUNK_LIMIT = 1950

RESET_PHRASES = {
    "reset context",
    "clear context",
    "reset chat",
    "clear chat",
    "new chat",
    "new conversation",
    "clear memory",
    "forget context",
    "reset memory",
}


# ---------------------------------------------------------------------------
# Owner-Specific Extra Tool Declarations
# ---------------------------------------------------------------------------

RESET_CONVERSATION_TOOL: Dict[str, Any] = {
    "type": "function",
    "name": "reset_owner_conversation",
    "description": (
        "Clear the owner's conversational memory for the current channel or DM so the next "
        "request starts from a completely fresh slate."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

TF_SYSTEM_ACTION_TOOL: Dict[str, Any] = {
    "type": "function",
    "name": "execute_tf_system_action",
    "description": (
        "Execute a Taskforce (TF) Management System action in the current registered sector server "
        "(e.g., check_points, log_activity, bulk_log_activity, remove_activity, bulk_remove_activity, "
        "change_rank, get_member_info, list_members, add_member, remove_member, count_activities, "
        "list_activities, list_quotas, list_titles, cycle_summary, check_tenant)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [a for a in TF_VALID_ACTIONS if a != "unknown"],
                "description": "The TF System action name to execute.",
            },
            "parameters": {
                "type": "object",
                "description": "Action parameters (e.g. member_name, member_names, activity_type, quantity, new_rank, rank, description, month, period_only).",
                "properties": {
                    "member_name": {"type": "string"},
                    "member_names": {"type": "array", "items": {"type": "string"}},
                    "discord_username": {"type": "string"},
                    "roblox_username": {"type": "string"},
                    "new_rank": {"type": "string"},
                    "rank": {"type": "string"},
                    "activity_type": {"type": "string"},
                    "quantity": {"type": "integer"},
                    "description": {"type": "string"},
                    "month": {"type": "string"},
                    "period_only": {"type": "boolean"},
                },
            },
        },
        "required": ["action"],
    },
}


# ---------------------------------------------------------------------------
# 20-Turn Rolling Session Manager
# ---------------------------------------------------------------------------

@dataclass
class OwnerSession:
    scope_key: str
    max_turns: int = OWNER_CONTEXT_TURNS
    last_interaction_id: Optional[str] = None
    turn_count: int = 0
    last_active: float = field(default_factory=time.time)
    history: Deque[Tuple[str, str]] = field(default_factory=deque)

    def __post_init__(self) -> None:
        if self.history.maxlen != self.max_turns:
            self.history = deque(self.history, maxlen=self.max_turns)

    def is_chain_usable(self, now: Optional[float] = None) -> bool:
        now = now if now is not None else time.time()
        if not self.last_interaction_id:
            return False
        if self.turn_count >= self.max_turns:
            return False
        if (now - self.last_active) > SESSION_TTL_SECONDS:
            return False
        return True

    def build_seed_transcript(self, max_pairs: int = 12) -> str:
        """Build a compact textual recap of recent turns for seamless rollover."""
        if not self.history:
            return ""
        recent = list(self.history)[-max_pairs:]
        lines = ["[Previous conversation context — rolling summary]"]
        for user_txt, bot_txt in recent:
            u_snip = user_txt.strip()[:600]
            b_snip = bot_txt.strip()[:900]
            lines.append(f"Owner: {u_snip}")
            lines.append(f"Cortex: {b_snip}")
        lines.append("[End of previous context — continue seamlessly below]")
        return "\n".join(lines)

    def record_turn(self, user_text: str, assistant_text: str, interaction_id: Optional[str], rolled_over: bool) -> None:
        self.history.append((user_text, assistant_text))
        self.last_interaction_id = interaction_id
        self.turn_count = 1 if rolled_over else (self.turn_count + 1)
        self.last_active = time.time()

    def reset(self) -> None:
        self.last_interaction_id = None
        self.turn_count = 0
        self.history.clear()
        self.last_active = time.time()


class OwnerSessionManager:
    """Manages per-channel / DM rolling 20-turn sessions with per-scope locking."""

    def __init__(self, max_turns: int = OWNER_CONTEXT_TURNS) -> None:
        self.max_turns = max(1, int(max_turns))
        self._sessions: Dict[str, OwnerSession] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    @staticmethod
    def scope_key_for(guild: Optional[Any], channel: Optional[Any]) -> str:
        if guild is None:
            return "dm"
        cid = getattr(channel, "id", None)
        return f"channel:{cid}" if cid is not None else f"guild:{guild.id}"

    def get_session(self, scope_key: str) -> OwnerSession:
        sess = self._sessions.get(scope_key)
        if sess is None:
            sess = OwnerSession(scope_key=scope_key, max_turns=self.max_turns)
            self._sessions[scope_key] = sess
        return sess

    def get_lock(self, scope_key: str) -> asyncio.Lock:
        lock = self._locks.get(scope_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[scope_key] = lock
        return lock

    def reset_scope(self, scope_key: str) -> None:
        if scope_key in self._sessions:
            self._sessions[scope_key].reset()


# ---------------------------------------------------------------------------
# Discord Long-Response Chunking & File Attachment Delivery
# ---------------------------------------------------------------------------

def chunk_discord_markdown(text: str, limit: int = DISCORD_CHUNK_LIMIT) -> List[str]:
    """
    Split long markdown cleanly under Discord's 2000-char limit while keeping
    fenced code blocks balanced across chunks.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [cleaned]

    chunks: List[str] = []
    remaining = cleaned
    open_fence_lang: Optional[str] = None

    while remaining:
        prefix = f"```{open_fence_lang}\n" if open_fence_lang is not None else ""
        # Reserve room for a closing ``` if needed
        effective_limit = max(200, limit - len(prefix) - 5)

        if len(remaining) <= effective_limit:
            piece = remaining
            remaining = ""
        else:
            split_at = remaining.rfind("\n\n", 0, effective_limit)
            if split_at == -1 or split_at < effective_limit // 3:
                split_at = remaining.rfind("\n", 0, effective_limit)
            if split_at == -1 or split_at < effective_limit // 3:
                split_at = remaining.rfind(" ", 0, effective_limit)
            if split_at == -1 or split_at < 50:
                split_at = effective_limit
            piece = remaining[:split_at].rstrip()
            remaining = remaining[split_at:].lstrip("\n")

        chunk_body = prefix + piece

        # Track whether a triple-backtick fence is left open inside this chunk
        fence_state = open_fence_lang
        for line in piece.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                if fence_state is None:
                    fence_state = stripped[3:].strip()
                else:
                    fence_state = None

        if fence_state is not None and remaining:
            chunk_body += "\n```"
            open_fence_lang = fence_state
        else:
            open_fence_lang = None

        chunks.append(chunk_body)

    return chunks


async def send_owner_response(handler: Any, text: str) -> None:
    """Deliver an Owner Agent response cleanly to Discord (chunked or as .md file if huge)."""
    cleaned = (text or "").strip()
    if not cleaned:
        await handler.send("*(Done — no additional text returned.)*")
        return

    if len(cleaned) > MAX_INLINE_RESPONSE_CHARS:
        preview = cleaned[:1500].rstrip()
        last_nl = preview.rfind("\n")
        if last_nl > 600:
            preview = preview[:last_nl]
        summary_msg = (
            f"{preview}\n\n"
            f"📎 *Full output ({len(cleaned):,} chars) attached as `cortex_report.md`.*"
        )
        file_obj = discord.File(io.BytesIO(cleaned.encode("utf-8")), filename="cortex_report.md")
        await handler.send(content=summary_msg, file=file_obj)
        return

    for chunk in chunk_discord_markdown(cleaned):
        await handler.send(content=chunk)


# ---------------------------------------------------------------------------
# Owner Agent
# ---------------------------------------------------------------------------

def _is_expired_interaction_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "previous_interaction_id" in msg
        or "interaction not found" in msg
        or ("404" in msg and "interaction" in msg)
        or ("400" in msg and ("expired" in msg or "previous" in msg))
    )


class OwnerAgent:
    """
    Conversational tool-calling Gemini agent exclusively for the bot owner.
    Combines Discord-native scanning/summarization/inspection tools, freeform
    reasoning, TF System actions (when in a registered guild), and 20-turn memory.
    """

    def __init__(self, bot: Any, tf_cog: Any = None, max_turns: int = OWNER_CONTEXT_TURNS) -> None:
        self.bot = bot
        self.tf_cog = tf_cog
        self.sessions = OwnerSessionManager(max_turns=max_turns)

    def _build_system_instruction(
        self,
        ctx: DiscordToolContext,
        is_tf_guild: bool,
        tf_context_summary: str = "",
    ) -> str:
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if ctx.guild is not None:
            location = (
                f"Server: {ctx.guild.name} (guild_id: {ctx.guild.id}) | "
                f"Channel: #{getattr(ctx.channel, 'name', 'unknown')} (channel_id: {getattr(ctx.channel, 'id', 'unknown')})"
            )
        else:
            location = f"Direct Message (dm_channel_id: {getattr(ctx.channel, 'id', 'unknown')})"

        tf_note = (
            "This server IS registered with the Nexus TF Management System, so you also have `execute_tf_system_action` available. "
            "When `execute_tf_system_action` returns `already_posted_to_discord: true`, the formatted Nexus embed/confirmation has already been posted to Discord — "
            "do not repeat the entire embed verbatim; just add a brief confirmation or combine it with any broader analysis requested."
            if is_tf_guild
            else "This location is NOT a registered TF sector server (or is a DM), so TF System actions are omitted; all Discord-native inspection tools and general AI capabilities are fully available."
        )

        extra_tf = f"\n\nLive TF Sector Reference:\n{tf_context_summary}" if tf_context_summary else ""

        return (
            "You are Cortex, the owner's private AI assistant and Discord intelligence agent.\n"
            f"Current UTC time: {now_utc}\n"
            f"Current location: {location}\n"
            f"{tf_note}\n\n"
            "Capabilities & Guidelines:\n"
            "- You can converse freely, reason through complex tasks, and chain multiple tools across turns.\n"
            "- For summarizing channels/threads (including 300-2000 messages), use `fetch_channel_messages`. "
            "Produce crisp, structured summaries with key topics, decisions, action items, notable quotes, and clickable Discord links `[Jump](<url>)` when helpful.\n"
            "- For Forum/Posts channels, use `list_channel_threads` to browse active and archived posts (titles, tags, IDs), then scan a specific post's `thread_id` with `fetch_channel_messages` or `search_channel_messages` (the original starter post and Forum tags are included automatically even on 500+ reply posts).\n"
            "- For finding specific messages from a user ID, mention, username, keyword, or date range in one channel, use `search_channel_messages`. "
            "For searching across an entire server, use `search_server_messages`.\n"
            "- Always include clickable Discord jump links (`[Jump](url)`) and UTC timestamps when reporting found messages.\n"
            "- When operating from a DM and the owner mentions a server or channel by name, call `list_bot_guilds` and `list_server_channels` first to resolve IDs accurately.\n"
            "- Use `get_message_context` if the owner asks for surrounding conversation around a specific message.\n"
            "- Use `send_direct_message` when the owner asks to DM themselves ('me') or another user. "
            "When the owner asks to DM them a report or summary from a public channel, deliver the full report via `send_direct_message(user_query='me', ...)` and keep your channel reply brief (e.g. 'Sent the summary to your DMs.') so private content stays out of public channels.\n"
            "- Keep replies well-formatted in clean Discord Markdown (avoid oversized tables; prefer bullet lists and bold headers)."
            f"{extra_tf}"
        )

    async def _execute_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
        tool_ctx: DiscordToolContext,
        handler: Any,
        scope_key: str,
        is_tf_guild: bool,
    ) -> Tuple[Dict[str, Any], bool]:
        """
        Execute a single tool call.
        Returns `(result_dict, did_reset_session)`.
        """
        if name == "reset_owner_conversation":
            self.sessions.reset_scope(scope_key)
            return {"success": True, "message": "Conversation context cleared for this channel/DM."}, True

        if name == "execute_tf_system_action":
            if not is_tf_guild or self.tf_cog is None:
                return {"success": False, "error": "TF System actions are only available inside a registered sector server."}, False
            action = arguments.get("action")
            params = arguments.get("parameters") if isinstance(arguments.get("parameters"), dict) else {}
            try:
                res = await self.tf_cog.execute_tf_action_for_owner(handler, action, params)
                return res, False
            except Exception as e:
                return {"success": False, "error": f"TF action '{action}' failed: {e}"}, False

        executor = DISCORD_TOOL_EXECUTORS.get(name)
        if executor is None:
            return {"success": False, "error": f"Unknown tool: `{name}`"}, False

        try:
            res = await executor(tool_ctx, arguments or {})
            return res, False
        except Exception as e:
            return {"success": False, "error": f"Tool `{name}` raised an error: {e}"}, False

    async def run(
        self,
        handler: Any,
        user_message: str,
        is_tf_guild: bool = False,
        tf_context_summary: str = "",
    ) -> str:
        """Execute a conversational owner turn with tool-calling and 20-turn memory."""
        clean_msg = (user_message or "").strip()
        if not clean_msg:
            return "👋 Ready when you are. Ask me anything or give me a channel/server task."

        scope_key = self.sessions.scope_key_for(handler.guild, handler.channel)

        # Fast-path manual context reset phrases
        if clean_msg.lower().strip("!.? ") in RESET_PHRASES:
            self.sessions.reset_scope(scope_key)
            return "🧹 Conversation context cleared for this channel/DM. Starting fresh!"

        lock = self.sessions.get_lock(scope_key)
        async with lock:
            return await self._run_locked(
                handler=handler,
                scope_key=scope_key,
                user_message=clean_msg,
                is_tf_guild=is_tf_guild,
                tf_context_summary=tf_context_summary,
            )

    async def _run_locked(
        self,
        handler: Any,
        scope_key: str,
        user_message: str,
        is_tf_guild: bool,
        tf_context_summary: str,
    ) -> str:
        session = self.sessions.get_session(scope_key)
        tool_ctx = DiscordToolContext(
            bot=self.bot,
            guild=handler.guild,
            channel=handler.channel,
            user=handler.user,
            handler=handler,
        )

        tools: List[Dict[str, Any]] = list(DISCORD_TOOL_DECLARATIONS) + [RESET_CONVERSATION_TOOL]
        if is_tf_guild and self.tf_cog is not None:
            tools.append(TF_SYSTEM_ACTION_TOOL)

        system_instruction = self._build_system_instruction(
            tool_ctx,
            is_tf_guild=is_tf_guild,
            tf_context_summary=tf_context_summary,
        )

        client = get_owner_gemini_client()
        model = (os.getenv("GEMINI_OWNER_MODEL") or "").strip() or GEMINI_OWNER_MODEL
        owner_thinking = resolve_thinking_level(model, os.getenv("GEMINI_OWNER_THINKING_LEVEL") or "low")
        owner_key_fp = mask_api_key(
            os.environ.get("GEMINI_OWNER_API_KEY", GEMINI_OWNER_API_KEY)
            or os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY)
        )
        generation_config = {"thinking_level": owner_thinking}
        logger.info(
            "Owner turn start | scope=%s turn=%d/%d model=%s thinking=%s key=%s",
            scope_key,
            session.turn_count + 1,
            session.max_turns,
            model,
            owner_thinking,
            owner_key_fp,
        )

        rolled_over = False
        prev_id: Optional[str] = None
        initial_input: Any = user_message

        if session.is_chain_usable():
            prev_id = session.last_interaction_id
        else:
            rolled_over = True
            seed = session.build_seed_transcript()
            if seed:
                initial_input = f"{seed}\n\nOwner: {user_message}"

        async def _create_interaction(inp: Any, previous_id: Optional[str]) -> Any:
            kwargs: Dict[str, Any] = {
                "model": model,
                "input": inp,
                "tools": tools,
                "system_instruction": system_instruction,
                "store": True,
                "generation_config": generation_config,
            }
            if previous_id:
                kwargs["previous_interaction_id"] = previous_id
            return await asyncio.wait_for(
                client.aio.interactions.create(**kwargs),
                timeout=OWNER_CALL_TIMEOUT_SECONDS,
            )

        # First call (with automatic recovery if previous_interaction_id expired server-side)
        try:
            interaction = await _create_interaction(initial_input, prev_id)
        except Exception as exc:
            if prev_id and _is_expired_interaction_error(exc):
                logger.warning("previous_interaction_id expired for scope=%s; rolling over cleanly.", scope_key)
                rolled_over = True
                seed = session.build_seed_transcript()
                fallback_input = f"{seed}\n\nOwner: {user_message}" if seed else user_message
                interaction = await _create_interaction(fallback_input, None)
            else:
                raise

        did_reset = False
        tf_already_posted = False
        tf_posted_summary = ""

        # Multi-step tool execution loop (supports parallel tool calls)
        for step_idx in range(MAX_TOOL_ITERATIONS):
            steps = getattr(interaction, "steps", None) or []
            fc_steps = [s for s in steps if getattr(s, "type", None) == "function_call"]
            if not fc_steps:
                break

            # Execute read-only tools concurrently; keep TF mutations ordered
            async def _run_step(fc: Any) -> Tuple[Any, Dict[str, Any], bool]:
                args = getattr(fc, "arguments", None) or {}
                if not isinstance(args, dict):
                    args = {}
                logger.info("Executing owner tool=%s | scope=%s", fc.name, scope_key)
                res, was_reset = await self._execute_tool(
                    name=fc.name,
                    arguments=args,
                    tool_ctx=tool_ctx,
                    handler=handler,
                    scope_key=scope_key,
                    is_tf_guild=is_tf_guild,
                )
                if not res.get("success", True):
                    logger.warning("Owner tool=%s returned error: %s", fc.name, res.get("error") or res.get("message"))
                return fc, res, was_reset

            has_interactive_or_mutating_call = any(
                getattr(fc, "name", "") in ("execute_tf_system_action", "send_direct_message")
                for fc in fc_steps
            )
            if len(fc_steps) > 1 and not has_interactive_or_mutating_call:
                executed = await asyncio.gather(*(_run_step(fc) for fc in fc_steps))
            else:
                executed = []
                for fc in fc_steps:
                    executed.append(await _run_step(fc))

            result_inputs: List[Dict[str, Any]] = []
            all_tf_posted = True
            posted_lines: List[str] = []
            for fc, res_dict, was_reset in executed:
                if was_reset:
                    did_reset = True
                if res_dict.get("already_posted_to_discord"):
                    tf_already_posted = True
                    posted_lines.extend(res_dict.get("outputs") or [])
                if getattr(fc, "name", "") != "execute_tf_system_action" or not res_dict.get("already_posted_to_discord"):
                    all_tf_posted = False
                result_inputs.append({
                    "type": "function_result",
                    "name": fc.name,
                    "call_id": fc.id,
                    "result": [{"type": "text", "text": json.dumps(res_dict, ensure_ascii=False)}],
                })

            # Fast-path: when step 0 ONLY executed TF action(s) that already posted their
            # native Discord embed/confirmation, skip the redundant 2nd Gemini round-trip!
            # (Saves 50% RPM/latency and prevents post-action timeouts.)
            if step_idx == 0 and all_tf_posted and not did_reset:
                tf_posted_summary = "\n".join(posted_lines)
                logger.info("Short-circuiting post-TF round-trip (already posted to Discord) | scope=%s", scope_key)
                # Do NOT store the unfinished function_call interaction_id as last_interaction_id;
                # record in local history so follow-ups still remember what was just executed.
                session.history.append((user_message, tf_posted_summary or "[TF action executed]"))
                session.last_active = time.time()
                return ""

            interaction = await _create_interaction(result_inputs, getattr(interaction, "id", None))

        final_text = (getattr(interaction, "output_text", None) or "").strip()
        if not final_text and not tf_already_posted:
            final_text = "I completed the tool calls, but did not receive a final text summary. Let me know if you want me to retry."

        if not did_reset:
            session.record_turn(
                user_text=user_message,
                assistant_text=final_text or tf_posted_summary or "[TF action executed]",
                interaction_id=getattr(interaction, "id", None),
                rolled_over=rolled_over,
            )

        return final_text

    async def handle_message(
        self,
        handler: Any,
        user_message: str,
        is_tf_guild: bool = False,
        tf_context_summary: str = "",
    ) -> None:
        """High-level entrypoint that runs the Owner Agent and sends formatted Discord output."""
        try:
            reply = await self.run(
                handler=handler,
                user_message=user_message,
                is_tf_guild=is_tf_guild,
                tf_context_summary=tf_context_summary,
            )
            if reply:
                await send_owner_response(handler, reply)
        except asyncio.TimeoutError:
            logger.error("OwnerAgent timed out after %.1fs", OWNER_CALL_TIMEOUT_SECONDS)
            await handler.send("⚠️ Gemini timed out while processing that request. Try narrowing the scan limit or retrying.")
        except Exception as e:
            err_str = str(e)
            logger.exception("OwnerAgent failed (%s): %s", type(e).__name__, err_str)
            if "429" in err_str or "quota" in err_str.lower() or "resource_exhausted" in err_str.lower():
                await handler.send("⚠️ Owner Gemini API key is temporarily rate-limited (429). Please retry in a moment.")
            else:
                await handler.send(f"❌ Owner Agent error: `{err_str[:400]}`")
