"""
Google AI Studio (Gemini) Client Management & Stateless TF Intent Parser.

Supports dual API key and model isolation:
- Public client (`GEMINI_API_KEY` / `GEMINI_MODEL`): used for all standard members'
  TF System natural-language intent parsing (`store=False`, strict TF-only JSON schema).
- Owner client (`GEMINI_OWNER_API_KEY` / `GEMINI_OWNER_MODEL`): used exclusively for
  the Owner Agent when `user_id == OWNER_DISCORD_ID`, falling back to `GEMINI_API_KEY`
  if a dedicated owner key is not set.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from typing import Any, Dict, Optional, Tuple

from dotenv import load_dotenv
from google import genai

logger = logging.getLogger("cortex.gemini")
if not logger.handlers and not logging.getLogger("cortex").handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)

# Ensure bot/.env is loaded even when this module is imported directly
_BOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(_BOT_DIR, ".env"))

DEFAULT_DEVELOPER_DISCORD_ID = 751920066332721152


def _parse_int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


OWNER_DISCORD_ID: int = _parse_int_env("OWNER_DISCORD_ID", DEFAULT_DEVELOPER_DISCORD_ID)
OWNER_CONTEXT_TURNS: int = max(1, _parse_int_env("OWNER_CONTEXT_TURNS", 20))

GEMINI_API_KEY: str = (os.getenv("GEMINI_API_KEY") or "").strip()
GEMINI_OWNER_API_KEY: str = (os.getenv("GEMINI_OWNER_API_KEY") or "").strip()

GEMINI_MODEL: str = (os.getenv("GEMINI_MODEL") or "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
GEMINI_OWNER_MODEL: str = (os.getenv("GEMINI_OWNER_MODEL") or "").strip() or GEMINI_MODEL


def mask_api_key(key: Optional[str]) -> str:
    """Return a safe masked fingerprint (e.g. 'AIza...9x2Q') for logs without leaking secrets."""
    k = (key or "").strip()
    if not k:
        return "(unset)"
    if len(k) <= 8:
        return "***"
    return f"{k[:4]}...{k[-4:]}"


def resolve_thinking_level(model: str, desired: Optional[str] = None) -> str:
    """
    Return a valid thinking_level for the given Gemini model.
    Gemini 4 models and gemini-3.8-* do NOT support 'minimal' (lowest is 'low'),
    whereas Flash-Lite / 3.6 Flash support 'minimal'.
    """
    m = (model or "").strip().lower()
    supports_minimal = any(
        tag in m for tag in ("3.5-flash-lite", "3.1-flash-lite", "3.6-flash", "3-flash-preview", "robotics-er-2")
    )
    level = (desired or "").strip().lower()
    if not level:
        return "minimal" if supports_minimal else "low"
    if level == "minimal" and not supports_minimal:
        return "low"
    return level


# Strict JSON schema containing ONLY standard TF System actions (zero owner/Discord tools).
TF_VALID_ACTIONS = [
    "change_rank",
    "get_member_info",
    "list_members",
    "add_member",
    "remove_member",
    "log_activity",
    "bulk_log_activity",
    "remove_activity",
    "bulk_remove_activity",
    "count_activities",
    "check_points",
    "list_activities",
    "list_quotas",
    "list_titles",
    "cycle_summary",
    "check_tenant",
    "unknown",
]

TF_INTENT_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": TF_VALID_ACTIONS,
            "description": "The parsed Taskforce System command action, or 'unknown' if not a TF command.",
        },
        "parameters": {
            "type": "object",
            "properties": {
                "member_name": {"type": "string", "description": "Target operative name or @mention (omit for self)."},
                "member_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of operative names or @mentions for multi-member bulk logging.",
                },
                "discord_username": {"type": "string", "description": "Discord username when adding a member."},
                "roblox_username": {"type": "string", "description": "Roblox username when adding a member."},
                "new_rank": {"type": "string", "description": "Target singular rank name for change_rank."},
                "rank": {"type": "string", "description": "Singular rank filter for list_members or add_member."},
                "activity_type": {"type": "string", "description": "Exact valid activity type name."},
                "quantity": {"type": "integer", "description": "Number of activities (>= 1)."},
                "description": {"type": "string", "description": "Optional activity notes."},
                "month": {"type": "string", "description": "Optional YYYY-MM month for list_titles."},
                "period_only": {"type": "boolean", "description": "True if count_activities is scoped to current cycle."},
            },
        },
        "confidence": {
            "type": "number",
            "description": "Confidence score from 0.0 to 1.0.",
        },
        "reason": {
            "type": "string",
            "description": "Brief explanation when action is 'unknown'.",
        },
    },
    "required": ["action", "parameters"],
}


_public_client: Optional[genai.Client] = None
_owner_client: Optional[genai.Client] = None


def is_owner_user(user_id: Optional[int]) -> bool:
    """Return True strictly when the Discord user ID matches OWNER_DISCORD_ID."""
    if user_id is None:
        return False
    try:
        return int(user_id) == OWNER_DISCORD_ID
    except (TypeError, ValueError):
        return False


def has_dedicated_owner_key() -> bool:
    """Return True if a distinct GEMINI_OWNER_API_KEY is configured."""
    owner_key = os.environ.get("GEMINI_OWNER_API_KEY", GEMINI_OWNER_API_KEY).strip()
    public_key = os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip()
    return bool(owner_key) and owner_key != public_key


def get_public_gemini_client() -> genai.Client:
    """Return the shared Gemini client bound to GEMINI_API_KEY (for normal members)."""
    global _public_client
    if _public_client is None:
        api_key = os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured in environment variables.")
        _public_client = genai.Client(api_key=api_key)
    return _public_client


def get_owner_gemini_client() -> genai.Client:
    """
    Return the Gemini client bound to GEMINI_OWNER_API_KEY (exclusively for the owner).
    Falls back to the public client if GEMINI_OWNER_API_KEY is not set.
    """
    global _owner_client
    if _owner_client is None:
        owner_key = os.environ.get("GEMINI_OWNER_API_KEY", GEMINI_OWNER_API_KEY).strip()
        public_key = os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip()
        if owner_key and owner_key != public_key:
            _owner_client = genai.Client(api_key=owner_key)
        else:
            _owner_client = get_public_gemini_client()
    return _owner_client


def get_gemini_client_for_user(user_id: Optional[int]) -> Tuple[genai.Client, str]:
    """Select the appropriate (genai.Client, model_name) pair based on user_id."""
    if is_owner_user(user_id):
        owner_model = (os.getenv("GEMINI_OWNER_MODEL") or "").strip() or GEMINI_OWNER_MODEL
        return get_owner_gemini_client(), owner_model
    public_model = (os.getenv("GEMINI_MODEL") or "").strip() or GEMINI_MODEL
    return get_public_gemini_client(), public_model


async def close_gemini_clients() -> None:
    """Close both public and owner Gemini clients cleanly on bot shutdown."""
    global _public_client, _owner_client
    seen = set()
    for client in (_public_client, _owner_client):
        if client is None or id(client) in seen:
            continue
        seen.add(id(client))
        try:
            aio = getattr(client, "aio", None)
            if aio is not None and hasattr(aio, "aclose"):
                await aio.aclose()
        except Exception:
            pass
        try:
            if hasattr(client, "close"):
                client.close()
        except Exception:
            pass
    _public_client = None
    _owner_client = None


def _reset_clients_for_tests() -> None:
    """Reset cached client singletons (intended for unit tests only)."""
    global _public_client, _owner_client
    _public_client = None
    _owner_client = None


async def parse_intent_with_gemini(
    user_message: str,
    system_prompt: str,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """
    Stateless structured-JSON intent parser for standard (non-owner) TF System commands.
    Always uses the public Gemini API key/client (`GEMINI_API_KEY` + `GEMINI_MODEL`),
    `store=False`, and the TF-only JSON schema with zero Discord/owner tools exposed.
    """
    safe_message = (user_message or "").strip()[:500]
    if not safe_message:
        return {"action": "unknown", "parameters": {}, "confidence": 0.0, "reason": "Empty message."}

    try:
        client = get_public_gemini_client()
        model = (os.getenv("GEMINI_MODEL") or "").strip() or GEMINI_MODEL
        thinking_level = resolve_thinking_level(model, os.getenv("GEMINI_THINKING_LEVEL"))
        pub_key_fp = mask_api_key(os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY))
        t0 = time.monotonic()

        interaction = await asyncio.wait_for(
            client.aio.interactions.create(
                model=model,
                input=safe_message,
                system_instruction=system_prompt,
                store=False,
                generation_config={
                    "temperature": 0.1,
                    "thinking_level": thinking_level,
                },
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": TF_INTENT_JSON_SCHEMA,
                },
            ),
            timeout=timeout,
        )

        response_text = (getattr(interaction, "output_text", None) or "").strip()
        json_start = response_text.find("{")
        json_end = response_text.rfind("}") + 1
        if json_start != -1 and json_end != 0:
            response_text = response_text[json_start:json_end]

        intent = json.loads(response_text)
        if not isinstance(intent, dict):
            logger.warning("Gemini parser returned non-dict JSON | model=%s | raw=%r", model, response_text[:200])
            return {"action": "unknown", "parameters": {}, "reason": "Unexpected parser response.", "confidence": 0.0}

        if intent.get("action") not in TF_VALID_ACTIONS:
            logger.warning("Gemini parser returned unrecognized action=%r | model=%s", intent.get("action"), model)
            return {"action": "unknown", "parameters": {}, "reason": "Unrecognized action.", "confidence": 0.0}

        params = intent.get("parameters")
        if not isinstance(params, dict):
            intent["parameters"] = {}
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "Parsed TF intent action=%s (conf=%s) in %dms | model=%s thinking=%s key=%s",
            intent.get("action"),
            intent.get("confidence"),
            elapsed_ms,
            model,
            thinking_level,
            pub_key_fp,
        )
        return intent

    except asyncio.TimeoutError:
        logger.error(
            "Gemini intent parser timed out after %.1fs | model=%s key=%s",
            timeout,
            (os.getenv("GEMINI_MODEL") or "").strip() or GEMINI_MODEL,
            mask_api_key(os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY)),
        )
        return {
            "action": "parser_error",
            "parameters": {},
            "reason": "The AI command parser timed out. Try again or use a direct slash command like `/points`, `/log`, `/bulk_log`, `/titles`, or `/cycle`.",
            "confidence": 0.0,
        }
    except Exception as e:
        err_str = str(e)
        model_used = (os.getenv("GEMINI_MODEL") or "").strip() or GEMINI_MODEL
        thinking_used = resolve_thinking_level(model_used, os.getenv("GEMINI_THINKING_LEVEL"))
        pub_key_fp = mask_api_key(os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY))
        logger.exception(
            "Gemini intent parser failed (%s): %s | model=%s thinking=%s key=%s",
            type(e).__name__,
            err_str,
            model_used,
            thinking_used,
            pub_key_fp,
        )
        if "429" in err_str or "rate" in err_str.lower() or "quota" in err_str.lower() or "resource_exhausted" in err_str.lower():
            reason = "The AI parser is temporarily rate-limited. Use direct slash commands (`/points`, `/log`, `/bulk_log`, `/titles`, `/cycle`) immediately."
        else:
            reason = "The AI command parser is temporarily unavailable. Try a direct slash command (`/points`, `/log`, `/titles`, `/cycle`)."
        return {
            "action": "parser_error",
            "parameters": {},
            "reason": reason,
            "confidence": 0.0,
        }
