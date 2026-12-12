"""AI package for Discord-Cortext (Google AI Studio Gemini Interactions API)."""

from .gemini_client import (
    DEFAULT_DEVELOPER_DISCORD_ID,
    GEMINI_MODEL,
    GEMINI_OWNER_MODEL,
    OWNER_CONTEXT_TURNS,
    OWNER_DISCORD_ID,
    TF_INTENT_JSON_SCHEMA,
    TF_VALID_ACTIONS,
    close_gemini_clients,
    get_gemini_client_for_user,
    get_owner_gemini_client,
    get_public_gemini_client,
    has_dedicated_owner_key,
    is_owner_user,
    parse_intent_with_gemini,
)
from .owner_agent import (
    OwnerAgent,
    OwnerSession,
    OwnerSessionManager,
    chunk_discord_markdown,
    send_owner_response,
)

__all__ = [
    "DEFAULT_DEVELOPER_DISCORD_ID",
    "GEMINI_MODEL",
    "GEMINI_OWNER_MODEL",
    "OWNER_CONTEXT_TURNS",
    "OWNER_DISCORD_ID",
    "TF_INTENT_JSON_SCHEMA",
    "TF_VALID_ACTIONS",
    "OwnerAgent",
    "OwnerSession",
    "OwnerSessionManager",
    "chunk_discord_markdown",
    "close_gemini_clients",
    "get_gemini_client_for_user",
    "get_owner_gemini_client",
    "get_public_gemini_client",
    "has_dedicated_owner_key",
    "is_owner_user",
    "parse_intent_with_gemini",
    "send_owner_response",
]
